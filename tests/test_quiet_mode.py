"""Quiet mode: a ``/quiet`` topic gets only the answer, with a Steps button.

The stream keeps tool rows, Bash cards, narration and reasoning out of the
chat and hands them to ``QuietTranscript``, whose markdown is stored per turn
and opened from the button that rides on the answer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from open_shrimp import acknowledgement
from open_shrimp.acknowledgement import (
    acknowledge,
    clear_acknowledgements,
    is_acknowledged,
)
from open_shrimp.backend.claude_sdk.policy import ClaudeSdkPolicy
from open_shrimp.backend.types import (
    AssistantMessage,
    ResultMessage,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from open_shrimp.db import (
    ChatScope,
    get_turn_steps,
    init_db,
    insert_turn_steps,
    is_quiet,
    set_quiet,
)
from open_shrimp.quiet_transcript import TRANSCRIPT_MAX_CHARS, QuietTranscript
from open_shrimp.stream import _DraftState, finalize_and_reset, stream_response


class _Bot:
    """Records rich sends and drafts; chat actions are accepted and ignored."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._next_id = 100

    async def do_api_request(
        self, endpoint: str, api_kwargs: dict[str, Any], **_: Any,
    ) -> Any:
        recorded = dict(api_kwargs)
        recorded["text"] = api_kwargs.get("rich_message", {}).get("markdown", "")
        kind = {
            "sendRichMessage": "send",
            "sendRichMessageDraft": "draft",
            "editMessageText": "edit",
        }.get(endpoint)
        if kind:
            self.calls.append((kind, recorded))
        if kind == "send":
            self._next_id += 1
            return type("_Msg", (), {"message_id": self._next_id})()
        return None

    async def send_chat_action(self, **_: Any) -> None:
        return None

    @property
    def sends(self) -> list[dict[str, Any]]:
        return [kw for kind, kw in self.calls if kind == "send"]

    @property
    def drafts(self) -> list[dict[str, Any]]:
        return [kw for kind, kw in self.calls if kind == "draft"]


async def _events(*items: Any) -> Any:
    for item in items:
        yield item


def _tool_use(name: str, tool_input: dict[str, Any], tool_id: str) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id=tool_id, name=name, input=tool_input)],
        session_id="sess-1",
    )


def _result(tool_id: str, content: str, *, is_error: bool = False) -> UserMessage:
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=tool_id, content=content, is_error=is_error)],
    )


_BUTTON = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Steps", url="https://x")]])


async def _run_quiet(bot: _Bot, *events: Any) -> tuple[Any, list[str]]:
    published: list[str] = []

    async def publish(steps: str) -> InlineKeyboardMarkup:
        published.append(steps)
        return _BUTTON

    state = _DraftState(chat_id=1, transcript=QuietTranscript())
    result = await stream_response(
        events=_events(*events),
        bot=bot,
        chat_id=1,
        draft_state=state,
        policy=ClaudeSdkPolicy(),
        publish_steps=publish,
    )
    return result, published


@pytest.mark.asyncio
async def test_only_the_answer_reaches_the_chat() -> None:
    bot = _Bot()
    result, published = await _run_quiet(
        bot,
        TextDeltaEvent(session_id="sess-1", text="Checking the schema."),
        _tool_use("Bash", {"command": "sqlite3 db .schema"}, "t1"),
        _result("t1", "CREATE TABLE users"),
        ThinkingDeltaEvent(session_id="sess-1", text="It has a users table."),
        TextDeltaEvent(session_id="sess-1", text="There is one table, users."),
        ResultMessage(session_id="sess-1"),
    )

    assert bot.drafts == []
    assert [send["text"] for send in bot.sends] == ["There is one table, users."]
    assert bot.sends[0]["reply_markup"] is not None
    assert result.final_markup is _BUTTON

    (steps,) = published
    assert "Checking the schema." in steps
    assert "sqlite3 db .schema" in steps
    assert "CREATE TABLE users" in steps
    assert "It has a users table." in steps
    assert "There is one table, users." not in steps


@pytest.mark.asyncio
async def test_a_turn_ending_on_a_tool_call_posts_its_last_text() -> None:
    """ "Done." followed by a topic rename still answers with "Done." """
    bot = _Bot()
    _, published = await _run_quiet(
        bot,
        TextDeltaEvent(session_id="sess-1", text="Done."),
        _tool_use("mcp__openshrimp__edit_topic", {"title": "x"}, "t1"),
        _result("t1", "ok"),
        ResultMessage(session_id="sess-1"),
    )

    assert [send["text"] for send in bot.sends] == ["Done."]
    assert published and "edit_topic" in published[0]


@pytest.mark.asyncio
async def test_an_answer_with_no_steps_stores_nothing() -> None:
    bot = _Bot()
    _, published = await _run_quiet(
        bot,
        TextDeltaEvent(session_id="sess-1", text="Hello."),
        ResultMessage(session_id="sess-1"),
    )

    assert [send["text"] for send in bot.sends] == ["Hello."]
    assert bot.sends[0].get("reply_markup") is None
    assert published == []


@pytest.mark.asyncio
async def test_finalize_before_an_approval_sends_nothing() -> None:
    """An approval card stands alone; the narration above it is a step."""
    bot = _Bot()
    state = _DraftState(chat_id=1, transcript=QuietTranscript())
    state.append_gfm("I'll delete the build directory.")

    await finalize_and_reset(bot, state)

    assert bot.calls == []
    assert not state.has_content
    assert "delete the build directory" in state.transcript.take()


def test_a_failed_bash_call_is_marked() -> None:
    transcript = QuietTranscript()
    transcript.tool_call("t1", "Bash", {"command": "make"}, ClaudeSdkPolicy(), None)
    transcript.tool_result("t1", "error: no rule", is_error=True, suppress_body=False)

    steps = transcript.take()
    assert steps.startswith("**⚠️ Bash**")
    assert "error: no rule" in steps


def test_a_read_keeps_no_body_unless_it_fails() -> None:
    policy = ClaudeSdkPolicy()
    transcript = QuietTranscript()
    transcript.tool_call("t1", "Read", {"file_path": "/a"}, policy, None)
    transcript.tool_result("t1", "secret file body", is_error=False, suppress_body=True)
    transcript.tool_call("t2", "Read", {"file_path": "/b"}, policy, None)
    transcript.tool_result("t2", "ENOENT", is_error=True, suppress_body=True)

    steps = transcript.take()
    assert "secret file body" not in steps
    assert "ENOENT" in steps


def test_an_oversized_transcript_keeps_only_headers() -> None:
    policy = ClaudeSdkPolicy()
    transcript = QuietTranscript()
    big = "x" * 7000
    for i in range(TRANSCRIPT_MAX_CHARS // 7000 + 5):
        transcript.tool_call(f"t{i}", "Bash", {"command": f"cat {i}"}, policy, None)
        transcript.tool_result(f"t{i}", big, is_error=False, suppress_body=False)
    transcript.tool_call("last", "Bash", {"command": "cat last"}, policy, None)
    transcript.tool_result("last", "tail output", is_error=False, suppress_body=False)

    steps = transcript.take()
    assert steps.endswith("**💻 Bash**")
    assert len(steps) < TRANSCRIPT_MAX_CHARS + 20_000


def test_take_resets_for_the_next_turn() -> None:
    transcript = QuietTranscript()
    transcript.task_started("index the repo")
    assert "index the repo" in transcript.take()
    assert transcript.take() == ""
    assert transcript.settle([], had_error=False) == ""


@pytest.mark.asyncio
async def test_quiet_setting_and_steps_round_trip(tmp_path: Path) -> None:
    db = await init_db(tmp_path / "shrimp.db")
    try:
        scope = ChatScope(chat_id=5, thread_id=42)
        assert not await is_quiet(db, scope)
        await set_quiet(db, scope, True)
        assert await is_quiet(db, scope)
        assert not await is_quiet(db, ChatScope(chat_id=5, thread_id=None))
        await set_quiet(db, scope, False)
        assert not await is_quiet(db, scope)

        steps_id = await insert_turn_steps(db, scope, "**🔧 Read**")
        assert await get_turn_steps(db, steps_id) == "**🔧 Read**"
        assert await get_turn_steps(db, "missing") is None
    finally:
        await db.close()


class _ReactionBot:
    """Records ``set_message_reaction`` calls; refuses when told to."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.reactions: list[tuple[int, Any]] = []
        self.refuse = refuse

    async def set_message_reaction(
        self, *, chat_id: int, message_id: int, reaction: Any,
    ) -> None:
        if self.refuse:
            raise RuntimeError("REACTION_INVALID")
        self.reactions.append((message_id, reaction))


@pytest.fixture(autouse=False)
def clean_acknowledgements() -> Any:
    acknowledgement._acknowledged.clear()
    yield
    acknowledgement._acknowledged.clear()


@pytest.mark.asyncio
async def test_acknowledged_messages_are_cleared_together(
    clean_acknowledgements: Any,
) -> None:
    bot = _ReactionBot()
    scope = ChatScope(chat_id=1, thread_id=7)
    await acknowledge(bot, scope, 10)
    await acknowledge(bot, scope, 11)
    assert is_acknowledged(scope)

    await clear_acknowledgements(bot, scope)

    assert bot.reactions == [(10, "👀"), (11, "👀"), (10, None), (11, None)]
    assert not is_acknowledged(scope)


@pytest.mark.asyncio
async def test_a_refused_reaction_leaves_the_turn_to_typing(
    clean_acknowledgements: Any,
) -> None:
    """A group that disallows 👀 records nothing, so "typing…" stays on."""
    scope = ChatScope(chat_id=1, thread_id=7)
    await acknowledge(_ReactionBot(refuse=True), scope, 10)
    assert not is_acknowledged(scope)
