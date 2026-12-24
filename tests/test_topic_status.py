"""Tests for the topic icons that show working, waiting and idle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, RetryAfter

from open_shrimp import client_manager
from open_shrimp.backend.types import (
    AssistantMessage,
    ResultMessage,
    TextDeltaEvent,
)
from open_shrimp.client_manager import AgentSession, receive_events
from open_shrimp.db import (
    ChatScope,
    get_topic_statuses,
    init_db,
    set_event_topic,
    set_topic_status,
)
from open_shrimp.handlers import approval, state
from open_shrimp.topic_status import TopicStatusIcons, scope_status

SCOPE = ChatScope(chat_id=5, thread_id=9)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "_running_tasks", "_injectable_sessions", "_active_bg_tasks",
        "_pending_approvals", "_question_states", "_user_waits",
    ):
        monkeypatch.setattr(state, name, {})
    monkeypatch.setattr(client_manager, "_active_sessions", {})


def _bot() -> AsyncMock:
    bot = AsyncMock()
    # Telegram's own set carries the variation selector on some of these.
    bot.get_forum_topic_icon_stickers.return_value = [
        SimpleNamespace(emoji="❗\ufe0f", custom_emoji_id="waiting"),
        SimpleNamespace(emoji="⚡\ufe0f", custom_emoji_id="running"),
        SimpleNamespace(emoji="✅", custom_emoji_id="idle"),
    ]
    return bot


def _icons(bot: AsyncMock) -> list[str]:
    return [
        c.kwargs["icon_custom_emoji_id"]
        for c in bot.edit_forum_topic.await_args_list
    ]


def _live(scope: ChatScope = SCOPE, *, in_turn: bool) -> AgentSession:
    session = AgentSession(client=AsyncMock(), in_turn=in_turn)
    client_manager._active_sessions[scope] = session
    state._injectable_sessions[scope] = session
    state._running_tasks[scope] = SimpleNamespace(done=lambda: False)
    return session


async def test_status_follows_turn_not_task_liveness() -> None:
    assert scope_status(SCOPE) == "idle"
    session = _live(in_turn=True)
    assert scope_status(SCOPE) == "running"
    session.in_turn = False
    assert scope_status(SCOPE) == "idle"


async def test_session_setup_counts_as_running() -> None:
    state._running_tasks[SCOPE] = SimpleNamespace(done=lambda: False)
    assert scope_status(SCOPE) == "running"


async def test_background_task_counts_only_while_its_session_lives() -> None:
    _live(in_turn=False)
    state.register_transient_task(
        SCOPE, "t", description="build", task_type="local_bash",
    )
    assert scope_status(SCOPE) == "running"
    client_manager._active_sessions.clear()
    assert scope_status(SCOPE) == "idle"


async def test_waiting_wins_over_running() -> None:
    _live(in_turn=True)
    future = asyncio.get_running_loop().create_future()
    state.register_pending_approval(SCOPE, 5, 1, future)
    assert scope_status(SCOPE) == "waiting"
    future.set_result(True)
    assert scope_status(SCOPE) == "running"

    question = asyncio.get_running_loop().create_future()
    state._question_states["q"] = state._QuestionState(
        question_id="q", scope=SCOPE, options=[], multi_select=False,
        future=question,
    )
    assert scope_status(SCOPE) == "waiting"
    question.cancel()
    assert scope_status(SCOPE) == "running"


async def test_host_bash_approval_counts_as_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        approval, "send_rich",
        AsyncMock(return_value=SimpleNamespace(message_id=3)),
    )
    monkeypatch.setattr(approval, "edit_rich", AsyncMock())
    monkeypatch.setattr(approval, "log_sudo", AsyncMock())
    task = asyncio.create_task(approval._send_host_bash_approval(
        AsyncMock(), 5, "ctx", {"command": "ls"}, "tu", thread_id=9,
    ))
    for _ in range(5):
        await asyncio.sleep(0)
    assert scope_status(SCOPE) == "waiting"
    state._approval_futures["hb_approve:tu"].set_result(True)
    assert await task == "approved"
    assert not state.is_waiting_on_user(SCOPE)


async def test_self_started_turn_marks_the_session_busy() -> None:
    async def responses():
        yield AssistantMessage(content=[], parent_tool_use_id="sub")
        yield TextDeltaEvent(text="The build finished")
        yield ResultMessage(session_id="s")

    session = AgentSession(client=SimpleNamespace(receive_response=responses))
    seen = [session.in_turn async for _ in receive_events(session)]
    assert seen == [False, True, False]


async def test_icon_changes_only_after_status_settles(tmp_path) -> None:
    db = await init_db(tmp_path / "db")
    try:
        bot = _bot()
        icons = TopicStatusIcons(bot, db)
        session = _live(in_turn=True)
        await icons.tick(0)
        await icons.tick(2)
        assert _icons(bot) == []
        await icons.tick(3)
        assert _icons(bot) == ["running"]

        # An approval answered within the window never reaches the icon.
        with state.waiting_on_user(SCOPE):
            await icons.tick(4)
        await icons.tick(8)
        assert _icons(bot) == ["running"]

        session.in_turn = False
        await icons.tick(9)
        await icons.tick(12)
        await icons.tick(20)
        assert _icons(bot) == ["running", "idle"]
        assert await get_topic_statuses(db) == {SCOPE: "idle"}
    finally:
        await db.close()


async def test_restart_corrects_a_stale_icon(tmp_path) -> None:
    db = await init_db(tmp_path / "db")
    try:
        await set_topic_status(db, SCOPE, "running")
        bot = _bot()
        icons = TopicStatusIcons(bot, db)
        await icons.load()
        await icons.tick(0)
        await icons.tick(3)
        assert _icons(bot) == ["idle"]
    finally:
        await db.close()


async def test_inbox_topics_keep_their_icon_but_schedules_do_not(
    tmp_path,
) -> None:
    db = await init_db(tmp_path / "db")
    try:
        await set_event_topic(db, "lark", 5, 9)
        await set_event_topic(db, "schedule:1", 5, 10)
        _live(in_turn=True)
        _live(ChatScope(5, 10), in_turn=True)
        _live(ChatScope(5, None), in_turn=True)
        bot = _bot()
        icons = TopicStatusIcons(bot, db)
        await icons.tick(0)
        await icons.tick(3)
        threads = [
            c.kwargs["message_thread_id"]
            for c in bot.edit_forum_topic.await_args_list
        ]
        assert threads == [10]
    finally:
        await db.close()


async def test_flood_wait_is_honoured_then_retried(tmp_path) -> None:
    db = await init_db(tmp_path / "db")
    try:
        _live(in_turn=True)
        bot = _bot()
        bot.edit_forum_topic.side_effect = [RetryAfter(20), True]
        icons = TopicStatusIcons(bot, db)
        await icons.tick(0)
        await icons.tick(3)
        await icons.tick(22)
        assert bot.edit_forum_topic.await_count == 1
        await icons.tick(23)
        assert bot.edit_forum_topic.await_count == 2
    finally:
        await db.close()


async def test_refused_edit_is_not_repeated(tmp_path) -> None:
    db = await init_db(tmp_path / "db")
    try:
        _live(in_turn=True)
        bot = _bot()
        bot.edit_forum_topic.side_effect = BadRequest("not enough rights")
        icons = TopicStatusIcons(bot, db)
        for now in (0, 3, 6, 9):
            await icons.tick(now)
        assert bot.edit_forum_topic.await_count == 1

        # A deleted topic is forgotten, so a restart does not edit it either.
        bot.edit_forum_topic.side_effect = BadRequest("message thread not found")
        client_manager._active_sessions[SCOPE].in_turn = False
        await icons.tick(10)
        await icons.tick(13)
        assert await get_topic_statuses(db) == {}
    finally:
        await db.close()
