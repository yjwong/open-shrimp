"""Persistent backend client manager for OpenShrimp.

Manages long-lived backend clients keyed by ChatScope, so the agent CLI
subprocess stays alive across multiple messages in the same conversation.
This avoids the "Continue from where you left off." injection that the CLI
performs when it detects an interrupted turn on session resume.

The concrete client is produced by the configured ``Backend``: the manager
constructs ``BackendOptions``, calls ``backend.make_client(opts)``, and drives
the resulting ``BackendClient`` through the protocol method set.  The
SDK-specific details (options translation, the resume-fallback retry on
connect, the subprocess liveness poke, SDK-message translation) live inside the
``claude_sdk`` adapter, not here.

Only the first message in a session uses ``--resume`` to restore history;
subsequent messages simply call ``client.query()`` on the already-connected
client.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from open_shrimp.backend import get_backend, get_backend_by_name
from open_shrimp.backend.protocol import Backend, BackendClient, BackendOptions
from open_shrimp.backend.types import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    SystemMessage,
)

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from open_shrimp.mini_app import make_web_app_button

from open_shrimp.agent import AgentEvent
from open_shrimp.config import ContextConfig, is_sandboxed, sandbox_backend
from open_shrimp.db import (
    ChatScope,
    get_inbound_event_by_pickup_scope,
    is_quiet,
)
from open_shrimp.hooks import (
    ApprovalCallback,
    EditNotifyCallback,
    ConfigWriteApprovalCallback,
    HostBashApprovalCallback,
    QuestionCallback,
)
from open_shrimp.markdown import escape_rich
from open_shrimp.rich_message import edit_rich, send_rich
from open_shrimp.sandbox import Sandbox, SandboxManager
from open_shrimp.sandbox.base import SandboxStartupError
from open_shrimp.sandbox.launch import start_sandboxed_agent
from open_shrimp.sandbox.prefetch import ProgressFn, describe_bytes, throttled
from open_shrimp.sandbox.agent_runtime import (
    AgentHandle,
    AgentRuntime,
)
from open_shrimp.sandbox.agent_runtime_watcher import (
    register_sandbox as register_cred_sandbox,
    unregister_sandbox as unregister_cred_sandbox,
)
from open_shrimp.supervisor import (
    SUPERVISOR_TOOL_NAMES,
    is_supervisor_context,
    system_prompt as supervisor_system_prompt,
)
from open_shrimp.tools import OpenShrimpTool, create_openshrimp_tools, offers_read_attachments

logger = logging.getLogger(__name__)

#: Appended to the system prompt of a session in a ``/quiet`` topic.  The
#: stream shows only the text after the turn's last tool call, so a reply
#: written for the full transcript ("as you can see above…") would point at
#: nothing.
QUIET_MODE_PROMPT = (
    "This conversation is in quiet mode. The user sees only the text you "
    "write after your last tool call, delivered as a single Telegram "
    "message. Your tool calls, their output, and any text you write before "
    "or between them are hidden behind a Steps button the user rarely "
    "opens, so never refer to them as if the user saw them.\n\n"
    "Write that final message the way a capable assistant texts back: lead "
    "with the outcome, keep it to a few short sentences, and leave out "
    "headers, bullet-point recaps of what you ran, and closing summaries. "
    "Include a file path, command, or code snippet only when the user needs "
    "it to act. If you are blocked or need a decision, say so plainly and "
    "ask one question."
)

@dataclass
class CallbackContext:
    """Mutable holder for per-message callback state.

    The ``canUseTool`` closure is bound at client creation time and cannot
    be changed.  This indirection lets per-message state (like
    ``draft_state``) be swapped in before each ``query()`` call while the
    same closure keeps referencing *this* object.
    """

    request_approval: ApprovalCallback | None = None
    handle_user_questions: QuestionCallback | None = None
    is_edit_auto_approved: Callable[[], bool] | None = None
    notify_auto_approved_edit: EditNotifyCallback | None = None
    is_tool_auto_approved: Callable[[str, dict[str, Any]], bool] | None = None
    get_session_approved_dirs: Callable[[], list[str]] | None = None
    request_host_bash_approval: HostBashApprovalCallback | None = None
    request_config_write_approval: ConfigWriteApprovalCallback | None = None


@dataclass
class AgentSession:
    """A long-lived backend client associated with a chat scope."""

    client: BackendClient
    session_id: str | None = None
    context_name: str = ""
    callback_context: CallbackContext = field(default_factory=CallbackContext)
    sandbox: Sandbox | None = None
    runtime: AgentRuntime | None = None
    mcp_proxy: Any | None = None
    wrapper_cleanup_paths: list[str] = field(default_factory=list)
    last_activity: float = field(default_factory=time.monotonic)
    in_turn: bool = False
    # The newest top-level assistant message id seen, and the newest one that
    # ended a turn.  /fork cuts a running session at the second so the turn
    # still in flight stays in the source topic.
    last_message_id: str | None = None
    last_completed_message_id: str | None = None
    # Pinned at creation so a config edit mid-turn doesn't shift the policy.
    backend: Backend | None = None
    # Whether the client was built for a ``/quiet`` topic.  The stream renders
    # from this rather than re-reading the setting, so it always matches the
    # system prompt the agent was given.
    quiet: bool = False


_active_sessions: dict[ChatScope, AgentSession] = {}

# The configured top-level backend; ``None`` until ``run_bot`` calls
# ``set_default_backend``.  Pre-startup callers (tests, scope-less paths)
# fall back to ``get_backend({})`` which honours the registry default.
_default_backend: Backend | None = None


def set_default_backend(backend: Backend) -> None:
    """Install the process-wide default backend (called once at startup)."""
    global _default_backend
    _default_backend = backend


def resolve_backend(
    backend: "Backend | None" = None,
    *,
    scope: "ChatScope | None" = None,
    context: "ContextConfig | None" = None,
) -> Backend:
    """Resolve which backend should serve a given call site.

    Resolution order:
    * ``context``: the backend named by ``context.backend`` — declarative
      per-context override wins over any caller-supplied default. A session
      pinned to a different backend will be rebuilt downstream.
    * ``backend``: explicit caller-supplied backend (e.g., a session-pinned
      one threaded through a reconnect path).
    * ``scope``: the live session's pinned backend.
    * Otherwise: the top-level default.
    """
    if context is not None and context.backend is not None:
        return get_backend_by_name(context.backend)
    if backend is not None:
        return backend
    if scope is not None:
        existing = _active_sessions.get(scope)
        if existing is not None and existing.backend is not None:
            return existing.backend
    return _default_backend or get_backend({})

def context_computer_use_enabled(context: "ContextConfig") -> bool:
    """Whether the context's own config enables computer use.

    The context flag — not a sandbox capability probe — is the signal:
    backends that serve screenshots from a live frame have no shared
    screenshots directory, so probing one would miss them.  A phone-use
    context also carries the computer-use desktop.
    """
    return bool(
        context.sandbox is not None
        and (context.sandbox.computer_use or context.sandbox.phone_use)
    )


# Idle session timeout: sessions with no activity for this long are closed.
_IDLE_TIMEOUT: float = 30 * 60  # 30 minutes
_idle_sweep_task: asyncio.Task[None] | None = None

# Per-context lock: serialises sandbox creation so two scopes sharing
# the same libvirt context don't race on VM boot / virtiofsd / ports.  It is
# keyed by context name while the assets a cold boot downloads are cached per
# user, so it is not what stands between two contexts — or a front end's
# prefetch — reaching for the same file; ``sandbox.prefetch.exclusive`` is.
_context_locks: dict[str, asyncio.Lock] = {}

# How often a first-turn download re-writes its chat message.  Telegram
# rate-limits edits to a single message, and a bot editing every few seconds
# for the length of a multi-gigabyte transfer is throttled by the API rather
# than by us — at which point the message stops moving at all.  The build log
# carries the fine-grained version for anyone who wants it.
_CHAT_PROGRESS_INTERVAL: float = 20.0


#: What the chat says while a cold sandboxed context downloads what it boots
#: from.  Two of the four sandbox backends build no container and the wait is
#: mostly a download, so it names neither.  A host CLI fetch supplies its own
#: lead, which the backend owns — see ``Backend.host_prefetch``.
_SANDBOX_BOOT_LEAD = "Starting your project for the first time"


def _first_turn_text(
    lead: str, done: int | None = None, total: int | None = None,
) -> str:
    """What the chat says while a first turn waits on a download.

    The byte clause is left out until the first bytes land, because the opening
    message is sent before the transfer has anything to report and "0%" reads
    as stuck rather than as starting.
    """
    counted = "" if done is None else f" — {describe_bytes(done, total)}"
    return f"{lead}{counted}. This only happens once."


def _chat_progress_sink(
    bot: Bot,
    message: Any,
    keyboard: InlineKeyboardMarkup | None,
    lead: str = _SANDBOX_BOOT_LEAD,
) -> ProgressFn:
    """A progress sink keeping *message* current with a first-turn download.

    Edited in place rather than re-sent: a transfer that reports itself in
    twenty new messages is worse company than one that reports itself in
    none.  *keyboard* rides on every edit because an edit replaces the markup
    with whatever it carries, and a "View build log" button that disappears
    partway through a ten-minute wait takes the only detailed view with it.
    Outside a sandbox there is no build log to link, so it is ``None`` there
    and the markup is simply absent.

    It is called from the worker thread a sandbox lifecycle — or a
    ``to_thread``-wrapped CLI fetch — runs on, so each edit is handed back to
    the loop that owns *bot*.  Nothing waits on the result: a rejected edit
    costs this message one update, and a download is not the place to raise
    about it.
    """
    loop = asyncio.get_running_loop()

    async def edit(text: str) -> None:
        try:
            await edit_rich(
                bot, message.chat_id, message.message_id, text,
                reply_markup=keyboard,
            )
        except Exception:
            logger.debug(
                "Could not update the sandbox progress message", exc_info=True,
            )

    def report(done: int, total: int | None) -> None:
        text = escape_rich(_first_turn_text(lead, done, total))
        try:
            asyncio.run_coroutine_threadsafe(edit(text), loop)
        except RuntimeError:
            # A loop that has closed under a shutdown takes the message with
            # it.  The download is not the thing that went wrong and must not
            # be the thing that fails.
            logger.debug("No loop left to report sandbox progress to")

    return throttled(report, interval=_CHAT_PROGRESS_INTERVAL)

# Scopes that have already been warned about degraded (proxy-less) tool
# availability, so the warning fires at most once per scope per process.
_tools_degraded_warned: set[ChatScope] = set()


async def _warn_tools_degraded_once(bot: Bot, scope: ChatScope) -> None:
    """Tell the user once that OpenShrimp tools are unavailable this run.

    Best-effort: never let a failed Telegram send break the turn.
    """
    if scope in _tools_degraded_warned:
        return
    _tools_degraded_warned.add(scope)
    try:
        await send_rich(
            bot,
            scope.chat_id,
            "⚠️ File, topic, schedule, and host tools are unavailable "
            "this session — the local tool server didn't start. "
            "Restart OpenShrimp to restore them.",
            thread_id=scope.thread_id,
        )
    except Exception:
        logger.debug(
            "Failed to send degraded-tools warning to %s", scope,
            exc_info=True,
        )


async def _notify_backend_swapped(
    bot: Bot, scope: ChatScope, old_backend: str, new_backend: str,
) -> None:
    """Tell the user a backend change moved the conversation.

    Session ids mean nothing across backends, so the incoming one resumes
    its own session in this topic (or starts one) and nothing from the
    outgoing one carries over — without this notice the conversation would
    change under the user with no explanation.  Best-effort: never break
    the turn.
    """
    try:
        await send_rich(
            bot,
            scope.chat_id,
            f"🔄 Backend changed from {old_backend} to {new_backend} for "
            f"this context — {new_backend} picks up its own session in "
            f"this topic. Nothing from {old_backend} carries over.",
            thread_id=scope.thread_id,
        )
    except Exception:
        logger.debug(
            "Failed to send backend-swap notice to %s", scope,
            exc_info=True,
        )


async def _run_host_prefetch(
    backend: Backend, bot: Bot | None, scope: ChatScope,
) -> None:
    """Make the backend's host download, saying so while it waits.

    A sandboxed context fetches whatever it needs inside
    ``provision_workspace``, under a boot message that is already on screen and
    counted into the build log.  This is the path with no sandbox to hide
    behind, where tens of megabytes arriving with nothing in the chat is
    indistinguishable from a hang.

    Which download, and what to call it, is the backend's answer — this asks
    every backend the same question so the orchestrator stays free of agent
    names, the way it already is for ``make_runtime`` and ``make_tool_server``.

    The fetch is sync, so it goes to a thread — which is also what makes the
    sink's ``run_coroutine_threadsafe`` hand-back correct here.  A failure is
    left to the client spawn that follows: it raises the backend's own error,
    which says more about a missing CLI than this could.
    """
    pending = backend.host_prefetch()
    if pending is None:
        return

    progress: ProgressFn | None = None
    if bot is not None:
        message = await send_rich(
            bot,
            scope.chat_id,
            escape_rich(_first_turn_text(pending.label)),
            thread_id=scope.thread_id,
        )
        # No build log outside a sandbox, so no keyboard; the sink carries the
        # markup on every edit precisely so it can be absent.
        progress = _chat_progress_sink(bot, message, None, pending.label)

    try:
        await asyncio.to_thread(pending.fetch, progress)
    except Exception:
        logger.warning("%s failed", pending.label, exc_info=True)


async def get_or_create_session(
    scope: ChatScope,
    context_name: str,
    context: ContextConfig,
    session_id: str | None,
    callback_context: CallbackContext,
    bot: Bot | None = None,
    db: Any | None = None,
    config: Any | None = None,
    terminal_base_url: str | None = None,
    user_id: int = 0,
    is_private_chat: bool = True,
    sandbox_manager: SandboxManager | None = None,
    sandbox_managers: dict[str, SandboxManager] | None = None,
    mcp_proxy: Any | None = None,
    port_relay_registry: Any | None = None,
    push_sender: Any | None = None,
    backend: Backend | None = None,
    config_path: str | None = None,
) -> AgentSession:
    """Return an existing live session or create a new one.

    If a session already exists for *scope* with the same context,
    return it (after updating the callback context).  Otherwise build
    ``BackendOptions``, call ``backend.make_client(opts)``, connect, and
    store the resulting ``BackendClient``.

    Args:
        scope: ChatScope identifying the chat/thread.
        context_name: Name of the active context.
        context: Context configuration (directory, model, etc.).
        session_id: Session ID for ``--resume`` (only used when creating
            a new client).
        callback_context: Mutable callback holder to bind into hooks.
        backend: The agent backend to build the client from.  Optional;
            falls back to the process-wide default (``set_default_backend``)
            so existing call sites need not thread it through immediately.

    Returns:
        An ``AgentSession`` with a connected client ready for ``query()``.
    """
    backend = resolve_backend(backend, context=context)
    existing = _active_sessions.get(scope)
    if existing is not None:
        same_context = existing.context_name == context_name
        same_backend = existing.backend is backend
        if same_context and same_backend:
            if existing.client.is_alive():
                existing.callback_context.request_approval = callback_context.request_approval
                existing.callback_context.handle_user_questions = callback_context.handle_user_questions
                existing.callback_context.is_edit_auto_approved = callback_context.is_edit_auto_approved
                existing.callback_context.notify_auto_approved_edit = callback_context.notify_auto_approved_edit
                existing.callback_context.is_tool_auto_approved = callback_context.is_tool_auto_approved
                existing.callback_context.get_session_approved_dirs = callback_context.get_session_approved_dirs
                existing.callback_context.request_host_bash_approval = callback_context.request_host_bash_approval
                existing.callback_context.request_config_write_approval = callback_context.request_config_write_approval
                existing.last_activity = time.monotonic()
                logger.info(
                    "Reusing live client for scope %s context %s",
                    scope,
                    context_name,
                )
                return existing
            else:
                logger.warning(
                    "CLI process dead for scope %s context %s, closing stale session",
                    scope,
                    context_name,
                )
                await close_session(scope)
        elif not same_context:
            logger.info(
                "Context changed for scope %s (%s -> %s), closing old client",
                scope,
                existing.context_name,
                context_name,
            )
            await close_session(scope)
        else:
            # The persisted mapping is keyed by backend, so *session_id* was
            # already looked up under the incoming one — nothing here has to
            # touch it.  Only the live client is wrong for this backend.
            old_backend_name = existing.backend.name if existing.backend else "?"
            logger.info(
                "Backend changed for scope %s context %s (%s -> %s), "
                "closing old client",
                scope,
                context_name,
                old_backend_name,
                backend.name,
            )
            await close_session(scope)
            if bot is not None:
                await _notify_backend_swapped(
                    bot, scope, old_backend_name, backend.name,
                )

    can_use_tool = backend.make_can_use_tool(
        request_approval=_make_approval_proxy(callback_context),
        cwd=context.directory,
        additional_directories=context.additional_directories or None,
        handle_user_questions=_make_questions_proxy(callback_context),
        is_edit_auto_approved=_make_edit_approved_proxy(callback_context),
        notify_auto_approved_edit=_make_edit_notify_proxy(callback_context),
        chat_id=scope.chat_id,
        is_tool_auto_approved=_make_tool_approved_proxy(callback_context),
        is_containerized=is_sandboxed(context),
        get_session_approved_dirs=_make_session_dirs_proxy(callback_context),
        request_host_bash_approval=_make_host_bash_approval_proxy(callback_context),
        request_config_write_approval=_make_config_write_approval_proxy(callback_context),
        policy=backend.policy,
    )

    _last_stderr: list[str] = [""]
    _stderr_repeat_count: list[int] = [0]

    def _log_stderr(line: str) -> None:
        stripped = line.rstrip()
        if stripped == _last_stderr[0]:
            _stderr_repeat_count[0] += 1
            if _stderr_repeat_count[0] in (10, 50, 100):
                logger.info(
                    "CLI stderr (repeated %d times): %s",
                    _stderr_repeat_count[0], stripped,
                )
            return
        if _stderr_repeat_count[0] > 1:
            logger.info(
                "CLI stderr (repeated %d times total): %s",
                _stderr_repeat_count[0], _last_stderr[0],
            )
        _last_stderr[0] = stripped
        _stderr_repeat_count[0] = 1
        logger.info("CLI stderr: %s", stripped)

    # Auto-approve the built-in OpenShrimp MCP tools (send_file, send_photo)
    # alongside whatever the user configured.  The ``mcp__openshrimp__*``
    # tools are served by the MCP proxy; when it failed to start
    # (``mcp_proxy is None``, degraded mode) the ``openshrimp`` server is
    # not registered, so we must NOT advertise its tools — otherwise the
    # agent would attempt calls that surface as "unknown tool" errors
    # mid-conversation.
    # A topic spawned by picking up an inbound event is bound to exactly one
    # event; that binding gates the scope-bound reply_inbound_event tool
    # (registered and auto-approved only here, and only when the source
    # provided reply routing).
    pickup_event_id: int | None = None
    if db is not None and scope.thread_id is not None:
        try:
            _pickup_row = await get_inbound_event_by_pickup_scope(
                db, scope.chat_id, scope.thread_id
            )
        except Exception:
            logger.warning(
                "Pickup-scope lookup failed for %s", scope, exc_info=True,
            )
            _pickup_row = None
        if _pickup_row is not None and _pickup_row.reply_ref is not None:
            pickup_event_id = _pickup_row.id

    allowed_tools = list(context.allowed_tools or [])
    # Seed the backend's session-start auto-approve list (the backend's
    # native vocabulary for tools whose interactive default is auto-allow
    # and which have no user-facing approval value in OpenShrimp's flow:
    # async task management, mode transitions, MCP discovery).  These
    # flow through the backend's interactive default and never reach
    # ``can_use_tool``.
    allowed_tools.extend(backend.policy.auto_approved_at_session_start())
    if mcp_proxy is not None:
        allowed_tools.append("mcp__openshrimp__send_file")
        if scope.thread_id is not None:
            allowed_tools.append("mcp__openshrimp__edit_topic")
        # Auto-approve scheduling tools when available.
        if (
            db is not None
            and config is not None
            and getattr(config, "events", None) is not None
        ):
            allowed_tools.extend([
                "mcp__openshrimp__create_schedule",
                "mcp__openshrimp__list_schedules",
                "mcp__openshrimp__delete_schedule",
            ])
        # Auto-approve read_inbound_event: read-only lookup of content the
        # user already saw in the inbox topic.
        if db is not None:
            allowed_tools.append("mcp__openshrimp__read_inbound_event")
        # Auto-approve read_attachments: it accepts only attachment ids
        # that read_inbound_event or an allowed read_conversation already
        # showed in this topic, so the approval it would ask for was already
        # given.
        if offers_read_attachments(db is not None, context.read_sources):
            allowed_tools.append("mcp__openshrimp__read_attachments")
        # Auto-approve reply_inbound_event: it only exists in a topic spawned
        # by picking up an event and can only reach that one event, so the
        # scope binding is the approval boundary.
        if pickup_event_id is not None:
            allowed_tools.append("mcp__openshrimp__reply_inbound_event")
        # Auto-approve ask_context at the parent session: it renders its
        # own tailored approval card per call, so the generic can_use_tool
        # card must not also fire (which would show the raw wire name).
        # The supervisor gets its own three tools instead.  All three read —
        # one fetches a documentation page from a host pinned in code, one
        # reports the config, one stats a path — so none has an approval to
        # ask for.
        if config is not None:
            if is_supervisor_context(context_name):
                allowed_tools.extend(
                    f"mcp__openshrimp__{name}"
                    for name in SUPERVISOR_TOOL_NAMES
                )
            else:
                allowed_tools.append("mcp__openshrimp__ask_context")
                # The form it opens is the approval: the user sees the path
                # and either saves a value they typed or cancels.
                allowed_tools.append("mcp__openshrimp__request_secret")
                # read_conversation posts its own Allow/Deny card on every
                # call.  Listing it here keeps the generic card from firing
                # as well, and keeps can_use_tool, where session rules and
                # the sandbox fast-path live, from ever deciding it.
                if context.read_sources:
                    allowed_tools.append("mcp__openshrimp__read_conversation")
        # Auto-approve host_monitor_stop when host escape is enabled: it only
        # kills a process OpenShrimp owns, so it needs no fresh approval (the
        # host_monitor arm already got one).  host_monitor and host_bash are
        # deliberately absent — they route through the sudo approval flow.
        if (
            context.sandbox is not None
            and context.sandbox.allow_host_escape
        ):
            allowed_tools.append("mcp__openshrimp__host_monitor_stop")
    # Auto-approve computer use tools when enabled.  A phone-use context also
    # carries the computer-use desktop, so it enables the computer_* tools too.
    _phone_use_enabled = (
        context.sandbox is not None and context.sandbox.phone_use
    )
    _computer_use_enabled = context_computer_use_enabled(context)
    if _phone_use_enabled and mcp_proxy is not None:
        allowed_tools.extend([
            "mcp__openshrimp__phone_shell",
            "mcp__openshrimp__phone_screenshot",
            "mcp__openshrimp__phone_install_apk",
        ])
    if _computer_use_enabled:
        if mcp_proxy is not None:
            allowed_tools.extend([
                "mcp__openshrimp__computer_screenshot",
                "mcp__openshrimp__computer_click",
                "mcp__openshrimp__computer_type",
                "mcp__openshrimp__computer_key",
                "mcp__openshrimp__computer_scroll",
                "mcp__openshrimp__computer_toplevel",
            ])
        # Auto-approve Playwright MCP browser tools (core + tabs,
        # always enabled).  Tool names from microsoft/playwright-mcp.
        allowed_tools.extend([
            # Core automation
            "mcp__playwright__browser_click",
            "mcp__playwright__browser_close",
            "mcp__playwright__browser_console_messages",
            "mcp__playwright__browser_drag",
            "mcp__playwright__browser_evaluate",
            "mcp__playwright__browser_file_upload",
            "mcp__playwright__browser_fill_form",
            "mcp__playwright__browser_find",
            "mcp__playwright__browser_handle_dialog",
            "mcp__playwright__browser_hover",
            "mcp__playwright__browser_navigate",
            "mcp__playwright__browser_navigate_back",
            "mcp__playwright__browser_network_requests",
            "mcp__playwright__browser_press_key",
            "mcp__playwright__browser_resize",
            "mcp__playwright__browser_run_code",
            "mcp__playwright__browser_select_option",
            "mcp__playwright__browser_snapshot",
            "mcp__playwright__browser_take_screenshot",
            "mcp__playwright__browser_type",
            "mcp__playwright__browser_wait_for",
            # Tab management
            "mcp__playwright__browser_tabs",
            # PDF (opt-in via --caps=pdf)
            "mcp__playwright__browser_pdf_save",
            # Testing assertions (opt-in via --caps=testing)
            "mcp__playwright__browser_generate_locator",
            "mcp__playwright__browser_verify_element_visible",
            "mcp__playwright__browser_verify_list_visible",
            "mcp__playwright__browser_verify_text_visible",
            "mcp__playwright__browser_verify_value",
        ])

    # When sandboxed, launch the agent inside an isolated environment.  The
    # launch fork is the *one* legitimate per-backend branch here: the
    # wrapped-CLI flavour points ``cli_path`` at a wrapper script; the
    # served-endpoint flavour returns a host-reachable endpoint that rides in
    # ``options.extra["endpoint"]``.  Everything downstream (make_client,
    # make_tool_server, options) stays backend-uniform.
    sandbox: Sandbox | None = None
    runtime: AgentRuntime | None = None
    cli_path: str | None = None
    wrapper_cleanup_paths: list[str] = []
    served_endpoint: Any = None  # the served endpoint handle, or None
    is_containerized = is_sandboxed(context)
    if is_containerized:
        assert sandbox_manager is not None, (
            "sandbox_manager is required for containerized contexts"
        )

        # Serialise sandbox boot per context_name so two scopes sharing
        # the same guest don't race on VM boot, virtiofsd startup, port
        # allocation, etc.
        ctx_lock = _context_locks.setdefault(context_name, asyncio.Lock())
        async with ctx_lock:
            # Resolved before create_sandbox so the runtime's image bundle +
            # served-launch home mounts are in hand when the sandbox is built.
            # ``make_runtime`` is pure/cheap, so computing it first is safe.
            _runtime = backend.make_runtime(
                context_name=context_name,
                model=context.model,
            )
            runtime = _runtime

            # The runtime names the guest layout and (for served launches)
            # the extra host-synced home mounts; the backends consume only the
            # served-launch's mounts.
            sandbox = sandbox_manager.create_sandbox(
                context_name,
                context,
                runtime=_runtime,
            )

            # Check if the environment needs building or the sandbox
            # needs starting — send user feedback before potentially
            # slow operations.
            needs_build = not await asyncio.to_thread(
                sandbox.environment_ready,
            )
            needs_start = not needs_build and not await asyncio.to_thread(
                sandbox.running,
            )
            boot_progress: ProgressFn | None = None
            if (needs_build or needs_start) and bot is not None:
                log_file = sandbox_manager.register_build(context_name)

                if needs_build:
                    progress_text = escape_rich(
                        _first_turn_text(_SANDBOX_BOOT_LEAD)
                    )
                else:
                    progress_text = escape_rich("Starting sandbox...")

                build_log_button = (
                    make_web_app_button(
                        "📺 View build log",
                        terminal_base_url,
                        f"/terminal/?type=container_build&id={context_name}",
                        chat_id=scope.chat_id,
                        user_id=user_id,
                        bot_token=config.telegram.token,
                        is_private_chat=is_private_chat,
                    )
                    if config is not None
                    else None
                )
                keyboard = (
                    InlineKeyboardMarkup([[build_log_button]])
                    if build_log_button
                    else None
                )
                message = await send_rich(
                    bot,
                    scope.chat_id,
                    progress_text,
                    thread_id=scope.thread_id,
                    reply_markup=keyboard,
                )
                # Only a cold environment downloads anything; a warm one that
                # merely needs starting has nothing to count.
                if needs_build:
                    boot_progress = _chat_progress_sink(bot, message, keyboard)
            else:
                log_file = None

            handle = await start_sandboxed_agent(
                sandbox,
                _runtime,
                context_name=context_name,
                backend=sandbox_backend(context),
                manager=sandbox_manager,
                log_file=log_file,
                progress=boot_progress,
            )
            # WrappedCLI → cli_path; ServedEndpoint → endpoint.
            cli_path = handle.cli_path
            wrapper_cleanup_paths = handle.cleanup_paths
            served_endpoint = handle.endpoint
            if served_endpoint is not None:
                logger.info(
                    "Sandbox context '%s': using served endpoint %s",
                    context_name,
                    served_endpoint.base_url,
                )
            else:
                logger.info(
                    "Sandbox context '%s': using wrapper %s",
                    context_name,
                    cli_path,
                )
    else:
        await _run_host_prefetch(backend, bot, scope)

    # Backend-specific overflow: the sandbox-provided served endpoint rides in
    # ``extra`` (it is not an honoured-intersection field).  When no sandbox
    # supplies one, it stays unset → the client spawns its own host-local
    # server.  Backends that don't use a served endpoint ignore ``extra``.
    extra: dict[str, Any] = {}
    if served_endpoint is not None:
        extra["endpoint"] = served_endpoint
    extra["handle_questions"] = _make_opencode_questions_proxy(callback_context)

    options = BackendOptions(
        cwd=context.directory,
        model=context.model,
        effort=context.effort,
        allowed_tools=allowed_tools,
        disallowed_tools=context.disallowed_tools or None,
        add_dirs=context.additional_directories,
        setting_sources=["project", "user", "local"],
        include_partial_messages=True,
        stderr=_log_stderr,
        can_use_tool=can_use_tool,
        cli_path=cli_path,
        max_buffer_size=10 * 1024 * 1024,  # 10MB
        extra=extra,
    )

    system_prompt_parts: list[str] = []

    if is_supervisor_context(context_name):
        system_prompt_parts.append(supervisor_system_prompt())

    if scope.thread_id is not None:
        system_prompt_parts.append(
            "This conversation is in a Telegram forum topic. "
            "After your first response, use the edit_topic tool to set "
            "a concise title (max 128 chars) summarizing the conversation. "
            "If the topic changes significantly later, update the title "
            "again."
        )

    # Read here, where the prompt is built, so the session's ``quiet`` and
    # its prompt cannot disagree.  ``/quiet`` closes the client to change both.
    quiet = db is not None and await is_quiet(db, scope)
    if quiet:
        system_prompt_parts.append(QUIET_MODE_PROMPT)

    # Computer use follows the context's flag, not a screenshots-dir probe —
    # backends that serve screenshots from a live frame have none.
    _computer_use_sandbox = sandbox if (
        sandbox is not None and _computer_use_enabled
    ) else None
    if _computer_use_sandbox is not None:
        system_prompt_parts.append(
            "This context has computer use (GUI interaction) enabled. "
            "You have access to a headless 1280x720 Linux desktop with "
            "a Wayland compositor (labwc), a web browser (Chromium), "
            "and a terminal (foot).\n\n"
            "For browser/web testing, prefer the Playwright MCP tools "
            "(browser_navigate, browser_click, browser_type, browser_snapshot, "
            "browser_screenshot, etc.) — they provide structured DOM access "
            "via accessibility snapshots which is far more reliable than "
            "pixel-based interaction. Use browser_snapshot to read the page "
            "structure before interacting.\n\n"
            "For non-browser GUI interaction (terminal, native apps, or when "
            "Playwright tools are insufficient), use the pixel-based tools: "
            "computer_screenshot to see the screen, computer_click to click "
            "at coordinates, computer_type to type text, computer_key for "
            "special keys and combos, computer_scroll to scroll, and "
            "computer_toplevel to switch between windows. Always take a "
            "screenshot first to understand the current state."
        )

    if system_prompt_parts:
        options.system_prompt = "\n\n".join(system_prompt_parts)

    # Register OpenShrimp's own MCP tools (send_file, edit_topic, schedules,
    # host_bash, computer use) over the MCP proxy's host-loopback HTTP
    # endpoint so the agent can reach them.  The handlers run in *this*
    # process; the HTTP hop is transport only and adds no sandbox boundary.
    if bot is not None:
        mcp_servers: dict[str, Any] = {}

        # Sudo mode (host_bash) is registered only when the context's
        # sandbox config explicitly opts in. Commands run with cwd set to
        # the context's source directory so they operate on the same tree
        # the agent sees inside the sandbox, just unsandboxed.
        _host_bash_workdir: str | None = None
        if (
            context.sandbox is not None
            and context.sandbox.allow_host_escape
        ):
            _host_bash_workdir = context.directory

        if mcp_proxy is not None:
            def _tool_factory() -> list[OpenShrimpTool]:
                return create_openshrimp_tools(
                    bot=bot, chat_id=scope.chat_id, thread_id=scope.thread_id,
                    db=db, config=config,
                    sandbox=sandbox,
                    context_name=context_name,
                    computer_use=_computer_use_enabled,
                    phone_use=_phone_use_enabled,
                    user_id=user_id,
                    is_private_chat=is_private_chat,
                    host_bash_workdir=_host_bash_workdir,
                    terminal_base_url=terminal_base_url,
                    sandbox_managers=sandbox_managers,
                    mcp_proxy=mcp_proxy,
                    port_relay_registry=port_relay_registry,
                    push_sender=push_sender,
                    pickup_event_id=pickup_event_id,
                    config_path=config_path,
                )

            # Some sandbox backends can't reach host loopback services
            # directly (the HCS NAT gateway forwards egress but not inbound to
            # the host).  Those expose ``ensure_host_port_forward`` to bring up
            # a guest→host relay for the proxy port before it is addressed.
            if (
                is_containerized
                and sandbox is not None
                and hasattr(sandbox, "ensure_host_port_forward")
            ):
                try:
                    sandbox.ensure_host_port_forward(mcp_proxy.port)
                except Exception:
                    logger.warning(
                        "Failed to set up guest→host forward for the MCP proxy",
                        exc_info=True,
                    )

            # Sandboxed CLIs must reach the host proxy via the sandbox's
            # host address; non-sandboxed CLIs use loopback.
            host_ip = (
                sandbox.host_address
                if is_containerized and sandbox is not None
                else "127.0.0.1"
            )
            # The backend selects the installer; the manager calls it with
            # the proxy handle and scope identity.
            install_tools = backend.make_tool_server(_tool_factory)
            mcp_servers["openshrimp"] = install_tools(
                mcp_proxy,
                _tool_factory,
                context_name=context_name,
                chat_id=scope.chat_id,
                thread_id=scope.thread_id,
                user_id=user_id,
                host_ip=host_ip,
            )
        else:
            # Degraded mode: the proxy failed to start, so OpenShrimp tools
            # cannot be served.  Omit the server entirely (the matching
            # ``allowed_tools`` appends were already skipped above) and warn
            # the user once.  host_bash hook wiring is also moot here since
            # the tool is absent.
            logger.warning("OpenShrimp tools omitted: MCP proxy unavailable.")
            await _warn_tools_degraded_once(bot, scope)

        # Add Playwright MCP for structured browser automation in
        # computer-use contexts.  The CLI runs inside the sandbox,
        # so it spawns the Playwright MCP server as a child process
        # inside the sandbox automatically.
        if _computer_use_sandbox is not None:
            mcp_servers["playwright"] = {
                "command": "npx",
                "args": [
                    "@playwright/mcp",
                    "--cdp-endpoint", "http://localhost:9222",
                    "--caps", "pdf",
                ],
            }

        # Keep MCP server credentials on the host; sandbox sees only
        # HTTP endpoints via the proxy.  Covers stdio MCP servers
        # (spawned on the host) and HTTP/SSE MCP servers (reverse-
        # proxied so OAuth tokens stay on the host).
        if is_containerized and mcp_proxy is not None and sandbox is not None:
            mcp_source = backend.mcp_config_source()
            stdio_servers = mcp_source.stdio_servers(context)
            http_servers = mcp_source.http_servers(context)
            if stdio_servers or http_servers:
                token = mcp_proxy.register_context(
                    context_name,
                    servers=stdio_servers or None,
                    http_servers=http_servers or None,
                )
                host_ip = sandbox.host_address
                for name in stdio_servers:
                    mcp_servers[name] = {
                        "type": "http",
                        "url": mcp_proxy.get_proxy_url(
                            context_name, name, host_ip
                        ),
                        "headers": {
                            "Authorization": f"Bearer {token}",
                        },
                    }
                for name, http_cfg in http_servers.items():
                    mcp_servers[name] = {
                        "type": http_cfg.transport,
                        "url": mcp_proxy.get_http_proxy_url(
                            context_name, name, host_ip
                        ),
                        "headers": {
                            "Authorization": f"Bearer {token}",
                        },
                    }
                logger.info(
                    "Injected %d stdio + %d HTTP proxied MCP server(s) "
                    "for sandboxed context '%s': stdio=[%s] http=[%s]",
                    len(stdio_servers),
                    len(http_servers),
                    context_name,
                    ", ".join(stdio_servers),
                    ", ".join(http_servers),
                )

        options.mcp_servers = mcp_servers

    if session_id:
        options.resume = session_id
        logger.info(
            "Creating new client for scope %s: resuming session %s in %s",
            scope,
            session_id,
            context.directory,
        )
    else:
        logger.info(
            "Creating new client for scope %s: new session in %s",
            scope,
            context.directory,
        )

    # The backend builds (does not connect) the client; ``connect()`` owns the
    # resume-fallback retry.  Backends surface the fallback differently:
    #
    # * One rebuilds its inner client with ``resume`` cleared and mutates *this*
    #   ``options.resume`` to None — so a stale resume reads back as
    #   ``options.resume is None``.  Its ``client.session_id`` is not populated
    #   until the first ``receive_response`` (the init message), so we cannot
    #   rely on it here.
    # * Another validates the resume target in ``connect()`` and, on a stale
    #   resume, creates a fresh session — leaving ``client.session_id`` already
    #   set to the *new* id at connect time (it does not touch ``options.resume``).
    #
    # Reconcile both: prefer the client's own post-connect view when it has
    # one, else fall back to the ``options.resume`` signal.
    client = backend.make_client(options)
    await client.connect()
    if session_id:
        client_sid = client.session_id
        if client_sid is not None:
            session_id = client_sid
        elif options.resume is None:
            session_id = None

    session = AgentSession(
        client=client,
        session_id=session_id,
        context_name=context_name,
        callback_context=callback_context,
        sandbox=sandbox,
        runtime=runtime,
        # Always thread the proxy through: it now serves OpenShrimp's own
        # tools for every context (not just sandboxed ones), so its tool
        # scope must be unregistered on close regardless of containerisation.
        mcp_proxy=mcp_proxy,
        wrapper_cleanup_paths=wrapper_cleanup_paths,
        backend=backend,
        quiet=quiet,
    )

    # Register this sandbox for host-side credential syncing.  The watcher
    # only starts when the runtime declares a non-default
    # ``watch_host_credentials`` body *and* host credentials are present —
    # a runtime that re-injects per dispatch (or has no host store at all)
    # is a no-op here.
    if sandbox is not None and runtime is not None:
        home_dir = runtime.home_mount.host_dir
        if home_dir.exists():
            register_cred_sandbox(
                runtime.name,
                context_name,
                home_dir,
                write=runtime.write_cred_target,
                watch=runtime.watch_host_credentials,
                host_credentials_available=runtime.host_credentials_available,
            )

    _active_sessions[scope] = session
    return session


async def reconnect_session(
    scope: ChatScope,
    context_name: str,
    context: ContextConfig,
    bot: Bot | None = None,
    db: Any | None = None,
    config: Any | None = None,
    terminal_base_url: str | None = None,
    user_id: int = 0,
    is_private_chat: bool = True,
    sandbox_manager: SandboxManager | None = None,
    sandbox_managers: dict[str, SandboxManager] | None = None,
    mcp_proxy: Any | None = None,
    port_relay_registry: Any | None = None,
    push_sender: Any | None = None,
    backend: Backend | None = None,
) -> AgentSession | None:
    """Reconnect after a mid-session container crash.

    Closes the dead session, ensures the container is running again,
    and creates a new client that resumes the existing session.

    Returns the new ``AgentSession``, or ``None`` if reconnection fails.
    """
    old_session = _active_sessions.get(scope)
    if old_session is None:
        return None

    session_id = old_session.session_id
    callback_context = old_session.callback_context
    # Never cross backends on reconnect; explicit ``backend`` still wins.
    if backend is None:
        backend = old_session.backend

    # Tear down the dead client (ignore errors — it's already dead).
    await close_session(scope)

    if not session_id:
        logger.warning(
            "Cannot reconnect scope %s: no session_id to resume", scope
        )
        return None

    logger.info(
        "Reconnecting scope %s: resuming session %s after container crash",
        scope, session_id,
    )

    try:
        return await get_or_create_session(
            scope=scope,
            context_name=context_name,
            context=context,
            session_id=session_id,
            callback_context=callback_context,
            bot=bot,
            db=db,
            config=config,
            terminal_base_url=terminal_base_url,
            user_id=user_id,
            is_private_chat=is_private_chat,
            sandbox_manager=sandbox_manager,
            sandbox_managers=sandbox_managers,
            mcp_proxy=mcp_proxy,
            port_relay_registry=port_relay_registry,
            push_sender=push_sender,
            backend=backend,
        )
    except SandboxStartupError:
        # Not a reconnect that failed — a machine that lost a prerequisite
        # mid-session.  Flattening it to ``None`` would cost the caller the
        # one answer that says what to do about it.
        raise
    except Exception:
        logger.exception(
            "Failed to reconnect session for scope %s", scope
        )
        return None


async def close_session(scope: ChatScope) -> None:
    """Close and remove the session for *scope*, if any."""
    # Kill any host monitors bound to this scope first: they stream host-side
    # process output into the session, and a live monitor must not outlive the
    # session it dispatches into (covers /clear, context switch, shutdown).
    from open_shrimp import host_monitor

    await host_monitor.stop_scope_monitors(scope)

    # Retire any card still on screen: the client about to be disconnected is
    # the only thing that could have acted on a tap.
    from open_shrimp.handlers.approval import retire_pending_approvals

    await retire_pending_approvals(scope)

    session = _active_sessions.pop(scope, None)
    if session is None:
        return
    # Unregister from credential syncing if this was a sandboxed session.  The
    # watcher target is keyed by (runtime, context), so a sibling topic on the
    # *other* runtime must not keep this target alive for a home nothing
    # writes to any more.
    if session.sandbox is not None and session.runtime is not None:
        ctx = session.context_name
        rt = session.runtime.name
        still_used = any(
            s.context_name == ctx
            and s.sandbox is not None
            and s.runtime is not None
            and s.runtime.name == rt
            for s in _active_sessions.values()
        )
        if not still_used:
            unregister_cred_sandbox(rt, ctx)
    # Unregister proxied MCP servers when no other session needs them.
    if session.mcp_proxy is not None:
        ctx = session.context_name
        still_used = any(
            s.context_name == ctx and s.mcp_proxy is not None
            for s in _active_sessions.values()
        )
        if not still_used:
            await session.mcp_proxy.unregister_context(ctx)
    try:
        async with asyncio.timeout(5):
            await session.client.disconnect()
        logger.info("Closed client for scope %s", scope)
    except (Exception, TimeoutError):
        logger.debug("Error/timeout closing client for scope %s", scope, exc_info=True)
    # Clean up per-session temp files (wrapper script, sandbox profile, etc.).
    # The sandbox itself is shared across sessions and managed by the
    # SandboxManager.
    for path in session.wrapper_cleanup_paths:
        Path(path).unlink(missing_ok=True)
        logger.debug("Removed temp file %s", path)


async def close_all_sessions() -> None:
    """Close all active sessions (for shutdown).

    Runs all disconnects in parallel so shutdown latency is dominated by
    the slowest single client (up to the 5s per-client timeout in
    ``close_session``), not the sum across every active scope.
    """
    scopes = list(_active_sessions.keys())
    if not scopes:
        return
    await asyncio.gather(
        *(close_session(scope) for scope in scopes),
        return_exceptions=True,
    )


async def close_sessions_for_context(context_name: str) -> int:
    """Close all active sessions bound to *context_name*.

    Returns the number of sessions closed.  Used before sandbox
    reboot/reset so SDK subprocesses don't orphan onto a dead runtime.
    """
    scopes = [
        scope for scope, session in _active_sessions.items()
        if session.context_name == context_name
    ]
    if not scopes:
        return 0
    await asyncio.gather(
        *(close_session(scope) for scope in scopes),
        return_exceptions=True,
    )
    return len(scopes)


def _stale_scopes(now: float) -> list[ChatScope]:
    """Scopes whose session has been idle past ``_IDLE_TIMEOUT``.

    A session processing a turn or parked on an unanswered approval is never
    stale: either can legitimately stream no messages for longer than the
    idle timeout.
    """
    from open_shrimp.handlers.state import has_pending_approval

    return [
        scope for scope, session in _active_sessions.items()
        if now - session.last_activity > _IDLE_TIMEOUT
        and not session.in_turn
        and not has_pending_approval(scope)
    ]


async def _close_stale_scope(scope: ChatScope) -> None:
    """Close *scope* only if it remains idle when dispatch is excluded."""
    from open_shrimp.handlers.state import _scope_dispatch_locks

    lock = _scope_dispatch_locks.setdefault(scope, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if scope not in _stale_scopes(now):
            return
        session = _active_sessions[scope]
        logger.info(
            "Closing idle session for scope %s (idle %.0fs)",
            scope,
            now - session.last_activity,
        )
        await close_session(scope)


async def _sweep_idle_sessions() -> None:
    """Periodically close sessions that have been idle too long."""
    while True:
        await asyncio.sleep(60)
        now = time.monotonic()
        stale = _stale_scopes(now)
        for scope in stale:
            await _close_stale_scope(scope)


def start_idle_sweep() -> None:
    """Start the background idle-session sweep task."""
    global _idle_sweep_task
    if _idle_sweep_task is None or _idle_sweep_task.done():
        _idle_sweep_task = asyncio.create_task(_sweep_idle_sessions())
        logger.info("Started idle session sweep (timeout=%ds)", _IDLE_TIMEOUT)


def stop_idle_sweep() -> None:
    """Cancel the idle-session sweep task."""
    global _idle_sweep_task
    if _idle_sweep_task is not None:
        _idle_sweep_task.cancel()
        _idle_sweep_task = None


def get_session(scope: ChatScope) -> AgentSession | None:
    """Return the active session for *scope*, or None."""
    return _active_sessions.get(scope)


async def stop_background_task(scope: ChatScope, task_id: str) -> bool:
    """Send a stop signal for a background task.  Returns True on success."""
    session = _active_sessions.get(scope)
    if session is None:
        logger.warning("No active session for scope %s to stop task %s", scope, task_id)
        return False
    try:
        logger.info("Sending stop signal for task %s in scope %s", task_id, scope)
        await session.client.stop_task(task_id)
        logger.info("Stop signal sent successfully for task %s", task_id)
        return True
    except Exception:
        logger.exception("Failed to stop task %s for scope %s", task_id, scope)
        return False


def has_session(scope: ChatScope) -> bool:
    """Return True if *scope* has a live session."""
    return scope in _active_sessions


def _reinject_runtime_credentials(session: AgentSession) -> None:
    """Re-run the runtime's ``inject`` hook against the sandbox home.

    No-op when the runtime declares ``re_inject_on_dispatch=False`` (the
    default).  See :class:`AgentRuntime` for the refresh model.  Best-effort:
    a failing inject must not block the query.
    """
    runtime = session.runtime
    if runtime is None or not runtime.re_inject_on_dispatch:
        return
    try:
        runtime.inject(runtime.home_mount.host_dir)
    except Exception:
        logger.debug(
            "Per-dispatch credential re-inject failed for runtime %s",
            runtime.name, exc_info=True,
        )


async def query_and_stream(
    session: AgentSession,
    prompt: str,
) -> AsyncIterator[AgentEvent]:
    """Send a query on an existing session and yield events."""
    logger.info("Sending query on live client: %s", prompt[:200])
    _reinject_runtime_credentials(session)
    await submit_query(session, prompt)
    async for message in receive_events(session):
        yield message


async def submit_query(session: AgentSession, prompt: str) -> None:
    """Submit a query and mark the session busy until its terminal result."""
    was_in_turn = session.in_turn
    session.in_turn = True
    session.last_activity = time.monotonic()
    try:
        await session.client.query(prompt)
    except BaseException:
        session.in_turn = was_in_turn
        raise


async def receive_events(
    session: AgentSession,
) -> AsyncIterator[AgentEvent]:
    """Yield events from an existing session without sending a new query.

    Use this when ``session.client.query()`` has already been called
    separately (e.g. for message-injection support).
    """
    async for message in session.client.receive_response():
        if isinstance(message, SystemMessage):
            sid = getattr(message, "session_id", None)
            if sid:
                session.session_id = sid
        elif isinstance(message, AssistantMessage):
            if message.parent_tool_use_id is None:
                # The agent also starts turns nobody submitted, to report on
                # a finished background task.
                session.in_turn = True
                if message.message_id:
                    session.last_message_id = message.message_id
        elif isinstance(message, StreamEvent):
            if message.parent_tool_use_id is None:
                session.in_turn = True
        elif isinstance(message, ResultMessage):
            if message.session_id:
                session.session_id = message.session_id
            if session.last_message_id is not None:
                session.last_completed_message_id = session.last_message_id
            session.in_turn = False
        session.last_activity = time.monotonic()
        yield message


def _make_approval_proxy(
    ctx: CallbackContext,
) -> ApprovalCallback:
    async def _proxy(
        tool_name: str,
        tool_input: dict[str, Any],
        tool_use_id: str,
        suggested_session_dir: str | None = None,
    ) -> bool:
        if ctx.request_approval is None:
            logger.warning("No approval callback set, denying tool %s", tool_name)
            return False
        return await ctx.request_approval(
            tool_name, tool_input, tool_use_id, suggested_session_dir,
        )

    return _proxy


def _make_questions_proxy(
    ctx: CallbackContext,
) -> QuestionCallback:
    async def _proxy(
        questions: list[dict[str, Any]],
    ) -> dict[str, str]:
        if ctx.handle_user_questions is None:
            logger.warning("No question callback set, returning empty answers")
            return {}
        return await ctx.handle_user_questions(questions)

    return _proxy


def _make_opencode_questions_proxy(
    ctx: CallbackContext,
) -> Callable[[list[dict[str, Any]]], Any]:
    async def _proxy(
        questions: list[dict[str, Any]],
    ) -> list[list[str]]:
        if ctx.handle_user_questions is None:
            logger.warning("No question callback set, returning empty answers")
            return []

        normalized_questions = [
            {**question, "multiSelect": bool(question.get("multiple", False))}
            for question in questions
        ]
        answers_by_question = await ctx.handle_user_questions(normalized_questions)
        answers: list[list[str]] = []
        for question in questions:
            question_text = str(question.get("question", ""))
            answer = answers_by_question.get(question_text, "")
            if question.get("multiple") and answer != "None selected":
                answers.append([
                    part.strip() for part in answer.split(", ") if part.strip()
                ])
            else:
                answers.append([answer] if answer else [])
        return answers

    return _proxy


def _make_edit_approved_proxy(
    ctx: CallbackContext,
) -> Callable[[], bool]:
    def _proxy() -> bool:
        if ctx.is_edit_auto_approved is None:
            return False
        return ctx.is_edit_auto_approved()

    return _proxy


def _make_edit_notify_proxy(
    ctx: CallbackContext,
) -> EditNotifyCallback:
    async def _proxy(
        tool_name: str, tool_input: dict[str, Any]
    ) -> None:
        if ctx.notify_auto_approved_edit is None:
            return
        await ctx.notify_auto_approved_edit(tool_name, tool_input)

    return _proxy


def _make_tool_approved_proxy(
    ctx: CallbackContext,
) -> Callable[[str, dict[str, Any]], bool]:
    def _proxy(tool_name: str, tool_input: dict[str, Any]) -> bool:
        if ctx.is_tool_auto_approved is None:
            return False
        return ctx.is_tool_auto_approved(tool_name, tool_input)

    return _proxy


def _make_session_dirs_proxy(
    ctx: CallbackContext,
) -> Callable[[], list[str]]:
    def _proxy() -> list[str]:
        if ctx.get_session_approved_dirs is None:
            return []
        return ctx.get_session_approved_dirs()

    return _proxy


def _make_config_write_approval_proxy(
    ctx: CallbackContext,
) -> ConfigWriteApprovalCallback:
    async def _proxy(
        tool: str, tool_input: dict[str, Any], tool_use_id: str,
    ) -> str | None:
        if ctx.request_config_write_approval is None:
            logger.warning(
                "config write invoked but no approval callback set; denying"
            )
            return "Config write approval is not configured."
        return await ctx.request_config_write_approval(
            tool, tool_input, tool_use_id,
        )

    return _proxy


def _make_host_bash_approval_proxy(
    ctx: CallbackContext,
) -> HostBashApprovalCallback:
    async def _proxy(
        tool_input: dict[str, Any], tool_use_id: str, is_monitor: bool,
    ) -> Any:
        if ctx.request_host_bash_approval is None:
            logger.warning(
                "host escape invoked but no approval callback set; denying"
            )
            return "denied"
        return await ctx.request_host_bash_approval(
            tool_input, tool_use_id, is_monitor,
        )

    return _proxy
