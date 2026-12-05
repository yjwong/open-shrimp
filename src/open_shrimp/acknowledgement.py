"""The 👀 a quiet topic puts on each message it has taken in.

A quiet turn shows no draft, so the reaction is the only sign the bot has a
message.  It stays on the message for as long as the agent works, waits on an
approval included, and comes off once the turn has posted its answer.

The reaction is recorded only once Telegram has accepted it: a group can
restrict which reactions are allowed, and a turn whose messages carry none
falls back to the "typing…" indicator (``stream.py``).  Turns with no user
message behind them (scheduled tasks, event pick-up) take that fallback too.
"""

from __future__ import annotations

import logging

from telegram import Bot

from open_shrimp.db import ChatScope

logger = logging.getLogger(__name__)

ACKNOWLEDGEMENT_EMOJI = "👀"

# scope -> ids of messages carrying the reaction, awaiting the turn's answer.
_acknowledged: dict[ChatScope, list[int]] = {}


async def acknowledge(bot: Bot, scope: ChatScope, message_id: int) -> None:
    """React 👀 to *message_id*; on refusal, leave it to "typing…"."""
    try:
        await bot.set_message_reaction(
            chat_id=scope.chat_id,
            message_id=message_id,
            reaction=ACKNOWLEDGEMENT_EMOJI,
        )
    except Exception as e:
        logger.info(
            "Could not react to message %d in scope %s: %s",
            message_id, scope, e,
        )
        return
    _acknowledged.setdefault(scope, []).append(message_id)


def is_acknowledged(scope: ChatScope) -> bool:
    """Whether a message in *scope* is carrying the reaction."""
    return bool(_acknowledged.get(scope))


async def clear_acknowledgements(bot: Bot, scope: ChatScope) -> None:
    """Take the reaction off every message in *scope* that carries one."""
    for message_id in _acknowledged.pop(scope, []):
        try:
            await bot.set_message_reaction(
                chat_id=scope.chat_id, message_id=message_id, reaction=None,
            )
        except Exception as e:
            logger.debug(
                "Could not clear the reaction on message %d in scope %s: %s",
                message_id, scope, e,
            )
