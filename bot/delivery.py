"""Telegram delivery boundary: text messages and audio documents.

The worker talks to this thin interface only, so tests can replace Telegram
with an in-memory fake.  All user/provider-supplied text must already be
HTML-escaped by :mod:`bot.ui` before it reaches here; the HTML-safe
truncation below is only a last-resort guard, never a blind slice.

Delivery errors are classified for the caller:

- ``flood``     - Telegram 429; ``retry_after`` must be honored (callers cap
  each wait at 120s and bound their attempts).  Never a terminal failure.
- ``transient`` - network/server errors; retryable with backoff.
- ``permanent`` - forbidden/bad-request/unauthorized; retrying cannot help.
- ``not_modified`` - edit with identical content; treat as success.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path

from aiogram import Bot
from aiogram.client.session import aiohttp
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import FSInputFile, User

from bot.ui import truncate_html

logger = logging.getLogger(__name__)


class DeliveryError(Exception):
    """Telegram refused or failed the delivery; safe to show the user."""

    def __init__(
        self,
        safe_message: str,
        *,
        detail: str = "",
        retry_after: float | None = None,
        permanent: bool = False,
        not_modified: bool = False,
        kind: str | None = None,
    ) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message
        self.detail = detail or safe_message
        self.retry_after = retry_after
        if kind is None:
            if retry_after is not None:
                kind = "flood"
            elif not_modified:
                kind = "not_modified"
            elif permanent:
                kind = "permanent"
            else:
                # Bare DeliveryError (fakes, local IO): not retryable unless
                # the raiser explicitly classified it transient/flood.
                kind = "permanent"
        self.kind = kind
        self.permanent = permanent or kind == "permanent"
        self.not_modified = not_modified or kind == "not_modified"

    @property
    def retryable(self) -> bool:
        return self.kind in ("flood", "transient")


def classify_telegram_error(exc: Exception, *, context: str = "send") -> DeliveryError:
    """Map an aiogram exception to a classified DeliveryError."""
    if isinstance(exc, TelegramRetryAfter):
        return DeliveryError(
            "flood", detail=str(exc), retry_after=float(exc.retry_after), kind="flood"
        )
    if isinstance(exc, TelegramBadRequest):
        detail = str(exc).lower()
        if "not modified" in detail:
            return DeliveryError("not modified", detail=str(exc), not_modified=True)
        return DeliveryError("permanent", detail=str(exc), permanent=True)
    if isinstance(
        exc,
        (
            TelegramForbiddenError,
            TelegramUnauthorizedError,
            TelegramNotFound,
            TelegramEntityTooLarge,
        ),
    ):
        return DeliveryError("permanent", detail=str(exc), permanent=True)
    if isinstance(exc, (TelegramNetworkError, TelegramServerError)):
        return DeliveryError("transient", detail=str(exc), kind="transient")
    if isinstance(exc, TelegramAPIError):
        # Unknown API error: assume transient (bounded retries upstream)
        # rather than terminally failing a finished download.
        return DeliveryError("transient", detail=str(exc), kind="transient")
    return DeliveryError("permanent", detail=str(exc), permanent=True)


class CountingFSInputFile(FSInputFile):
    """FSInputFile that counts bytes handed to the HTTP layer.

    ``on_progress(sent_bytes, total_bytes)`` fires per chunk; the caller
    turns that into a percent capped at 99 (bytes buffered by aiohttp are
    not yet accepted by Telegram, so 100 would be a lie).
    """

    def __init__(
        self,
        path: str | Path,
        filename: str | None = None,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        super().__init__(path=path, filename=filename)
        self._on_progress = on_progress
        self.sent_bytes = 0
        try:
            self.total_bytes = Path(path).stat().st_size
        except OSError:
            self.total_bytes = 0

    async def read(self, bot: Bot) -> AsyncGenerator[bytes, None]:
        async for chunk in super().read(bot):
            self.sent_bytes += len(chunk)
            if self._on_progress is not None:
                try:
                    self._on_progress(self.sent_bytes, self.total_bytes)
                except Exception:
                    logger.debug("upload progress callback failed", exc_info=True)
            yield chunk


class TelegramDelivery:
    """Real delivery over aiogram; wraps Telegram errors into DeliveryError."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send_text(self, chat_id: int, text: str, reply_markup=None) -> int:
        try:
            msg = await self._bot.send_message(
                chat_id=chat_id,
                text=truncate_html(text, 4096),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
            return msg.message_id
        except TelegramAPIError as exc:
            raise classify_telegram_error(exc, context="send_text") from exc

    async def edit_text(self, chat_id: int, message_id: int, text: str, reply_markup=None) -> None:
        try:
            await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=truncate_html(text, 4096),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except TelegramAPIError as exc:
            raise classify_telegram_error(exc, context="edit_text") from exc

    async def send_document(
        self,
        chat_id: int,
        path: Path,
        filename: str,
        caption: str,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        try:
            msg = await self._bot.send_document(
                chat_id=chat_id,
                document=CountingFSInputFile(path=path, filename=filename, on_progress=on_progress),
                caption=truncate_html(caption, 1024) or None,
                parse_mode=ParseMode.HTML,
            )
            return msg.message_id
        except TelegramAPIError as exc:
            raise classify_telegram_error(exc, context="send_document") from exc
        except OSError as exc:
            raise DeliveryError(
                "The finished file could not be read for upload.",
                detail=str(exc),
                permanent=True,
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
