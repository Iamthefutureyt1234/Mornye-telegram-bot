"""Update-level access control.

Every update passes through this outer middleware *before* any handler or
filter runs.  Users not on the allowlist are rejected before a link is
parsed, before Mornye is called and before any database row is created.

Unauthorized users in private chats get exactly one brief denial message
that discloses nothing about the configuration; in groups the bot stays
silent to avoid unsolicited responses.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Chat, Message, Update

from bot.config import AppConfig
from bot.ui import DENIAL_TEXT

logger = logging.getLogger(__name__)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        self._cfg = cfg

    async def __call__(
        self,
        handler: Callable[[Update, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        user = _user_of(event)
        if user is None or not self._cfg.is_allowed(user.id):
            await self._deny_silently(event, user)
            return None  # stop processing before any handler sees the update

        data["user_id"] = user.id
        data["is_owner"] = self._cfg.is_owner(user.id)
        return await handler(event, data)

    async def _deny_silently(self, event: Update, user) -> None:
        """One brief denial in private chats; nothing in groups; always logged."""
        message: Message | None = event.message or event.edited_message
        callback: CallbackQuery | None = event.callback_query
        if message is None and callback is not None and callback.message is not None:
            message = callback.message

        chat: Chat | None = message.chat if message is not None else None
        try:
            if callback is not None:
                # A toast is visible only to the tapper: safe in groups too.
                await callback.answer(DENIAL_TEXT, show_alert=False)
            elif chat is not None and chat.type == "private" and message is not None:
                await message.answer(DENIAL_TEXT)
        except Exception:
            logger.debug("could not deliver denial message", exc_info=True)
        logger.info(
            "update rejected: unauthorized user %s",
            getattr(user, "id", "<no user>"),
        )


def _user_of(event: Update):
    """The user behind an update, whichever shape it came in."""
    if event.message is not None:
        return event.message.from_user
    if event.edited_message is not None:
        return event.edited_message.from_user
    if event.callback_query is not None:
        return event.callback_query.from_user
    return None
