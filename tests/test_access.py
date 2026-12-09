"""Unauthorized users are rejected before any job, provider call or row."""

from __future__ import annotations

from aiogram.methods import AnswerCallbackQuery

from bot.ui import DENIAL_TEXT
from tests.conftest import (
    OUTSIDER,
    OWNER,
    USER2,
    make_env,
    send_callback,
    send_message,
    sent_texts,
)
from tests.fakes import TRACK_URL


async def test_unauthorized_start_gets_single_denial(app) -> None:
    await send_message(app, OUTSIDER, "/start")
    texts = sent_texts(app)
    assert texts == [DENIAL_TEXT]
    assert DENIAL_TEXT.count("ALLOWED") == 0
    assert "123456" not in DENIAL_TEXT  # never discloses configuration


async def test_unauthorized_link_creates_no_job_and_no_provider_call(app) -> None:
    await send_message(app, OUTSIDER, TRACK_URL)
    assert sent_texts(app) == [DENIAL_TEXT]
    assert app.fake.calls == []
    assert await app.repo.user_parents(OUTSIDER) == []


async def test_unauthorized_callback_is_denied(app) -> None:
    await send_callback(app, OUTSIDER, "pref:quality:HIGH")
    answers = [
        m for m in app.session.requests if isinstance(m, AnswerCallbackQuery)
    ]
    assert answers and answers[0].text == "Access denied."
    assert await app.repo.get_pref(OUTSIDER, "quality") is None


async def test_unauthorized_group_message_stays_silent(app) -> None:
    await send_message(
        app, OUTSIDER, TRACK_URL, chat_id=-100123, chat_type="group"
    )
    assert app.session.requests == []
    assert app.fake.calls == []
    assert await app.repo.user_parents(OUTSIDER) == []


async def test_authorized_users_pass(app) -> None:
    await send_message(app, OWNER, "/start")
    assert any("Mornye private bot" in t for t in sent_texts(app))
    await send_message(app, USER2, "/queue")
    assert len(sent_texts(app)) >= 2


def test_env_shape_is_deterministic(tmp_path) -> None:
    # Sanity check for the shared fixture factory itself.
    from bot.config import load_config

    cfg = load_config(make_env(tmp_path))
    assert cfg.allowed_telegram_user_ids == (OWNER, USER2)
