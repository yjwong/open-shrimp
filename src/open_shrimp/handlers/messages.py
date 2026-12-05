"""Message handling and agent dispatch."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiosqlite
from telegram import Bot, InlineKeyboardMarkup, Update
from telegram.error import TelegramError, TimedOut
from telegram.ext import ContextTypes

from open_shrimp.acknowledgement import acknowledge, clear_acknowledgements
from open_shrimp.agent import (
    FileAttachment,
    build_prompt_with_attachments,
    cleanup_attachments,
    save_attachments,
)
from open_shrimp.agent_status import notify_agent_status
from open_shrimp.android_push import get_push_sender
from open_shrimp.stt import transcribe as stt_transcribe
from open_shrimp.backend.errors import (
    AgentTurnError,
    CLIConnectionError,
    ProcessError,
)
from open_shrimp.client_manager import (
    CallbackContext,
    close_session,
    get_or_create_session,
    receive_events,
    reconnect_session,
    submit_query,
)
from open_shrimp.config import (
    Config,
    ContextConfig,
    effective_backend,
    is_sandboxed,
    sandbox_backend,
)
from open_shrimp.db import (
    ChatScope,
    get_active_context,
    get_pinned_message_id,
    get_session_id,
    insert_turn_steps,
    is_quiet,
    set_session_id,
)
from open_shrimp.handlers.approval import (
    _send_approval_keyboard,
    _send_auto_approved_diff,
    _send_config_write_approval,
    _send_host_bash_approval,
)
from open_shrimp.hooks import matches_approval_rule as _matches_rule
from open_shrimp.markdown import RICH_MAX_LENGTH, escape_rich, split_message
from open_shrimp.rich_message import send_rich
from open_shrimp.sandbox.base import SandboxStartupError
from open_shrimp.sandbox_diagnosis import failure_reply
from open_shrimp.supervisor import (
    SupervisorDispatchRefused,
    is_supervisor_context,
)
from open_shrimp.web_url import mini_app_base
from open_shrimp.handlers.questions import (
    _complete_other_input,
    _handle_ask_user_questions,
)
from open_shrimp.handlers.state import (
    _edit_approved_sessions,
    _injectable_sessions,
    _injected_attachment_paths,
    track_turn_attachments,
    _media_group_messages,
    _media_group_tasks,
    _MEDIA_GROUP_WAIT,
    _scope_dispatch_locks,
    _session_approved_dirs,
    _tool_approved_sessions,
    _pending_other_input,
    _question_states,
    _running_tasks,
    _scope_todos,
    _setup_queues,
    clear_running_turn,
    set_running_turn,
    signal_turn_done,
)
from open_shrimp.handlers.utils import (
    _cancel_running,
    _get_context,
    _get_context_name,
    _is_authorized,
    _is_bot_addressed,
    _strip_mention,
    _update_pinned_status,
    chat_scope_from_message,
    reply_no_context,
    send_no_context,
)
from open_shrimp.mini_app import make_web_app_button
from open_shrimp.quiet_transcript import QuietTranscript
from open_shrimp.stream import (
    _DraftState,
    finalize_and_reset,
    stream_response,
)

logger = logging.getLogger(__name__)


def _steps_publisher(
    db: aiosqlite.Connection,
    scope: ChatScope,
    *,
    base_url: str | None,
    user_id: int,
    bot_token: str,
    is_private_chat: bool,
) -> Callable[[str], Awaitable[InlineKeyboardMarkup | None]] | None:
    """Build the ``publish_steps`` hook for a quiet scope's stream.

    ``None`` when Telegram could not open a Mini App: with no button to
    reach them, the steps are not worth storing.
    """
    if base_url is None:
        return None

    async def publish(steps: str) -> InlineKeyboardMarkup | None:
        try:
            steps_id = await insert_turn_steps(db, scope, steps)
        except Exception:
            logger.exception("Failed to store the steps for scope %s", scope)
            return None
        button = make_web_app_button(
            "🔍 Steps",
            base_url,
            f"/preview/?steps_id={steps_id}",
            chat_id=scope.chat_id,
            user_id=user_id,
            bot_token=bot_token,
            is_private_chat=is_private_chat,
        )
        return InlineKeyboardMarkup([[button]]) if button else None

    return publish


def _permission_text(tool_name: str, tool_input: dict[str, Any]) -> str:
    """One-line approval prompt for the Android notification's ``text``.

    Surfaces the actionable detail (the Bash command) where we have it, so the
    phone shows "Approve Bash: git push?" rather than a generic tool name.
    """
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if command:
            short = command if len(command) <= 60 else command[:59] + "…"
            return f"Approve Bash: {short}?"
    return f"Approve {tool_name}?"


def _select_sandbox_manager(
    bot_data: dict[str, Any],
    ctx_config: ContextConfig,
) -> "SandboxManager | None":
    """Pick the right SandboxManager for a context's backend."""
    from open_shrimp.sandbox import SandboxManager

    managers: dict[str, SandboxManager] | None = bot_data.get("sandbox_managers")
    if managers and is_sandboxed(ctx_config):
        return managers.get(sandbox_backend(ctx_config))
    return None


# ---------------------------------------------------------------------------
# Reply context
# ---------------------------------------------------------------------------

async def _build_reply_context(
    message: Any, bot_id: int | None, db: aiosqlite.Connection
) -> str | None:
    """Build the trusted reference line for a reply to a posted inbound event.

    Prompts never carry untrusted content.  When the replied-to message is a
    persisted ``inbound_events`` row (posted by the event sink), the prompt
    gets only the event's id — the agent fetches the provider-delivered
    content itself via the read_inbound_event tool.  Replies to anything
    else inject nothing.
    """
    reply = getattr(message, "reply_to_message", None)
    if reply is None or bot_id is None:
        return None
    from_user = getattr(reply, "from_user", None)
    if from_user is None or getattr(from_user, "id", None) != bot_id:
        return None
    from open_shrimp.db import get_inbound_event_by_message
    from open_shrimp.events.pickup import read_event_instruction

    row = await get_inbound_event_by_message(db, message.chat_id, reply.message_id)
    if row is None:
        return None
    return (
        f'[The user is replying to inbound event #{row.id} from source '
        f'"{row.source}". {read_event_instruction(row.id)}]'
    )


async def _prepend_reply_context(
    prompt: str, message: Any, bot_id: int | None, db: aiosqlite.Connection
) -> str:
    """Prepend the reply-context envelope to *prompt* when applicable."""
    envelope = await _build_reply_context(message, bot_id, db)
    if envelope is None:
        return prompt
    return f"{envelope}\n\n{prompt}" if prompt else envelope


# ---------------------------------------------------------------------------
# Attachment download helpers
# ---------------------------------------------------------------------------


# The Bot API refuses ``getFile`` above this size.  The cap belongs to the API
# server, so pointing the bot at a self-hosted one lifts it.
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

# Ends every skip reason for an attachment over that cap, so the warning can
# offer the upload page for exactly those.
_OVER_LIMIT = "over the 20 MB limit"


def _describe_size(size: int | None) -> str:
    """Render an attachment size for a user-facing message."""
    if size is None:
        return "unknown size"
    return f"{size / (1024 * 1024):.1f} MB"


async def _fetch_file(
    bot: Bot, file_id: str, size: int | None, label: str, skipped: list[str]
) -> bytes | None:
    """Download one attachment's bytes.

    Returns ``None`` and appends a user-facing reason to ``skipped`` when the
    file cannot be retrieved, so that one unusable attachment never costs the
    user the others sent alongside it.
    """
    if size is not None and size > _MAX_DOWNLOAD_BYTES:
        logger.warning(
            "Attachment %r (%s) exceeds the Bot API download limit",
            label, _describe_size(size),
        )
        skipped.append(f"{label} — {_describe_size(size)}, {_OVER_LIMIT}")
        return None
    try:
        file = await bot.get_file(file_id)
        return bytes(await file.download_as_bytearray())
    except TelegramError as exc:
        logger.warning("Failed to download attachment %r", label, exc_info=True)
        # Telegram omits file_size on some attachments, so the limit can still
        # be hit here despite the check above.
        if "too big" in str(exc).lower():
            skipped.append(f"{label} — {_OVER_LIMIT}")
        else:
            skipped.append(f"{label} — download failed: {exc}")
        return None


async def _download_telegram_photos(
    messages: list[Any], bot: Bot
) -> tuple[list[FileAttachment], list[str]]:
    """Download photos from one or more Telegram messages and return as FileAttachments.

    Each message may contain one photo (represented as a list of PhotoSize
    objects at different resolutions).  We take the largest resolution from
    each message.
    """
    attachments: list[FileAttachment] = []
    skipped: list[str] = []
    for message in messages:
        if not message.photo:
            continue
        # message.photo is a list of PhotoSize objects sorted by size.
        # Take the largest one (last element) for best quality.
        photo = message.photo[-1]
        photo_bytes = await _fetch_file(
            bot, photo.file_id, photo.file_size, "photo", skipped
        )
        if photo_bytes is None:
            continue
        attachments.append(FileAttachment(data=photo_bytes, mime_type="image/jpeg"))
    return attachments, skipped


async def _download_telegram_documents(
    messages: list[Any], bot: Bot
) -> tuple[list[FileAttachment], list[str]]:
    """Download documents from one or more Telegram messages and return as FileAttachments.

    Telegram documents include PDFs, text files, and other non-photo file
    uploads.  Each message may have at most one document.
    """
    attachments: list[FileAttachment] = []
    skipped: list[str] = []
    for message in messages:
        if not message.document:
            continue
        doc = message.document
        doc_bytes = await _fetch_file(
            bot, doc.file_id, doc.file_size, doc.file_name or "document", skipped
        )
        if doc_bytes is None:
            continue
        mime_type = doc.mime_type or "application/octet-stream"
        filename = doc.file_name
        attachments.append(FileAttachment(data=doc_bytes, mime_type=mime_type, filename=filename))
    return attachments, skipped


async def _download_telegram_audio(
    messages: list[Any], bot: Bot
) -> tuple[list[FileAttachment], list[str]]:
    """Download Telegram audio messages and return as FileAttachments."""
    attachments: list[FileAttachment] = []
    skipped: list[str] = []
    for message in messages:
        if not message.audio:
            continue
        audio = message.audio
        audio_bytes = await _fetch_file(
            bot, audio.file_id, audio.file_size, audio.file_name or "audio", skipped
        )
        if audio_bytes is None:
            continue
        mime_type = audio.mime_type or "audio/mpeg"
        filename = audio.file_name
        attachments.append(FileAttachment(data=audio_bytes, mime_type=mime_type, filename=filename))
    return attachments, skipped


# A voice note has no text fallback, so a lost download loses the message.
# python-telegram-bot's 5 s default read timeout is short enough for one slow
# getFile reply to hit it, so each attempt gets 15 s and a timeout gets one retry.
_VOICE_READ_TIMEOUT = 15.0
_VOICE_DOWNLOAD_ATTEMPTS = 2


async def _download_telegram_voice(
    message: Any, bot: Bot
) -> bytes | None:
    """Download a voice note or video note from a Telegram message.

    Returns the raw audio bytes, or None if the message has no voice/video note.
    """
    voice = message.voice or message.video_note
    if not voice:
        return None
    for attempt in range(1, _VOICE_DOWNLOAD_ATTEMPTS + 1):
        try:
            file = await bot.get_file(
                voice.file_id, read_timeout=_VOICE_READ_TIMEOUT
            )
            return bytes(
                await file.download_as_bytearray(read_timeout=_VOICE_READ_TIMEOUT)
            )
        except TimedOut:
            if attempt == _VOICE_DOWNLOAD_ATTEMPTS:
                raise
            logger.warning(
                "Voice note download timed out (attempt %d/%d), retrying",
                attempt, _VOICE_DOWNLOAD_ATTEMPTS,
            )
    raise AssertionError("unreachable")


async def _download_all_attachments(
    messages: list[Any], bot: Bot
) -> tuple[list[FileAttachment], list[str]]:
    """Download all photos, documents, and audio files from messages concurrently.

    Returns the attachments that were retrieved plus a user-facing reason for
    each one that was not.  A failing kind never aborts the others.
    """
    results = await asyncio.gather(
        _download_telegram_photos(messages, bot),
        _download_telegram_documents(messages, bot),
        _download_telegram_audio(messages, bot),
        return_exceptions=True,
    )
    attachments: list[FileAttachment] = []
    skipped: list[str] = []
    for result in results:
        if isinstance(result, BaseException):
            logger.warning("Attachment download failed", exc_info=result)
            skipped.append(f"an attachment — download failed: {result}")
            continue
        downloaded, missed = result
        attachments.extend(downloaded)
        skipped.extend(missed)
    return attachments, skipped


async def _warn_skipped_attachments(
    bot: Bot,
    scope: ChatScope,
    skipped: list[str],
    config: Config,
    *,
    user_id: int,
    is_private_chat: bool,
    caption: str,
) -> bool:
    """Tell the user which attachments never reached the agent, and why.

    Attachment failures are reported rather than swallowed: a silently dropped
    file is indistinguishable from the bot ignoring the message.  When one
    was over the Bot API's download cap, the warning carries an upload
    button and *caption* prefills the page's message.

    Returns whether the upload button was delivered.
    """
    if not skipped:
        return False
    lines = "\n".join(f"• {escape_rich(item)}" for item in skipped)
    header = escape_rich(
        "Couldn't read this file:" if len(skipped) == 1 else "Couldn't read these files:"
    )
    text = f"{header}\n{lines}"
    reply_markup = None
    if any(item.endswith(_OVER_LIMIT) for item in skipped):
        from open_shrimp.file_upload.api import upload_keyboard

        reply_markup = upload_keyboard(
            config, scope.chat_id, scope.thread_id,
            user_id=user_id, is_private_chat=is_private_chat, caption=caption,
        )
        if reply_markup is not None:
            text += "\n\n" + escape_rich(
                "Send files over 20 MB through the upload page instead."
            )
    try:
        await send_rich(
            bot, scope.chat_id, text,
            thread_id=scope.thread_id,
            reply_markup=reply_markup,
        )
    except Exception:
        logger.warning("Failed to report skipped attachments for scope %s", scope, exc_info=True)
        return False
    return reply_markup is not None


# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle incoming text, photo, and document messages: route to Claude agent.

    For media groups (albums with multiple photos), messages are batched
    using a short delay so all photos are collected before processing.
    """
    config: Config = context.bot_data["config"]
    db: aiosqlite.Connection = context.bot_data["db"]
    message = update.effective_message
    if not message:
        return

    # Must have text, caption, photo, document, audio, location, or voice
    has_text = bool(message.text)
    has_photo = bool(message.photo)
    has_document = bool(message.document)
    has_audio = bool(message.audio)
    has_caption = bool(message.caption)
    has_location = bool(message.location)
    has_voice = bool(message.voice or message.video_note)

    logger.info(
        "message_handler: chat=%s has_text=%s has_photo=%s has_document=%s has_audio=%s has_caption=%s has_location=%s has_voice=%s media_group_id=%s",
        message.chat_id, has_text, has_photo, has_document, has_audio, has_caption, has_location, has_voice, message.media_group_id,
    )

    if not has_text and not has_photo and not has_document and not has_audio and not has_location and not has_voice:
        logger.info("message_handler: no text, photo, document, audio, location, or voice, ignoring")
        return

    if not _is_authorized(update.effective_user and update.effective_user.id, config):
        logger.info("message_handler: unauthorized user %s", update.effective_user)
        return

    scope = chat_scope_from_message(message)

    # Check if this is a text response to an "Other..." question prompt.
    # If there's a pending "Other" input for this scope, resolve it inline
    # and don't dispatch to the agent.
    if has_text and scope in _pending_other_input:
        question_id = _pending_other_input.pop(scope, None)
        if question_id:
            state = _question_states.get(question_id)
            if state and not state.future.done():
                custom_text = message.text or ""
                state.waiting_for_other = False
                await _complete_other_input(context.bot, state, custom_text)
                logger.info("Resolved pending 'Other' input for scope %s", scope)
                return

    bot_username = (await context.bot.get_me()).username or ""
    if not _is_bot_addressed(update, bot_username):
        logger.info("message_handler: bot not addressed, ignoring")
        return

    # Refuse before batching an album, transcribing a voice note, downloading
    # attachments, or posting a placeholder that promises work this turn
    # cannot start.  _start_agent_task guards again for the paths that do not
    # come through here.  This is the same question those guards ask, so a
    # scope bound to something outside ``contexts`` — the supervisor — needs
    # no special case: _get_context_name already resolves it.
    if await _get_context_name(scope, config, db) is None:
        await reply_no_context(message, config)
        return

    # If this message is part of a media group (album), batch it.
    if message.media_group_id and (has_photo or has_document or has_audio):
        await _handle_media_group_message(update, context, message)
        return

    # Transcribe voice notes to text.
    if has_voice:
        try:
            voice_data = await _download_telegram_voice(message, context.bot)
        except TelegramError as exc:
            logger.exception("Voice note download failed for scope %s", scope)
            try:
                await send_rich(
                    context.bot,
                    scope.chat_id,
                    f"Couldn't download the voice note from Telegram ({exc}). "
                    "Send it again.",
                    thread_id=scope.thread_id,
                )
            except Exception:
                pass
            return
        if not voice_data:
            return
        try:
            transcription = await stt_transcribe(voice_data)
        except Exception:
            logger.exception("Voice transcription failed for scope %s", scope)
            try:
                await send_rich(
                    context.bot,
                    scope.chat_id,
                    "moonshine-stt failed to transcribe the voice note. "
                    "The bot log has the error.",
                    thread_id=scope.thread_id,
                )
            except Exception:
                pass
            return
        if not transcription:
            logger.warning("Empty transcription for voice note in scope %s", scope)
            return
        logger.info(
            "Voice transcription for scope %s: %s",
            scope, transcription[:100],
        )
        prompt = f"[Transcribed from voice note] {transcription}"
        prompt = await _prepend_reply_context(
            prompt, message, context.bot.id, db
        )
        await _dispatch_to_agent(
            prompt, [], scope, config, db, context,
            user_id=update.effective_user.id,
            is_private_chat=update.effective_chat.type == "private" if update.effective_chat else True,
            message_id=message.message_id,
        )
        return

    # Extract text from either message.text or message.caption (for photos)
    raw_text = message.text or message.caption or ""
    prompt = _strip_mention(raw_text, bot_username)

    # Build location context string if a location was shared
    if has_location:
        loc = message.location
        location_text = f"User shared location: {loc.latitude}, {loc.longitude}"
        if loc.horizontal_accuracy:
            location_text += f" (accuracy: {loc.horizontal_accuracy}m)"
        if loc.heading is not None:
            location_text += f" (heading: {loc.heading}\u00b0)"
        # Prepend location to any existing prompt text
        prompt = f"{location_text}\n\n{prompt}" if prompt else location_text
        logger.info("Location shared in scope %s: %s, %s", scope, loc.latitude, loc.longitude)

    # For photos without a caption, use a default prompt
    if not prompt and has_photo:
        prompt = "What's in this image?"
    elif not prompt and has_document:
        prompt = "What's in this file?"
    elif not prompt and has_audio:
        prompt = "What's in this audio file?"
    elif not prompt:
        return

    # If this is a reply to an inbound event the sink posted, prepend a
    # reference to the event id — the agent fetches the untrusted content
    # itself via read_inbound_event.
    prompt = await _prepend_reply_context(prompt, message, context.bot.id, db)

    # Download photo, document, and audio attachments if present
    attachments: list[FileAttachment] = []
    if has_photo or has_document or has_audio:
        attachments, skipped = await _download_all_attachments([message], context.bot)
        logger.info(
            "Downloaded %d attachment(s) for scope %s (%d bytes), %d skipped",
            len(attachments), scope, sum(len(att.data) for att in attachments), len(skipped),
        )
        offered_upload = await _warn_skipped_attachments(
            context.bot, scope, skipped, config,
            user_id=update.effective_user.id if update.effective_user else 0,
            is_private_chat=update.effective_chat.type == "private" if update.effective_chat else True,
            caption="" if attachments else _strip_mention(raw_text, bot_username),
        )
        # Nothing arrived and the prompt was only ever a stand-in for the
        # files — there is nothing for the agent to answer.  With the upload
        # page offered, the text waits there with the files instead.
        if (
            skipped and not attachments and not has_location
            and (offered_upload or not raw_text)
        ):
            return

    await _dispatch_to_agent(
        prompt, attachments, scope, config, db, context,
        user_id=update.effective_user.id if update.effective_user else 0,
        is_private_chat=update.effective_chat.type == "private" if update.effective_chat else True,
        message_id=message.message_id,
    )


async def web_app_data_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle data sent from a Telegram Mini App (e.g. commit from review app).

    The review Mini App uses ``WebApp.sendData()`` to send a JSON payload
    back to the bot.  Telegram delivers this as a message with
    ``web_app_data`` set.
    """
    config: Config = context.bot_data["config"]
    db: aiosqlite.Connection = context.bot_data["db"]
    message = update.effective_message
    if not message or not message.web_app_data:
        return

    user_id = update.effective_user.id if update.effective_user else None
    if not _is_authorized(user_id, config):
        logger.info("web_app_data_handler: unauthorized user %s", update.effective_user)
        return

    try:
        payload = json.loads(message.web_app_data.data)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Invalid web_app_data JSON: %s", message.web_app_data.data)
        return

    action = payload.get("action")
    if action == "commit":
        scope = chat_scope_from_message(message)
        prompt = (
            "Please commit the currently staged changes. "
            "Generate an appropriate commit message based on the staged diff."
        )
        await _dispatch_to_agent(
            prompt, [], scope, config, db, context,
            user_id=update.effective_user.id if update.effective_user else 0,
            is_private_chat=message.chat.type == "private" if message.chat else True,
        )
    else:
        logger.warning("Unknown web_app_data action: %s", action)


# ---------------------------------------------------------------------------
# Media group batching
# ---------------------------------------------------------------------------


async def _handle_media_group_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE, message: Any
) -> None:
    """Collect media group messages and dispatch once the batch is complete.

    Telegram sends each photo in an album as a separate Update with the same
    media_group_id.  We accumulate them and use a short timer to detect when
    the batch is complete (no new messages for _MEDIA_GROUP_WAIT seconds).
    """
    group_id = message.media_group_id
    if group_id not in _media_group_messages:
        _media_group_messages[group_id] = []
    _media_group_messages[group_id].append(message)

    logger.info(
        "Media group %s: collected %d message(s) so far",
        group_id, len(_media_group_messages[group_id]),
    )

    # Cancel the previous timer for this group (we got another message).
    existing_task = _media_group_tasks.pop(group_id, None)
    if existing_task and not existing_task.done():
        existing_task.cancel()

    # Start a new timer.  When it fires, the batch is considered complete.
    async def _process_group() -> None:
        await asyncio.sleep(_MEDIA_GROUP_WAIT)
        messages = _media_group_messages.pop(group_id, [])
        _media_group_tasks.pop(group_id, None)
        if not messages:
            return

        config: Config = context.bot_data["config"]
        db: aiosqlite.Connection = context.bot_data["db"]
        scope = chat_scope_from_message(messages[0])
        bot_username = (await context.bot.get_me()).username or ""

        # Extract caption from the first message that has one.
        raw_text = ""
        for msg in messages:
            if msg.caption:
                raw_text = msg.caption
                break

        prompt = _strip_mention(raw_text, bot_username) if raw_text else ""
        if not prompt:
            has_any_photo = any(msg.photo for msg in messages)
            has_any_doc = any(msg.document for msg in messages)
            has_any_audio = any(msg.audio for msg in messages)
            if has_any_photo and not has_any_doc and not has_any_audio:
                count = len(messages)
                prompt = f"What's in {'this image' if count == 1 else 'these images'}?"
            elif has_any_doc and not has_any_photo and not has_any_audio:
                count = sum(1 for msg in messages if msg.document)
                prompt = f"What's in {'this file' if count == 1 else 'these files'}?"
            elif has_any_audio and not has_any_photo and not has_any_doc:
                count = sum(1 for msg in messages if msg.audio)
                prompt = f"What's in {'this audio file' if count == 1 else 'these audio files'}?"
            else:
                prompt = "What's in these files?"

        attachments, skipped = await _download_all_attachments(messages, context.bot)
        logger.info(
            "Media group %s complete: %d attachment(s) for scope %s (%d bytes), %d skipped",
            group_id, len(attachments), scope,
            sum(len(att.data) for att in attachments), len(skipped),
        )
        offered_upload = await _warn_skipped_attachments(
            context.bot, scope, skipped, config,
            user_id=update.effective_user.id if update.effective_user else 0,
            is_private_chat=update.effective_chat.type == "private" if update.effective_chat else True,
            caption="" if attachments else _strip_mention(raw_text, bot_username),
        )
        # Nothing arrived and the prompt was only ever a stand-in for the
        # files — there is nothing for the agent to answer.  With the upload
        # page offered, the text waits there with the files instead.
        if skipped and not attachments and (offered_upload or not raw_text):
            return

        await _dispatch_to_agent(
            prompt, attachments, scope, config, db, context,
            user_id=update.effective_user.id if update.effective_user else 0,
            is_private_chat=update.effective_chat.type == "private" if update.effective_chat else True,
            message_id=messages[0].message_id,
        )

    _media_group_tasks[group_id] = asyncio.create_task(_process_group())


# ---------------------------------------------------------------------------
# Agent dispatch
# ---------------------------------------------------------------------------


def _reinject_runtime_credentials(session: Any) -> None:
    """Re-run the runtime's ``inject`` hook against the active sandbox home.

    No-op when the runtime declares ``re_inject_on_dispatch=False`` (the
    default) — only runtimes whose host-side credential store is re-read per
    request (OpenCode's ``auth.json``) opt into this shape.  Runtimes that
    rely on a long-lived host-side watcher (Claude OAuth) keep their refresh
    machinery in :mod:`open_shrimp.sandbox.agent_runtime_watcher`.

    Best-effort: a failing inject must not block the dispatch.
    """
    runtime = getattr(session, "runtime", None)
    if runtime is None or not runtime.re_inject_on_dispatch:
        return
    try:
        runtime.inject(runtime.home_mount.host_dir)
    except Exception:
        logger.debug(
            "Per-dispatch credential re-inject failed for runtime %s",
            runtime.name, exc_info=True,
        )


async def dispatch_from_registry(
    prompt: str,
    scope: ChatScope,
    config: Config,
    db: aiosqlite.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    placeholder: str | None = None,
    attachments: list[FileAttachment] | None = None,
) -> None:
    """Start a turn that no user message asked for.

    The ``dispatch_registry`` path: scheduled tasks, ``host_monitor``
    events and inbound-event pick-up all arrive here.  Pick-up carries
    text OpenShrimp did not write, so the supervisor — which reports the
    running configuration — must not be startable from it.  Refusing on
    the whole registry rather than on pick-up alone means a future source
    inherits the refusal instead of having to remember it.

    Raises:
        SupervisorDispatchRefused: if *scope* is bound to the supervisor.
    """
    if is_supervisor_context(await get_active_context(db, scope)):
        raise SupervisorDispatchRefused(
            "The OpenShrimp supervisor context only answers a user "
            "message; scheduled tasks, host monitors and inbound events "
            "cannot start a turn there."
        )
    await _dispatch_to_agent(
        prompt, attachments or [], scope, config, db, context,
        placeholder=placeholder,
    )


async def _dispatch_to_agent(
    prompt: str,
    attachments: list[FileAttachment],
    scope: ChatScope,
    config: Config,
    db: aiosqlite.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    placeholder: str | None = None,
    user_id: int = 0,
    is_private_chat: bool = True,
    message_id: int | None = None,
) -> None:
    """Dispatch a message to the agent.

    If no task is running, start one.  If a task *is* running and the
    session is already live, inject the message directly via
    ``session.client.query()`` so it is processed at the next tool-call
    boundary (matching Claude Code's behavior).  If the session is still
    being set up, queue the message for injection once the session is
    ready.

    If *placeholder* is given and a new task must be started (cold
    start), a short feedback message is sent to the chat immediately
    so the user doesn't see silence while the session initialises.

    *message_id* is the user's message behind the prompt.  A quiet scope
    reacts 👀 to it before anything else, as the only sign it was taken in.
    """
    if message_id is not None and await is_quiet(db, scope):
        await acknowledge(context.bot, scope, message_id)

    # Serialise per scope so two messages arriving together cannot both
    # slip through the "no task running" check before either has set
    # _running_tasks[scope].
    lock = _scope_dispatch_locks.setdefault(scope, asyncio.Lock())
    async with lock:
        # No task running -- start a new one.
        if scope not in _running_tasks or _running_tasks[scope].done():
            if placeholder:
                try:
                    await send_rich(
                        context.bot, scope.chat_id, placeholder,
                        thread_id=scope.thread_id,
                    )
                except Exception:
                    logger.debug("Failed to send placeholder for scope %s", scope)
            await _start_agent_task(
                prompt, attachments, scope, config, db, context,
                user_id=user_id, is_private_chat=is_private_chat,
            )
            return

        # Task is running -- try to inject into the live session.
        session = _injectable_sessions.get(scope)
        if session is not None:
            try:
                await _inject_message(
                    session, prompt, attachments, scope, context.bot, config,
                )
                # The running loop emits the matching "done" once this
                # injected turn completes.
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    # A live session implies a bound context; the fallback only
                    # keeps the notification well-formed if that ever slips.
                    title=await _get_context_name(scope, config, db) or "",
                    todos=_scope_todos.get(scope),
                )
            except _DeadTransport:
                # Transport is dead — the existing task is stuck in
                # receive_response() against a closed subprocess. Tear it
                # down and start a fresh task; the SDK will resume the
                # same session_id from disk so conversation continuity is
                # preserved.
                await _tear_down_dead_task(scope)
                try:
                    await send_rich(
                        context.bot, scope.chat_id,
                        "↻ Session dropped, resuming...",
                        thread_id=scope.thread_id,
                    )
                except Exception:
                    logger.debug(
                        "Failed to send session-restart notice for %s", scope,
                    )
                await _start_agent_task(
                    prompt, attachments, scope, config, db, context,
                    user_id=user_id, is_private_chat=is_private_chat,
                )
        else:
            # Session is still being set up -- queue for injection once ready.
            if scope not in _setup_queues:
                _setup_queues[scope] = []
            _setup_queues[scope].append((prompt, attachments))
            logger.info(
                "Session not ready for scope %s, queued for injection (depth: %d)",
                scope, len(_setup_queues[scope]),
            )
            try:
                await send_rich(
                    context.bot,
                    scope.chat_id,
                    "\u23f3 Setting up session... message will be "
                    "injected shortly.",
                    thread_id=scope.thread_id,
                )
            except Exception:
                logger.debug("Failed to send setup-queue notification for scope %s", scope)


class _DeadTransport(Exception):
    """Raised by _inject_message when the SDK transport is no longer writable.

    Signals to the dispatcher that the existing agent task is dead and the
    message should be redelivered via a fresh session.
    """


async def _tear_down_dead_task(scope: ChatScope) -> None:
    """Cancel a stuck agent task whose subprocess transport is dead.

    After this returns, _start_agent_task can be called safely —
    get_or_create_session detects the dead client via _is_client_alive
    and creates a fresh one, resuming the same session_id.
    """
    # Evict from injectable map first so no other concurrent dispatcher
    # tries to inject into the dead session.
    _injectable_sessions.pop(scope, None)
    _setup_queues.pop(scope, None)
    await _cancel_running(scope)


async def _inject_message(
    session: Any,
    prompt: str,
    attachments: list[FileAttachment],
    scope: ChatScope,
    bot: Bot,
    config: Config | None = None,
) -> None:
    """Inject a user message into a live agent session.

    The message is sent via ``session.client.query()`` which writes to
    the CLI subprocess stdin.  The already-running ``receive_response()``
    iterator will pick up the resulting events naturally.

    Raises _DeadTransport if the CLI subprocess is no longer writable
    (sandbox exited, subprocess crashed). The caller is responsible for
    tearing down the stale task and restarting with a fresh session.
    """
    attachment_paths: list[Path] = []
    if attachments:
        attachment_paths = await asyncio.to_thread(
            save_attachments, attachments, scope.chat_id,
        )

        # For containerized contexts, copy into the container and use
        # container-side paths in the prompt.
        prompt_paths = attachment_paths
        if session.sandbox is not None:
            prompt_paths = await session.sandbox.copy_files_in(
                attachment_paths,
            )

        actual_prompt = build_prompt_with_attachments(prompt, prompt_paths)
    else:
        actual_prompt = prompt

    # Track attachment paths for cleanup in _run()'s finally block.
    if attachment_paths:
        track_turn_attachments(scope, attachment_paths)

    _reinject_runtime_credentials(session)

    try:
        await submit_query(session, actual_prompt)
        logger.info(
            "Injected message into live session for scope %s: %s",
            scope, actual_prompt[:100],
        )
    except (CLIConnectionError, BrokenPipeError) as exc:
        logger.warning(
            "Dead transport on inject for scope %s (%s); will restart session",
            scope, exc,
        )
        # Roll back the attachment-path tracking — the restarted task will
        # re-copy its own attachments from prompt/attachments.
        if attachment_paths:
            tracked = _injected_attachment_paths.get(scope)
            if tracked:
                for p in attachment_paths:
                    try:
                        tracked.remove(p)
                    except ValueError:
                        pass
        raise _DeadTransport() from exc
    except Exception:
        logger.exception("Failed to inject message for scope %s", scope)
        cleanup_attachments(attachment_paths)
        try:
            await send_rich(
                bot, scope.chat_id,
                "Failed to inject message into the running session.",
                thread_id=scope.thread_id,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Agent task
# ---------------------------------------------------------------------------


async def _start_agent_task(
    prompt: str,
    attachments: list[FileAttachment],
    scope: ChatScope,
    config: Config,
    db: aiosqlite.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int = 0,
    is_private_chat: bool = True,
) -> None:
    """Start a new agent task for *scope*.  Must only be called when no
    task is currently running for this scope."""

    resolved = await _get_context(scope, config, db)
    if resolved is None:
        # No directory to run in and no model to run with, so the turn cannot
        # start.  Say so rather than failing somewhere deeper.
        await send_no_context(context.bot, scope, config)
        return
    ctx_name, ctx_config = resolved
    # Keyed by backend: the resume id belongs to the binary that minted it,
    # and the other one rejects it.
    backend_name = effective_backend(ctx_config, config)
    session_id = await get_session_id(db, scope, ctx_name, backend_name)

    # Ensure pinned status message exists (e.g. after a restart)
    if not await get_pinned_message_id(db, scope):
        await _update_pinned_status(context.bot, scope, ctx_name, ctx_config, db, config)

    async def _run() -> None:
        draft_state = _DraftState(
            chat_id=scope.chat_id, thread_id=scope.thread_id,
            user_id=user_id, is_private_chat=is_private_chat,
            bot_token=config.telegram.token,
        )
        is_containerized = is_sandboxed(ctx_config)

        attachment_paths: list[Path] = []
        if attachments:
            attachment_paths = await asyncio.to_thread(
                save_attachments, attachments, scope.chat_id,
            )

        # Collect all attachment paths (original + injected) for cleanup.
        all_attachment_paths: list[Path] = list(attachment_paths)

        try:
            # None when Telegram could not open a Mini App, which every
            # button-builder downstream already reads as "render no button".
            _base_url: str | None = mini_app_base(config)

            async def clear_agent_overlay() -> None:
                """Return the Live Update to the plain running state.

                Every overlay is torn down through here, so a wait that ends
                any way at all — answered, denied, or the turn cancelled under
                it — leaves the same notification behind.
                """
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    title=ctx_name,
                    todos=_scope_todos.get(scope),
                )

            async def request_approval(
                tool_name: str,
                tool_input: dict[str, Any],
                tool_use_id: str,
                suggested_session_dir: str | None = None,
            ) -> bool:
                await finalize_and_reset(context.bot, draft_state)
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    title=ctx_name,
                    text=_permission_text(tool_name, tool_input),
                    awaiting_kind="approval",
                    awaiting_id=tool_use_id,
                    tool_name=tool_name,
                    todos=_scope_todos.get(scope),
                )
                try:
                    return await _send_approval_keyboard(
                        context.bot, scope.chat_id, tool_name, tool_input, tool_use_id,
                        cwd=ctx_config.directory,
                        thread_id=scope.thread_id,
                        base_url=_base_url,
                        user_id=user_id,
                        is_private_chat=is_private_chat,
                        bot_token=config.telegram.token,
                        suggested_session_dir=suggested_session_dir,
                        scope=scope,
                        context_name=ctx_name,
                    )
                finally:
                    await clear_agent_overlay()

            async def handle_questions(
                questions: list[dict[str, Any]],
            ) -> dict[str, str]:
                async def on_question_open(
                    question_id: str,
                    text: str,
                    options: list[dict[str, Any]],
                    multi_select: bool,
                    batch_id: str,
                    question_index: int,
                    question_count: int,
                ) -> None:
                    await notify_agent_status(
                        context.bot_data, config, db, scope, "running",
                        title=ctx_name,
                        text=text,
                        awaiting_kind="question",
                        awaiting_id=question_id,
                        question_options=options,
                        multi_select=multi_select,
                        question_batch_id=batch_id,
                        question_index=question_index,
                        question_count=question_count,
                        todos=_scope_todos.get(scope),
                    )

                return await _handle_ask_user_questions(
                    context.bot, scope, questions, draft_state,
                    on_question_open=on_question_open,
                    on_questions_closed=clear_agent_overlay,
                )

            async def notify_edit(
                tool_name: str, tool_input: dict[str, Any]
            ) -> None:
                # The diff is in the call's input, which the Steps view shows.
                if draft_state.transcript is not None:
                    return
                await finalize_and_reset(context.bot, draft_state)
                await _send_auto_approved_diff(
                    context.bot, scope.chat_id, tool_name, tool_input,
                    cwd=ctx_config.directory,
                    thread_id=scope.thread_id,
                    scope=scope,
                )

            async def request_host_bash(
                tool_input: dict[str, Any],
                tool_use_id: str,
                is_monitor: bool = False,
            ) -> Any:
                await finalize_and_reset(context.bot, draft_state)
                label = "host_monitor" if is_monitor else "host_bash"
                command = str(tool_input.get("command", "")).strip()
                if command:
                    short = command if len(command) <= 60 else command[:59] + "…"
                    status_text = f"Approve {label}: {short}?"
                else:
                    status_text = f"Approve {label}?"
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    title=ctx_name,
                    text=status_text,
                    awaiting_kind="approval",
                    awaiting_id=tool_use_id,
                    tool_name=label,
                    todos=_scope_todos.get(scope),
                )
                try:
                    return await _send_host_bash_approval(
                        bot=context.bot,
                        chat_id=scope.chat_id,
                        context_name=ctx_name,
                        tool_input=tool_input,
                        tool_use_id=tool_use_id,
                        thread_id=scope.thread_id,
                        is_monitor=is_monitor,
                    )
                finally:
                    await clear_agent_overlay()

            async def request_config_write(
                tool: str,
                tool_input: dict[str, Any],
                tool_use_id: str,
            ) -> str | None:
                config_path = context.bot_data.get("config_path")
                if not config_path:
                    return (
                        "This install has no config file path, so nothing "
                        "can be written to it."
                    )
                await finalize_and_reset(context.bot, draft_state)
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    title=ctx_name,
                    text=f"Approve a change to config.yaml ({tool})?",
                    awaiting_kind="approval",
                    awaiting_id=tool_use_id,
                    tool_name=tool,
                    todos=_scope_todos.get(scope),
                )
                try:
                    return await _send_config_write_approval(
                        bot=context.bot,
                        chat_id=scope.chat_id,
                        config_path=str(config_path),
                        tool=tool,
                        tool_input=tool_input,
                        tool_use_id=tool_use_id,
                        thread_id=scope.thread_id,
                        scope=scope,
                    )
                finally:
                    await clear_agent_overlay()

            # Mutable container for the latest task checklist.
            # Preserved across stream_response iterations so the pinned
            # message retains the task list when usage is updated.
            latest_todos: list[dict[str, Any]] = []

            async def on_todo_update(todos: list[dict[str, Any]]) -> None:
                latest_todos.clear()
                latest_todos.extend(todos)
                # Mirror to module state so agent-status pushes (including the
                # ones fired outside _run) can attach x-of-y progress, and push
                # the refreshed count to the live notification.
                _scope_todos[scope] = list(todos)
                await _update_pinned_status(
                    context.bot, scope, ctx_name, ctx_config, db, config,
                    todos=todos if todos else None,
                )
                await notify_agent_status(
                    context.bot_data, config, db, scope, "running",
                    title=ctx_name,
                    todos=todos,
                )

            # Load durable approval rules through the active backend's
            # policy: SDK reads ``.claude/settings.local.json``; OpenCode
            # returns ``[]`` because durable rules arrive via the
            # ``permission.asked.always`` event arm.
            from open_shrimp.client_manager import resolve_backend

            _backend = resolve_backend(
                context.bot_data.get("backend"),
                context=ctx_config,
            )
            policy = _backend.policy
            # Checklist reader for this conversation — loop-invariant, so
            # resolved once here rather than per turn.
            checklist_reader = _backend.checklist_reader(
                ctx=ctx_config,
                ctx_name=ctx_name,
                sandbox_managers=context.bot_data.get("sandbox_managers"),
                config_path=context.bot_data.get("config_path"),
            )
            persistent_rules = await policy.load_persistent_rules(
                directory=ctx_config.directory,
            )
            if persistent_rules:
                existing = _tool_approved_sessions.setdefault((scope, ctx_name), [])
                # Avoid duplicates if rules were already loaded.
                existing_set = {(r.tool_name, r.pattern) for r in existing}
                for rule in persistent_rules:
                    if (rule.tool_name, rule.pattern) not in existing_set:
                        existing.append(rule)

            cb_ctx = CallbackContext(
                request_approval=request_approval,
                handle_user_questions=handle_questions,
                is_edit_auto_approved=lambda: (scope, ctx_name) in _edit_approved_sessions,
                notify_auto_approved_edit=notify_edit,
                is_tool_auto_approved=lambda tn, ti: any(
                    _matches_rule(rule, tn, ti)
                    for rule in _tool_approved_sessions.get((scope, ctx_name), [])
                ),
                get_session_approved_dirs=lambda: list(
                    _session_approved_dirs.get((scope, ctx_name), set())
                ),
                request_host_bash_approval=request_host_bash,
                request_config_write_approval=request_config_write,
            )

            session = await get_or_create_session(
                scope=scope,
                context_name=ctx_name,
                context=ctx_config,
                session_id=session_id,
                callback_context=cb_ctx,
                bot=context.bot,
                db=db,
                config=config,
                terminal_base_url=_base_url,
                user_id=user_id,
                is_private_chat=is_private_chat,
                sandbox_manager=_select_sandbox_manager(context.bot_data, ctx_config),
                sandbox_managers=context.bot_data.get("sandbox_managers"),
                mcp_proxy=context.bot_data.get("mcp_proxy"),
                port_relay_registry=context.bot_data.get("port_relay_registry"),
                push_sender=get_push_sender(context.bot_data, config),
                backend=context.bot_data.get("backend"),
            )
            draft_state.transcript = QuietTranscript() if session.quiet else None

            # Copy attachments into sandbox (if applicable) and build prompt.
            if attachment_paths:
                prompt_paths = attachment_paths
                if session.sandbox is not None:
                    prompt_paths = await session.sandbox.copy_files_in(
                        attachment_paths,
                    )
                actual_prompt = build_prompt_with_attachments(
                    prompt, prompt_paths,
                )
            else:
                actual_prompt = prompt

            # Send the primary query.
            _reinject_runtime_credentials(session)
            await submit_query(session, actual_prompt)

            await notify_agent_status(
                context.bot_data, config, db, scope, "running",
                title=ctx_name, todos=_scope_todos.get(scope),
            )

            # Mark session as injectable so concurrent messages are
            # injected via client.query() instead of queued.
            _injectable_sessions[scope] = session

            # Drain any messages that arrived during the setup phase.
            setup_queue = _setup_queues.pop(scope, [])
            for queued_prompt, queued_attachments in setup_queue:
                queued_paths: list[Path] = []
                if queued_attachments:
                    queued_paths = await asyncio.to_thread(
                        save_attachments, queued_attachments, scope.chat_id,
                    )
                    prompt_paths = queued_paths
                    if session.sandbox is not None:
                        prompt_paths = await session.sandbox.copy_files_in(
                            queued_paths,
                        )
                    queued_actual = build_prompt_with_attachments(
                        queued_prompt, prompt_paths,
                    )
                else:
                    queued_actual = queued_prompt
                all_attachment_paths.extend(queued_paths)
                try:
                    _reinject_runtime_credentials(session)
                    await submit_query(session, queued_actual)
                    logger.info(
                        "Injected setup-queued message for scope %s: %s",
                        scope, queued_actual[:100],
                    )
                except Exception:
                    logger.exception(
                        "Failed to inject setup-queued message for scope %s",
                        scope,
                    )

            container_retries = 0
            max_container_retries = 2

            while True:
                try:
                    events = receive_events(session)
                    # Base for background-task "View output" buttons — None
                    # when there is no Mini App to open, so no button is drawn.
                    terminal_url: str | None = mini_app_base(config)
                    publish_steps = (
                        _steps_publisher(
                            db, scope,
                            base_url=terminal_url,
                            user_id=user_id,
                            bot_token=config.telegram.token,
                            is_private_chat=is_private_chat,
                        )
                        if draft_state.transcript is not None
                        else None
                    )

                    from open_shrimp.client_manager import resolve_backend

                    _active_backend = resolve_backend(
                        context.bot_data.get("backend"),
                        context=ctx_config,
                    )
                    result = await stream_response(
                        bot=context.bot,
                        chat_id=scope.chat_id,
                        events=events,
                        draft_state=draft_state,
                        allowed_tools=ctx_config.allowed_tools,
                        cwd=ctx_config.directory,
                        on_todo_update=on_todo_update,
                        terminal_base_url=terminal_url,
                        scope=scope,
                        policy=_active_backend.policy,
                        copy=_active_backend.copy(),
                        checklist_reader=checklist_reader,
                        publish_steps=publish_steps,
                    )
                    await clear_acknowledgements(context.bot, scope)

                    if result.session_id:
                        await set_session_id(
                            db, scope, ctx_name, backend_name, result.session_id
                        )

                    if result.model_usage or result.turn_usage:
                        await _update_pinned_status(
                            context.bot, scope, ctx_name, ctx_config, db, config,
                            model_usage=result.model_usage,
                            turn_usage=result.turn_usage,
                            todos=latest_todos if latest_todos else None,
                        )

                    # Per-turn backend hook.
                    try:
                        await _active_backend.on_turn_end(
                            bot=context.bot,
                            scope=scope,
                            client=session.client,
                            result=result,
                            config=config,
                            context_name=ctx_name,
                            context_config=ctx_config,
                        )
                    except Exception:
                        logger.exception(
                            "Backend.on_turn_end failed for scope %s",
                            scope,
                        )

                    # A real turn just completed and the agent is idle again
                    # (the persistent client keeps _run alive across messages,
                    # so this — not the finally block — is the per-turn "done").
                    if result.session_id is not None:
                        await notify_agent_status(
                            context.bot_data, config, db, scope, "done",
                            title=ctx_name,
                        )
                        # Turn finished: the next turn starts a fresh task
                        # list, so drop the notification's progress counts.
                        # (latest_todos is left intact — the pinned Telegram
                        # message keeps showing the list across usage updates.)
                        _scope_todos.pop(scope, None)
                        # If this scope is a picked-up event topic, the agent
                        # is now idle awaiting the operator; tell the requester
                        # their event is pending a response (once per event).
                        from open_shrimp.events.progress import (
                            notify_pending_if_needed,
                        )

                        await notify_pending_if_needed(context.bot, db, scope)

                    # Release any external waiter on this turn (e.g. the
                    # schedule runner) — the task itself stays alive.
                    signal_turn_done(scope)

                    if result.num_turns == 0 and result.session_id is None:
                        break

                    # Reset retry counter on successful iteration.
                    container_retries = 0

                except (ProcessError, CLIConnectionError):
                    if not is_containerized or container_retries >= max_container_retries:
                        raise
                    container_retries += 1
                    logger.warning(
                        "Sandbox crash detected for scope %s "
                        "(attempt %d/%d), reconnecting...",
                        scope, container_retries, max_container_retries,
                    )
                    await finalize_and_reset(context.bot, draft_state)
                    new_session = await reconnect_session(
                        scope=scope,
                        context_name=ctx_name,
                        context=ctx_config,
                        bot=context.bot,
                        db=db,
                        config=config,
                        terminal_base_url=_base_url,
                        user_id=user_id,
                        is_private_chat=is_private_chat,
                        sandbox_manager=_select_sandbox_manager(context.bot_data, ctx_config),
                        mcp_proxy=context.bot_data.get("mcp_proxy"),
                        port_relay_registry=context.bot_data.get("port_relay_registry"),
                        push_sender=get_push_sender(context.bot_data, config),
                        backend=context.bot_data.get("backend"),
                    )
                    if new_session is None:
                        raise
                    session = new_session
                    if session.quiet != (draft_state.transcript is not None):
                        draft_state.transcript = (
                            QuietTranscript() if session.quiet else None
                        )
                    _injectable_sessions[scope] = session
                    try:
                        await send_rich(
                            context.bot, scope.chat_id,
                            "Container restarted, resuming session...",
                            thread_id=scope.thread_id,
                        )
                    except Exception:
                        logger.debug("Failed to send reconnect notice")

        except asyncio.CancelledError:
            logger.info("Agent task cancelled for scope %s", scope)
        except AgentTurnError as exc:
            logger.warning("Agent aborted turn for scope %s: %s", scope, exc)
            # The aborted turn's trailing events are still queued on the live
            # client, where they would end the next turn early; the next
            # message resumes the session on a fresh one.
            try:
                await close_session(scope)
            except Exception:
                logger.debug("Failed to close aborted session for scope %s", scope)
            try:
                await send_rich(
                    context.bot, scope.chat_id,
                    escape_rich(f"The agent stopped with an error: {exc}"),
                    thread_id=scope.thread_id,
                )
            except Exception:
                logger.exception("Failed to send error message")
        except (CLIConnectionError, ProcessError) as exc:
            logger.exception("Agent task failed for scope %s", scope)
            # Close the dead session so the next message starts fresh
            # instead of reusing a broken client.
            try:
                await close_session(scope)
            except Exception:
                logger.debug("Failed to close dead session for scope %s", scope)
            try:
                if is_sandboxed(ctx_config):
                    error_text = (
                        "The sandbox process terminated unexpectedly "
                        "(possibly due to a VM shutdown). "
                        "Send a new message to restart the session."
                    )
                else:
                    error_text = (
                        "The Claude process terminated unexpectedly. "
                        "Send a new message to restart the session."
                    )
                await send_rich(
                    context.bot, scope.chat_id, error_text,
                    thread_id=scope.thread_id,
                )
            except Exception:
                logger.exception("Failed to send error message")
        except SandboxStartupError as exc:
            # No session was stored — a live one would have been returned
            # before the sandbox was ever touched — so there is nothing here
            # to close, and closing would take this scope's host monitors
            # with it.
            logger.exception("Sandbox startup failed for scope %s", scope)
            try:
                # Escaped rather than formatted, and split rather than
                # clamped: these remedies carry Windows paths and shell
                # variables, and a backslash read as markup would rewrite the
                # path the user is being told to fix.
                reply = await failure_reply(exc, config)
                for part in split_message(reply, RICH_MAX_LENGTH):
                    await send_rich(
                        context.bot, scope.chat_id, escape_rich(part),
                        thread_id=scope.thread_id,
                    )
            except Exception:
                logger.exception("Failed to send sandbox failure message")
        except Exception:
            logger.exception("Agent task failed for scope %s", scope)
            try:
                await send_rich(
                    context.bot,
                    scope.chat_id,
                    "An error occurred while processing your request.",
                    thread_id=scope.thread_id,
                )
            except Exception:
                logger.exception("Failed to send error message")
        finally:
            # Safety-net "done" for teardown paths (cancel/error) where no
            # per-turn "done" fired; notify_agent_status swallows its own errors.
            signal_turn_done(scope)
            await notify_agent_status(
                context.bot_data, config, db, scope, "done", title=ctx_name,
            )
            # Collect injected attachment paths and clean up everything.
            all_attachment_paths.extend(
                _injected_attachment_paths.pop(scope, [])
            )
            cleanup_attachments(all_attachment_paths)
            _injectable_sessions.pop(scope, None)
            _setup_queues.pop(scope, None)
            _scope_todos.pop(scope, None)
            # A cancelled or failed turn posts no answer to clear them.
            await clear_acknowledgements(context.bot, scope)
            if draft_state.session_id:
                try:
                    await set_session_id(
                        db, scope, ctx_name, backend_name, draft_state.session_id
                    )
                except Exception:
                    logger.debug(
                        "Failed to save session on cleanup for scope %s", scope
                    )
            clear_running_turn(scope)

    set_running_turn(scope, asyncio.create_task(_run()))
