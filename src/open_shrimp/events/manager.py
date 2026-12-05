"""Start and stop inbound event source adapters with the bot lifecycle."""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

import aiosqlite
from telegram import Bot

from open_shrimp.config import Config, EventSourceConfig
from open_shrimp.events.base import EventSourceAdapter, ReadChannel
from open_shrimp.events.sink import EventSink

if TYPE_CHECKING:
    from telegram.ext import JobQueue

    from open_shrimp.events.schedule import ScheduleRunner

logger = logging.getLogger(__name__)

# The manager currently running with the bot, if any.  Set on start() and
# cleared on stop() so tool handlers (reply_inbound_event) can reach the
# live adapters without threading the manager through the tool wiring.
_active_manager: "EventManager | None" = None


def get_active_manager() -> "EventManager | None":
    return _active_manager


def get_active_adapter(source: str) -> EventSourceAdapter | None:
    """The running adapter for *source* on the active manager, or None."""
    manager = _active_manager
    return manager.get_adapter(source) if manager is not None else None


def get_active_adapter_of_type(source_type: str) -> EventSourceAdapter | None:
    """The running adapter for the single source of *source_type*, or None."""
    manager = _active_manager
    return manager.get_adapter_of_type(source_type) if manager is not None else None


def _build_adapter(
    source: EventSourceConfig, read_channel: ReadChannel | None = None,
) -> EventSourceAdapter:
    if source.type == "telegram":
        from open_shrimp.events.telegram_intake import TelegramIntakeAdapter

        return TelegramIntakeAdapter(source)
    if source.type == "lark":
        from open_shrimp.events.lark import LarkAdapter

        return LarkAdapter(source)
    if source.type == "whatsapp":
        from open_shrimp.events.whatsapp import WhatsAppAdapter

        return WhatsAppAdapter(source, read_channel)
    if source.type == "linkedin":
        from open_shrimp.events.linkedin import LinkedInAdapter

        return LinkedInAdapter(source)
    raise ValueError(f"Unknown event source type: {source.type!r}")


class EventManager:
    """Owns the sink, the configured adapters, and the schedule runner."""

    def __init__(
        self,
        get_config: Callable[[], Config],
        bot: Bot,
        db: aiosqlite.Connection,
        job_queue: "JobQueue | None" = None,
        read_channel: ReadChannel | None = None,
    ) -> None:
        # Sources and the events chat are fixed at startup (adapters are
        # started once), but context lookups go through the getter so the
        # runner and sink see contexts hot-added to the config later.
        config = get_config()
        events = config.events
        assert events is not None, "EventManager requires configured events"
        self._runner: "ScheduleRunner | None" = None
        if job_queue is not None:
            from open_shrimp.events.schedule import ScheduleRunner

            self._runner = ScheduleRunner(get_config, bot, db, job_queue)
        self._sink = EventSink(
            bot,
            db,
            events.chat_id,
            pickup_sources=frozenset(s.name for s in events.sources if s.pickup),
            get_context_names=lambda: frozenset(get_config().contexts),
            trusted_senders={
                s.name: frozenset(s.trusted_senders)
                for s in events.sources
                if s.trusted_senders
            },
        )
        self._sources = events.sources
        self._read_channel = read_channel
        self._adapters: list[EventSourceAdapter] = []

    def get_adapter(self, name: str) -> EventSourceAdapter | None:
        """The running adapter for source *name*, or None."""
        for adapter in self._adapters:
            if adapter.name == name:
                return adapter
        return None

    def get_adapter_of_type(self, source_type: str) -> EventSourceAdapter | None:
        """The running adapter for the single source of *source_type*, or None.

        For sources reached by a push endpoint that carries no source name,
        the type is the only handle the caller has. Config validation caps
        such types at one source each, so the first match is unambiguous.
        """
        for source in self._sources:
            if source.type == source_type:
                return self.get_adapter(source.name)
        return None

    async def start(self) -> None:
        global _active_manager
        _active_manager = self
        if self._runner is not None:
            try:
                await self._runner.start()
            except Exception:
                logger.exception("Failed to start the schedule runner")
        # A source that fails to start must not take down the others.
        for source in self._sources:
            try:
                adapter = _build_adapter(source, self._read_channel)
                await adapter.start(self._sink.emit)
            except Exception:
                logger.exception(
                    "Failed to start event source %r", source.name,
                )
                continue
            self._adapters.append(adapter)
            logger.info(
                "Started event source %r (type %s)", source.name, source.type,
            )

    async def stop(self) -> None:
        global _active_manager
        if _active_manager is self:
            _active_manager = None
        if self._runner is not None:
            try:
                await self._runner.stop()
            except Exception:
                logger.warning("Error stopping the schedule runner", exc_info=True)
        for adapter in reversed(self._adapters):
            try:
                await adapter.stop()
            except Exception:
                logger.warning(
                    "Error stopping event source %r",
                    adapter.name, exc_info=True,
                )
        self._adapters.clear()
