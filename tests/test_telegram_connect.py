"""Telegram connectivity: proxy wiring and the startup retry loop.

``Bad Gateway`` from ``api.telegram.org`` is a fact of life (transient
Telegram-side 502s, and networks that interfere with Telegram traffic), so
the bot must (a) be able to route through an operator-provided proxy and
(b) retry the startup handshake instead of exiting on the first failure.
These tests use a fake Bot-like object and a no-op sleep - no network.
"""

from __future__ import annotations

import pytest
from aiogram.exceptions import TelegramUnauthorizedError

from bot.delivery import authorize_bot, build_bot


class FlakyGetMe:
    """Bot stand-in whose get_me() fails N times before succeeding."""

    def __init__(self, failures: int, exc: Exception | None = None) -> None:
        self.failures = failures
        self.calls = 0
        self.exc = exc or RuntimeError("Telegram server says - Bad Gateway")

    async def get_me(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return "me"


async def nosleep(_: float) -> None:
    return None


async def test_authorize_succeeds_after_transient_failures() -> None:
    bot = FlakyGetMe(failures=2)
    me = await authorize_bot(bot, attempts=5, sleep=nosleep)
    assert me == "me"
    assert bot.calls == 3  # two failures + one success


async def test_authorize_gives_up_after_all_attempts() -> None:
    bot = FlakyGetMe(failures=99)
    with pytest.raises(RuntimeError, match="Bad Gateway"):
        await authorize_bot(bot, attempts=3, sleep=nosleep)
    assert bot.calls == 3  # exactly the configured number of attempts


async def test_authorize_never_retries_a_rejected_token() -> None:
    bot = FlakyGetMe(failures=99, exc=TelegramUnauthorizedError(message="401", method="x"))
    with pytest.raises(TelegramUnauthorizedError):
        await authorize_bot(bot, attempts=5, sleep=nosleep)
    assert bot.calls == 1  # a wrong token cannot be fixed by retrying


async def test_authorize_backoff_is_exponential_and_capped() -> None:
    bot = FlakyGetMe(failures=99)
    delays: list[float] = []

    async def record(delay: float) -> None:
        delays.append(delay)

    with pytest.raises(RuntimeError):
        await authorize_bot(bot, attempts=7, sleep=record)
    assert delays == [2, 4, 8, 16, 30, 30]  # capped at 30s


async def test_build_bot_routes_through_the_proxy() -> None:
    token = "54321:TEST_TOKEN_abcdefghijklmnop"
    proxy = "socks5://127.0.0.1:1080"
    bot = build_bot(token, proxy=proxy)
    try:
        assert bot.session._proxy == proxy  # wired into the aiohttp session
    finally:
        await bot.session.close()


async def test_build_bot_without_proxy_connects_directly() -> None:
    token = "54321:TEST_TOKEN_abcdefghijklmnop"
    bot = build_bot(token)
    try:
        assert bot.session._proxy is None
    finally:
        await bot.session.close()
