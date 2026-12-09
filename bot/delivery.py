"""Telegram delivery boundary: text messages and audio documents.

The worker talks to this thin interface only, so tests can replace Telegram
with an in-memory fake.  All user/provider-supplied text must already be
HTML-escaped by :mod:`bot.ui` before it reaches here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from aiogram import Bot
from aiogram.client.session import aiohttp
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.types import FSInputFile, User

logger = logging.getLogger(__name__)


class DeliveryError(Exception):
    """Telegram refused or failed the delivery; safe to show the user."""

    def __init__(self, safe_message: str, *, detail: str = "") -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message
        self.detail = detail or safe_message


class TelegramDelivery:
    """Real delivery over aiogram; wraps Telegram errors into DeliveryError."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send_text(self, chat_id: int, text: str) -> None:
        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=text[:4096],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramAPIError as exc:
            raise DeliveryError(
                "Telegram refused a status message for this chat.",
                detail=str(exc),
            ) from exc

    async def send_document(
        self, chat_id: int, path: Path, filename: str, caption: str
    ) -> None:
        try:
            await self._bot.send_document(
                chat_id=chat_id,
                document=FSInputFile(path=path, filename=filename),
                caption=caption[:1024] or None,
                parse_mode=ParseMode.HTML,
            )
        except TelegramAPIError as exc:
            raise DeliveryError(
                "Telegram rejected the upload of the finished file "
                "(for example: file too large or not permitted).",
                detail=str(exc),
            ) from exc
        except OSError as exc:
            raise DeliveryError(
                "The finished file could not be read for upload.",
                detail=str(exc),
            ) from exc


def build_bot(token: str, proxy: str | None = None) -> Bot:
    """Create the aiogram Bot, optionally routed through a proxy.

    ``proxy`` accepts http(s):// and socks4/5(h):// URLs; aiogram's
    ``AiohttpSession`` builds a socks-capable connector from the pinned
    ``aiohttp-socks`` package.  ``None`` (the default) connects directly.
    The URL may contain credentials - it must never be logged.
    """
    session = aiohttp.AiohttpSession(proxy=proxy) if proxy else aiohttp.AiohttpSession()
    return Bot(token=token, session=session)


async def authorize_bot(
    bot_instance: Bot,
    *,
    attempts: int = 5,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> User:
    """Call ``get_me`` with retries; return the bot's User on success.

    ``api.telegram.org`` answers with transient ``502 Bad Gateway`` /
    timeouts both during real outages and on networks that interfere with
    Telegram traffic, so a single failed probe is not a reason to exit.
    The bot retries ``attempts`` times with exponential backoff (2, 4, 8,
    16, ... seconds, capped at 30).  A rejected *token*
    (:class:`TelegramUnauthorizedError`) is never retried - retrying cannot
    fix a wrong token.

    Raises the last network-ish exception after the final attempt.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await bot_instance.get_me()
        except TelegramUnauthorizedError:
            raise
        except Exception as exc:  # network / server side: retry
            last_exc = exc
            if attempt >= attempts:
                break
            delay = min(2**attempt, 30)
            logger.warning(
                "could not reach Telegram (attempt %d/%d): %s - retrying in %ds",
                attempt,
                attempts,
                exc,
                delay,
            )
            await sleep(delay)
    assert last_exc is not None  # only reachable when an attempt raised
    raise last_exc
