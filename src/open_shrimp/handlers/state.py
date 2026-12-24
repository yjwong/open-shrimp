"""Shared mutable state for all bot handler modules.

All module-level dictionaries, sets, and constants that are shared across
handler modules live here.  This makes cross-module coupling explicit and
avoids circular imports.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

# ---------------------------------------------------------------------------
# Forward references (to avoid importing heavy modules at module level)
# ---------------------------------------------------------------------------
# AgentSession is referenced by type only; the actual import happens at
# usage sites in the handler modules.
from open_shrimp.client_manager import AgentSession
from open_shrimp.db import ChatScope

# ---------------------------------------------------------------------------
# Per-scope running asyncio task (for cancellation)
# ---------------------------------------------------------------------------
_running_tasks: dict[ChatScope, asyncio.Task[Any]] = {}

#: ``time.monotonic()`` at which each scope's task was created, so ``/status``
#: can say how long the scope has been busy.  The task carries no start stamp
#: of its own.  Only :func:`set_running_turn` and :func:`clear_running_turn`
#: touch this and ``_running_tasks``, so the pair cannot be half-written.
_run_started_at: dict[ChatScope, float] = {}


def set_running_turn(scope: ChatScope, task: asyncio.Task[Any]) -> None:
    """Record the scope's live task and when it started."""
    _running_tasks[scope] = task
    _run_started_at[scope] = time.monotonic()


def clear_running_turn(scope: ChatScope) -> asyncio.Task[Any] | None:
    """Forget the scope's task, returning it so the caller can cancel it."""
    _run_started_at.pop(scope, None)
    return _running_tasks.pop(scope, None)


def get_run_elapsed(scope: ChatScope) -> float | None:
    """Seconds since the scope's live task started, or None when idle.

    Measures the task, which spans every message injected into it, not the
    latest turn — the persistent client keeps one task alive across turns.
    """
    if get_running_turn(scope) is None:
        return None
    started = _run_started_at.get(scope)
    return None if started is None else time.monotonic() - started


def get_running_turn(scope: ChatScope) -> asyncio.Task[Any] | None:
    """The scope's currently-running agent task, or None.

    Note the task outlives individual turns: the persistent client keeps
    it alive across messages, so it is a liveness handle, not a per-turn
    completion signal (that is :func:`arm_turn_done`).
    """
    task = _running_tasks.get(scope)
    if task is not None and not task.done():
        return task
    return None


# ---------------------------------------------------------------------------
# Per-scope turn-completion signal for externally-driven turns.  The
# schedule runner arms an event before dispatching; the agent loop fires
# it at each per-turn "done" boundary and on task teardown.  Awaiting the
# scope's asyncio task instead would never return at turn end — the
# persistent client keeps that task alive across turns.
# ---------------------------------------------------------------------------
_pending_turn_done: dict[ChatScope, asyncio.Event] = {}


def arm_turn_done(scope: ChatScope) -> asyncio.Event:
    """Arm and return a fresh turn-completion event for *scope*."""
    event = asyncio.Event()
    _pending_turn_done[scope] = event
    return event


def disarm_turn_done(scope: ChatScope, event: asyncio.Event) -> None:
    """Drop *event* if it is still the armed one for *scope*."""
    if _pending_turn_done.get(scope) is event:
        _pending_turn_done.pop(scope, None)


def signal_turn_done(scope: ChatScope) -> None:
    """Fire and disarm the pending turn-completion event, if any."""
    event = _pending_turn_done.pop(scope, None)
    if event is not None:
        event.set()

# ---------------------------------------------------------------------------
# Per-scope dispatch lock: serialises _dispatch_to_agent so two messages
# for the same scope cannot both slip through the "no task running" check
# before either sets _running_tasks[scope].
# ---------------------------------------------------------------------------
_scope_dispatch_locks: dict[ChatScope, asyncio.Lock] = {}

# ---------------------------------------------------------------------------
# Per-scope live session reference for message injection.
# Set once get_or_create_session + initial query() completes inside _run(),
# cleared in the finally block.
# ---------------------------------------------------------------------------
_injectable_sessions: dict[ChatScope, AgentSession] = {}


def is_injectable(scope: ChatScope) -> bool:
    """Whether a live turn will accept another message into it.

    False while a running scope is still in setup — the window the setup
    queue exists to cover.
    """
    return scope in _injectable_sessions

# ---------------------------------------------------------------------------
# Per-scope queue for messages that arrive during the brief setup phase
# (before the session is ready for injection).  Drained immediately once
# the session becomes injectable.
# ---------------------------------------------------------------------------
from open_shrimp.agent import FileAttachment

_setup_queues: dict[ChatScope, list[tuple[str, list[FileAttachment]]]] = {}


def queued_count(scope: ChatScope) -> int:
    """How many messages are waiting for the session to become injectable."""
    return len(_setup_queues.get(scope, ()))

# ---------------------------------------------------------------------------
# Attachment temp-file paths created by injected messages.  Cleaned up in
# _run()'s finally block after the agent has finished processing.
# ---------------------------------------------------------------------------
_injected_attachment_paths: dict[ChatScope, list[Path]] = {}


def track_turn_attachments(scope: ChatScope, paths: list[Path]) -> None:
    """Delete *paths* when *scope*'s running agent task ends."""
    _injected_attachment_paths.setdefault(scope, []).extend(paths)


# Per scope: sandbox path -> the host file it was copied from.
_guest_copies: dict[ChatScope, dict[str, Path]] = {}


async def copy_into_sandbox(
    scope: ChatScope, sandbox: Any | None, host_paths: list[Path],
) -> list[Path]:
    """The paths the agent sees *host_paths* at: copied into *sandbox* if
    there is one, else unchanged.

    Each copy is remembered for *scope* until the turn ends.  send_file runs
    on the host, where a guest path cannot be opened, and finds the host
    copy through :func:`host_copy_of`.
    """
    if sandbox is None:
        return host_paths
    guest_paths = await sandbox.copy_files_in(host_paths)
    _guest_copies.setdefault(scope, {}).update(
        zip(map(str, guest_paths), host_paths)
    )
    return guest_paths


def host_copy_of(scope: ChatScope, guest_path: str) -> Path | None:
    """The host file *scope*'s sandbox copy at *guest_path* came from."""
    return _guest_copies.get(scope, {}).get(guest_path)


def clear_turn_files(scope: ChatScope) -> list[Path]:
    """Forget *scope*'s sandbox copies; return its attachment paths, which
    the caller deletes, as the turn ends."""
    _guest_copies.pop(scope, None)
    return _injected_attachment_paths.pop(scope, [])

# ---------------------------------------------------------------------------
# Per-scope latest task checklist.  Mirrors the agent's task list so
# agent-status pushes can attach x-of-y progress counts even from emission
# points outside _run() (e.g. injection into a live turn).  Updated on every
# checklist change, cleared in _run()'s finally block.
# ---------------------------------------------------------------------------
_scope_todos: dict[ChatScope, list[dict[str, Any]]] = {}

# ---------------------------------------------------------------------------
# Pending tool approval futures: callback_data -> asyncio.Future[bool]
# ---------------------------------------------------------------------------
_approval_futures: dict[str, asyncio.Future[bool]] = {}

# ---------------------------------------------------------------------------
# Every approval card's approve-button prefix, one entry per card sender in
# ``handlers/approval.py``.
#
# The Android companion resolves a card by ``tool_use_id`` alone and has no
# way to learn which sender made it, so it probes these in order.  A sender
# missing from this tuple is one the phone can *display* — the awaiting
# overlay is pushed from the tool's own callback — and can never resolve:
# the tap answers "expired", nothing happens, and a card that by design has
# no deadline waits for a tap that will never work.  Adding a card sender
# means adding its prefix here.
#
# ``approve:`` is also the only sender that does not edit its own card when
# the future resolves, which is why it alone is marked resolved-on-phone.
# ---------------------------------------------------------------------------
STANDARD_APPROVE_PREFIX = "approve:"
HOST_BASH_APPROVE_PREFIX = "hb_approve:"
CONFIG_WRITE_APPROVE_PREFIX = "cw_approve:"
CONVERSATION_READ_APPROVE_PREFIX = "rd_approve:"
APPROVE_CALLBACK_PREFIXES: tuple[str, ...] = (
    STANDARD_APPROVE_PREFIX,
    HOST_BASH_APPROVE_PREFIX,
    CONFIG_WRITE_APPROVE_PREFIX,
    CONVERSATION_READ_APPROVE_PREFIX,
)

# ---------------------------------------------------------------------------
# Resolution source for pending approvals: tool_use_id -> "android".
# Set by the authenticated Android approve/deny endpoint just before it
# resolves the future, so the keyboard sender knows to clean up the Telegram
# message itself (the Telegram CallbackQuery path edits the message inline,
# but the phone path has no query to do so).  Popped by _send_approval_keyboard.
# ---------------------------------------------------------------------------
RESOLVED_VIA_ANDROID = "android"
_approval_resolved_via: dict[str, str] = {}

# ---------------------------------------------------------------------------
# Pending Agent tool inputs for "Show prompt" expansion: tool_use_id -> tool_input
# ---------------------------------------------------------------------------
_pending_agent_inputs: dict[str, dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Tool name for each pending approval: tool_use_id -> tool_name.
# Used to collapse verbose approval messages (e.g. Bash) to a compact
# one-liner after the user approves/denies.
# ---------------------------------------------------------------------------
_approval_tool_names: dict[str, str] = {}

# ---------------------------------------------------------------------------
# Extended metadata for pending approvals: tool_use_id -> dict with
# tool_name, tool_input, chat_id, and message_id.  Used to auto-resolve
# parallel pending approvals when an "accept all" action is taken.
# ---------------------------------------------------------------------------
_approval_metadata: dict[str, dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Live approval cards awaiting a decision, keyed by scope.  Read by the idle
# sweep (a scope waiting on a human is not idle) and by session teardown
# (a card must not outlive the client that would act on the tap).
# ---------------------------------------------------------------------------


@dataclass
class PendingApproval:
    """One live approval card and the future its buttons resolve.

    Carries its own ``bot`` and card text so a card can be retired from
    anywhere — teardown happens outside any handler that has them to hand.
    """

    chat_id: int
    message_id: int | None
    future: asyncio.Future[Any]
    bot: Any
    text: str


_pending_approvals: dict[ChatScope, list[PendingApproval]] = {}


def register_pending_approval(
    scope: ChatScope | None,
    chat_id: int,
    message_id: int | None,
    future: asyncio.Future[Any],
    bot: Any = None,
    text: str = "",
) -> PendingApproval | None:
    """Record a live approval card for *scope*; None when it has no scope."""
    if scope is None:
        return None
    entry = PendingApproval(
        chat_id=chat_id,
        message_id=message_id,
        future=future,
        bot=bot,
        text=text,
    )
    _pending_approvals.setdefault(scope, []).append(entry)
    return entry


def release_pending_approval(
    scope: ChatScope | None, entry: PendingApproval | None,
) -> None:
    """Drop a card registered by :func:`register_pending_approval`."""
    if scope is None or entry is None:
        return
    entries = _pending_approvals.get(scope)
    if entries is None:
        return
    try:
        entries.remove(entry)
    except ValueError:
        return
    if not entries:
        _pending_approvals.pop(scope, None)


def has_pending_approval(scope: ChatScope) -> bool:
    """Whether *scope* is parked on an approval the user has yet to answer."""
    return any(
        not entry.future.done() for entry in _pending_approvals.get(scope, ())
    )


def take_pending_approvals(scope: ChatScope) -> list[PendingApproval]:
    """Remove and return every live card for *scope*."""
    return _pending_approvals.pop(scope, [])


#: How many prompts outside ``_pending_approvals`` each scope is parked on.
#: Teardown cancels what is registered there; a ``host_bash`` card must
#: instead run to its own timeout so the outcome reaches the sudo audit log.
_user_waits: dict[ChatScope, int] = {}


@contextlib.contextmanager
def waiting_on_user(scope: ChatScope) -> Iterator[None]:
    """Mark *scope* as parked on the user for the duration of the block."""
    _user_waits[scope] = _user_waits.get(scope, 0) + 1
    try:
        yield
    finally:
        _user_waits[scope] -= 1
        if not _user_waits[scope]:
            del _user_waits[scope]


def is_waiting_on_user(scope: ChatScope) -> bool:
    """Whether anything in *scope* needs the user before it can go on."""
    return (
        scope in _user_waits
        or has_pending_approval(scope)
        or any(
            q.scope == scope and not q.future.done()
            for q in _question_states.values()
        )
    )


def busy_scopes() -> set[ChatScope]:
    """Every scope with a live task, a background task or an open prompt."""
    return {
        *_running_tasks,
        *_active_bg_tasks,
        *_pending_approvals,
        *_user_waits,
        *(q.scope for q in _question_states.values()),
    }


# ---------------------------------------------------------------------------
# Sessions where the user has opted into "accept all edits" for mutating
# file-access tools (Edit, Write) within the context working directory.
# Keyed by (scope, context_name).  Cleared on /clear or context switch.
# ---------------------------------------------------------------------------
_edit_approved_sessions: set[tuple[ChatScope, str]] = set()

# ---------------------------------------------------------------------------
# Per-session auto-approval rules for non-path-scoped tools (e.g.
# WebFetch, WebSearch, Bash).  Each rule can optionally carry a pattern
# (e.g. "git *" for Bash) so approval can be scoped to command prefixes.
# Cleared on /clear or context switch.
# ---------------------------------------------------------------------------
from open_shrimp.hooks import ApprovalRule

_tool_approved_sessions: dict[tuple[ChatScope, str], list[ApprovalRule]] = {}

# ---------------------------------------------------------------------------
# Session-approved directories: paths the user explicitly opted into via the
# "Allow <reading from|all edits in> <dir>/ this session" button on an
# out-of-scope file approval prompt.  Membership grants both read AND write
# access for the rest of the session (mirrors Claude Code's directory-scoped
# session approval).  Cleared on /clear or context switch.
# ---------------------------------------------------------------------------
_session_approved_dirs: dict[tuple[ChatScope, str], set[str]] = {}

# ---------------------------------------------------------------------------
# Pending session-dir approvals: short key -> (scope, ctx_name, directory).
# Telegram callback_data is limited to 64 bytes, so the directory path is
# stashed here and only a short UUID rides in the callback.
# ---------------------------------------------------------------------------
_pending_session_dirs: dict[str, tuple[ChatScope, str, str]] = {}

# ---------------------------------------------------------------------------
# Pending "Accept all <tool>" approvals: short key -> tool_name.
# Telegram callback_data is limited to 64 bytes, which long MCP names like
# ``mcp__playwright__browser_navigate`` blow past once tacked onto
# ``accept_all_tool:<tool_use_id>:``.  Stash the name here and put only a
# short UUID in the callback so the button is always offered.
# ---------------------------------------------------------------------------
_pending_tool_approvals: dict[str, str] = {}


class SessionApprovals(NamedTuple):
    """What ``(scope, context_name)`` has been told to stop asking about."""

    all_edits: bool
    tool_rules: list[ApprovalRule]
    directories: set[str]


def session_approvals(scope: ChatScope, context_name: str) -> SessionApprovals:
    """The read-side twin of :func:`clear_session_approvals`.

    One function reads the three containers so a caller outside this module
    never has to know there are three, or how each is keyed.
    """
    key = (scope, context_name)
    return SessionApprovals(
        all_edits=key in _edit_approved_sessions,
        tool_rules=list(_tool_approved_sessions.get(key, ())),
        directories=set(_session_approved_dirs.get(key, ())),
    )


def clear_session_approvals(scope: ChatScope, context_name: str) -> None:
    """Drop every session-scoped approval for *(scope, context_name)*.

    Called on /clear and on context switch so that auto-approval rules,
    accept-all-edits, and session-approved directories don't leak across
    contexts or persist after the user explicitly resets.
    """
    _edit_approved_sessions.discard((scope, context_name))
    _tool_approved_sessions.pop((scope, context_name), None)
    _session_approved_dirs.pop((scope, context_name), None)

# ---------------------------------------------------------------------------
# Per-scope backend override: scope -> backend name.  Set via /backend command.
# Cleared on /clear or context switch.  Takes precedence over the context's
# ``backend:`` key, which is what lets two topics bound to the same context run
# different backends against the same working directory.
# ---------------------------------------------------------------------------
_backend_overrides: dict[ChatScope, str] = {}

# ---------------------------------------------------------------------------
# Per-scope model override: scope -> model name.  Set via /model command.
# Cleared on /clear or context switch.  Takes precedence over context config.
# ---------------------------------------------------------------------------
_model_overrides: dict[ChatScope, str] = {}

# ---------------------------------------------------------------------------
# Per-scope effort override: scope -> effort level ("low", "medium", "high",
# "max").  Set via /effort command.  Cleared on /clear or context switch.
# Takes precedence over context config.
# ---------------------------------------------------------------------------
_effort_overrides: dict[ChatScope, str] = {}


def clear_scope_overrides(scope: ChatScope) -> None:
    """Drop every per-scope override for *scope*.

    One function drops the three so a caller never has to know there are
    three, or that a fourth arrived.  Both routes out of a context — the
    ``/context`` picker button and ``/context <name>`` — go through this, or
    the same switch leaves a different amount behind depending on which the
    user tapped.
    """
    _backend_overrides.pop(scope, None)
    _model_overrides.pop(scope, None)
    _effort_overrides.pop(scope, None)

def copy_scope_state(src: ChatScope, dst: ChatScope, context_name: str) -> None:
    """Give *dst* the overrides and session approvals *src* holds.

    The in-memory half of ``/fork``.  Lives beside
    :func:`clear_scope_overrides` and :func:`clear_session_approvals` so an
    override or approval container added later is copied wherever it is
    cleared.  Containers are copied by value: approving a tool in the fork
    must not approve it in the source.
    """
    for overrides in (_backend_overrides, _model_overrides, _effort_overrides):
        if src in overrides:
            overrides[dst] = overrides[src]
    src_key, dst_key = (src, context_name), (dst, context_name)
    if src_key in _edit_approved_sessions:
        _edit_approved_sessions.add(dst_key)
    if src_key in _tool_approved_sessions:
        _tool_approved_sessions[dst_key] = list(_tool_approved_sessions[src_key])
    if src_key in _session_approved_dirs:
        _session_approved_dirs[dst_key] = set(_session_approved_dirs[src_key])

# ---------------------------------------------------------------------------
# Per-scope additional directory overrides: (scope, context_name) -> dirs.
# Set via /add_dir command.  Persisted in DB, cached here for fast lookup.
# A key present with an empty list means "loaded, no overrides".
# A key absent means "not loaded yet" (will be populated from DB on access).
# ---------------------------------------------------------------------------
_additional_dir_cache: dict[tuple[ChatScope, str], list[str]] = {}

# ---------------------------------------------------------------------------
# Pending /add_dir confirmations: short key -> (scope, ctx_name, path).
# Telegram callback_data is limited to 64 bytes, so we store the full
# details here and put only a short UUID in the callback data.
# ---------------------------------------------------------------------------
_pending_add_dirs: dict[str, tuple[ChatScope, str, str]] = {}

# ---------------------------------------------------------------------------
# Per-scope active background tasks.  Populated by TaskStartedMessage,
# updated by TaskProgressMessage, removed by TaskNotificationMessage.
# Cleared on /clear.
# ---------------------------------------------------------------------------


@dataclass
class TrackedTask:
    """A background task being tracked."""

    task_id: str
    description: str
    task_type: str | None  # "local_bash", "local_agent", "remote_agent"
    started_at: float  # time.monotonic()
    tool_use_id: str | None = None
    session_id: str | None = None
    last_tool_name: str | None = None  # updated by TaskProgressMessage
    #: The ⏳ card announcing the task, and the keyboard it was sent with
    #: (an edit that omits the keyboard removes it).
    card_message_id: int | None = None
    card_markup: Any = None
    #: Latest progress body the policy rendered, and the one the card shows.
    #: They differ while an edit is being held back by the rate limit.
    progress_body: str | None = None
    shown_progress_body: str | None = None
    card_edited_at: float = 0.0


_active_bg_tasks: dict[ChatScope, dict[str, TrackedTask]] = {}

#: Tasks that have reported a terminal state but whose notification has not
#: arrived yet.  The CLI sends the terminal ``task_updated`` a few
#: milliseconds ahead of the ``task_notification`` carrying the report, so a
#: task dropped on the patch would leave the report's card with no
#: description and no elapsed time.  A task lands here on the first of the
#: two and is taken by the second.
_finished_bg_tasks: dict[ChatScope, dict[str, TrackedTask]] = {}

#: How many finished tasks a scope remembers.  A task whose notification
#: never arrives is evicted by the ones behind it rather than kept forever.
_FINISHED_TASK_MEMORY = 16


def active_tasks(scope: ChatScope) -> list[TrackedTask]:
    """The scope's live background tasks, oldest registration first."""
    return list(_active_bg_tasks.get(scope, {}).values())


def finish_task(scope: ChatScope, task_id: str) -> TrackedTask | None:
    """Move a task out of the active set, holding it for its notification.

    ``/tasks`` stops listing it immediately — it is finished — while the
    card the notification renders can still read its description and start
    stamp.
    """
    tracked = take_task(scope, task_id)
    if tracked is None:
        return None
    finished = _finished_bg_tasks.setdefault(scope, {})
    finished[task_id] = tracked
    while len(finished) > _FINISHED_TASK_MEMORY:
        finished.pop(next(iter(finished)))
    return tracked


def take_task(scope: ChatScope, task_id: str) -> TrackedTask | None:
    """Pop a task from the active set, dropping an emptied scope with it."""
    scope_tasks = _active_bg_tasks.get(scope)
    if scope_tasks is None:
        return None
    tracked = scope_tasks.pop(task_id, None)
    if not scope_tasks:
        _active_bg_tasks.pop(scope, None)
    return tracked


def take_finished_task(scope: ChatScope, task_id: str) -> TrackedTask | None:
    """Take a task whichever of its two terminal messages arrived first."""
    tracked = take_task(scope, task_id)
    if tracked is not None:
        return tracked
    finished = _finished_bg_tasks.get(scope)
    if finished is None:
        return None
    tracked = finished.pop(task_id, None)
    if not finished:
        _finished_bg_tasks.pop(scope, None)
    return tracked


def is_task_active(task_id: str) -> bool:
    """Check whether a background task is still active (any scope)."""
    for scope_tasks in _active_bg_tasks.values():
        if task_id in scope_tasks:
            return True
    return False


def register_transient_task(
    scope: ChatScope,
    task_id: str,
    *,
    description: str,
    task_type: str,
) -> None:
    """Register a short-lived background task in ``_active_bg_tasks``.

    The interactive stream owns task tracking for agent-driven background
    tasks (``TaskStartedMessage`` / ``TaskNotificationMessage``).  Producers
    that synthesise their own tasks (e.g. ``ask_context`` sub-queries) must
    go through this single owner rather than mutating ``_active_bg_tasks``
    directly, so the registration/cleanup invariants live in one place.
    """
    _active_bg_tasks.setdefault(scope, {})[task_id] = TrackedTask(
        task_id=task_id,
        description=description,
        task_type=task_type,
        started_at=time.monotonic(),
    )


def unregister_transient_task(scope: ChatScope, task_id: str) -> None:
    """Remove a task registered via :func:`register_transient_task`.

    Drops the scope entry entirely once its last task is gone, matching the
    interactive stream's cleanup so ``is_task_active`` stays accurate.
    """
    take_task(scope, task_id)


async def reset_scope(scope: ChatScope, ctx_name: str, db: Any) -> None:
    """Reset *scope* to a fresh session for *ctx_name*.

    The full ``/clear`` sequence: cancel any running turn, drop the live
    session and its queues, delete the persisted session mapping, and
    clear all session-scoped approvals and overrides.  Shared by
    ``clear_handler`` and the schedule runner (which resets before every
    firing).  Deliberately leaves sandbox port forwards alone — callers
    that want that cleanup (``/clear``) handle it themselves.
    """
    from open_shrimp.client_manager import close_session
    from open_shrimp.db import delete_session
    from open_shrimp.handlers.utils import _cancel_running

    await _cancel_running(scope)
    _injectable_sessions.pop(scope, None)
    _setup_queues.pop(scope, None)
    await close_session(scope)
    await delete_session(db, scope, ctx_name)
    clear_session_approvals(scope, ctx_name)
    clear_scope_overrides(scope)
    _active_bg_tasks.pop(scope, None)
    _finished_bg_tasks.pop(scope, None)


# ---------------------------------------------------------------------------
# Media group batching: media_group_id -> list of messages received so far.
# ---------------------------------------------------------------------------
_media_group_messages: dict[str, list[Any]] = {}
_media_group_tasks: dict[str, asyncio.Task[Any]] = {}

# How long to wait for additional media group messages (seconds).
_MEDIA_GROUP_WAIT: float = 0.5

# ---------------------------------------------------------------------------
# AskUserQuestion state
# ---------------------------------------------------------------------------


@dataclass
class _QuestionState:
    """State for an active AskUserQuestion inline keyboard."""

    question_id: str
    scope: ChatScope
    options: list[dict[str, Any]]
    multi_select: bool
    future: asyncio.Future[str]
    text: str = ""
    selected: set[int] = field(default_factory=set)
    other_texts: list[str] = field(default_factory=list)
    message_id: int | None = None
    waiting_for_other: bool = False
    """True when the user clicked "Other..." and we're waiting for their text input."""
    other_query: Any = None
    """The callback query that triggered the "Other..." flow, used to edit the message afterward."""
    original_text_md: str = ""
    """The original card body, saved so we can restore it after Other input."""
    bot: Any = None
    """The bot that posted the card.

    An answer from the Android companion arrives over HTTP with no
    CallbackQuery to edit the card, so the card carries the bot needed to
    retire itself (the same reason :class:`PendingApproval` does).
    """


# Pending question states: question_id -> _QuestionState
_question_states: dict[str, _QuestionState] = {}
_question_batches: dict[str, list[_QuestionState]] = {}

# Pending "Other" text input: scope -> question_id.
# When message_handler sees a text message for a scope with a pending "Other"
# input, it resolves the question instead of dispatching to the agent.
_pending_other_input: dict[ChatScope, str] = {}

# ---------------------------------------------------------------------------
# Resume command state
# ---------------------------------------------------------------------------

# Number of sessions per page in /resume list.
_RESUME_LIST_LIMIT = 5

# Pending resume selections: callback_data -> session_id
_resume_selections: dict[str, str] = {}

# Cached session info for detail view: session_id -> SDKSessionInfo
_resume_session_cache: dict[str, Any] = {}

# Page each session was listed on: session_id -> (ctx_name, page)
_resume_page_cache: dict[str, tuple[str, int]] = {}

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Default context window for all Claude models via the Agent SDK (no 1M beta header).
_DEFAULT_CONTEXT_LIMIT = 200_000

# Status emoji map for MCP server connection status.
_MCP_STATUS_EMOJI: dict[str, str] = {
    "connected": "\U0001f7e2",
    "connecting": "\U0001f7e1",
    "pending": "\U0001f7e1",
    "failed": "\U0001f534",
    "needs-auth": "\U0001f7e0",
    "disabled": "\u26aa",
    "disconnected": "\u26aa",
}
