"""Forum-topic icons that show which topics are working, waiting or idle.

Telegram's topic list shows an icon per topic, so the icon carries the
scope's status:

- ❗ ``waiting``: the turn is parked on the user (approval, question, secret)
- ⚡ ``running``: a turn is in flight, or a background task is still going
- ✅ ``idle``:    nothing is running and nothing is pending

One loop derives the status from the state the handlers already keep, rather
than each handler reporting its transitions: a teardown path that forgets to
report would strand a topic on the wrong icon.  A status has to hold for
``_SETTLE_SECONDS`` before it is shown, so an approval answered straight away
costs no edits.

The icon outlives the process, so each status is stored before the edit that
shows it.  A scope left on ⚡ or ❗ by the last process is then corrected by
the first passes of the next one.
"""

from __future__ import annotations

import asyncio
import datetime as dtm
import logging
import time
from typing import Literal, cast

import aiosqlite
from telegram import Bot
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from open_shrimp.client_manager import get_session
from open_shrimp.db import (
    ChatScope,
    delete_topic_status,
    get_topic_statuses,
    is_delivery_topic,
    set_topic_status,
)
from open_shrimp.handlers import state
from open_shrimp.telegram_topics import is_topic_gone

logger = logging.getLogger(__name__)

TopicStatus = Literal["waiting", "running", "idle"]

STATUS_ICONS: dict[TopicStatus, str] = {
    "waiting": "❗",
    "running": "⚡",
    "idle": "✅",
}

_POLL_SECONDS = 1.0
_SETTLE_SECONDS = 3.0
_RETRY_SECONDS = 30.0


def scope_status(scope: ChatScope) -> TopicStatus:
    """What *scope* is doing right now."""
    if state.is_waiting_on_user(scope):
        return "waiting"
    if state.get_running_turn(scope) is not None:
        # The task outlives its turns, so its existence alone says nothing.
        # Before the session takes messages the task is still setting up.
        if not state.is_injectable(scope):
            return "running"
        session = get_session(scope)
        if session is not None and session.in_turn:
            return "running"
    # Tasks die with their session, but their tracking entries can outlive it.
    if state.active_tasks(scope) and get_session(scope) is not None:
        return "running"
    return "idle"


def _bare(emoji: str) -> str:
    """*emoji* without the variation selector Telegram adds to some icons."""
    return emoji.replace("\ufe0f", "")


class TopicStatusIcons:
    """Keeps each topic's icon in step with its scope's status."""

    def __init__(self, bot: Bot, db: aiosqlite.Connection) -> None:
        self._bot = bot
        self._db = db
        self._icon_ids: dict[str, str] = {}
        self._shown: dict[ChatScope, TopicStatus] = {}
        #: A status not shown yet, and when it was first seen.
        self._settling: dict[ChatScope, tuple[TopicStatus, float]] = {}
        self._paused_until = 0.0

    async def run(self) -> None:
        """Update icons until cancelled."""
        await self.load()
        while True:
            try:
                await self.tick(time.monotonic())
            except Exception:
                logger.exception("Topic status pass failed")
                self._paused_until = time.monotonic() + _RETRY_SECONDS
            await asyncio.sleep(_POLL_SECONDS)

    async def load(self) -> None:
        """Recall the icons the previous process left on screen."""
        self._shown = cast(
            "dict[ChatScope, TopicStatus]", await get_topic_statuses(self._db),
        )

    async def tick(self, now: float) -> None:
        """Compare every known topic with its icon and edit those that differ."""
        if now < self._paused_until:
            return
        scopes = state.busy_scopes() | {
            scope for scope, shown in self._shown.items() if shown != "idle"
        }
        for scope in scopes:
            if scope.thread_id is None:
                continue
            status = scope_status(scope)
            if self._shown.get(scope) == status:
                self._settling.pop(scope, None)
                continue
            seen = self._settling.get(scope)
            if seen is None or seen[0] != status:
                self._settling[scope] = (status, now)
                continue
            if now - seen[1] < _SETTLE_SECONDS:
                continue
            if not await self._show(scope, status, now):
                return
            self._settling.pop(scope, None)

    async def _show(
        self, scope: ChatScope, status: TopicStatus, now: float,
    ) -> bool:
        """Put *status* on the topic; False when Telegram needs a pause."""
        assert scope.thread_id is not None
        if await is_delivery_topic(self._db, scope):
            self._shown[scope] = status
            return True
        try:
            icon_id = await self._icon_id(STATUS_ICONS[status])
            await set_topic_status(self._db, scope, status)
            await self._bot.edit_forum_topic(
                chat_id=scope.chat_id,
                message_thread_id=scope.thread_id,
                icon_custom_emoji_id=icon_id,
            )
        except RetryAfter as exc:
            after = exc.retry_after
            seconds = (
                after.total_seconds() if isinstance(after, dtm.timedelta)
                else after
            )
            self._paused_until = now + seconds
            logger.info("Topic icon flood wait of %.0fs", seconds)
            return False
        except (BadRequest, Forbidden) as exc:
            # Repeating a refused edit gets the same refusal, so the status
            # counts as shown and the next change is the next attempt.
            if isinstance(exc, BadRequest) and is_topic_gone(exc):
                await delete_topic_status(self._db, scope)
            elif "not_modified" not in str(exc).lower().replace(" ", "_"):
                logger.warning("Could not set topic icon for %s: %s", scope, exc)
        except TelegramError as exc:
            self._paused_until = now + _RETRY_SECONDS
            logger.info("Topic icon edit failed, will retry: %s", exc)
            return False
        self._shown[scope] = status
        return True

    async def _icon_id(self, emoji: str) -> str:
        """The custom emoji id Telegram wants for *emoji*."""
        if not self._icon_ids:
            stickers = await self._bot.get_forum_topic_icon_stickers()
            self._icon_ids = {
                _bare(s.emoji): s.custom_emoji_id
                for s in stickers
                if s.emoji and s.custom_emoji_id
            }
        return self._icon_ids[_bare(emoji)]
