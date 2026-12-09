"""Command behavior: /start /help /settings /queue /history /cancel."""

from __future__ import annotations

from aiogram.methods import EditMessageText, SendMessage

from bot.models import JobStatus
from tests.conftest import (
    OWNER,
    USER2,
    run_worker_until_done,
    send_callback,
    send_message,
    sent_texts,
)
from tests.fakes import TRACK_URL


async def test_start_text_covers_usage_privacy_and_disclaimer(app) -> None:
    await send_message(app, OWNER, "/start")
    text = sent_texts(app)[-1]
    assert "Mornye private bot" in text
    assert "allowlisted" in text
    assert "not affiliated" in text
    assert "operator" in text


async def test_help_lists_commands_and_link_rules(app) -> None:
    await send_message(app, OWNER, "/help")
    text = sent_texts(app)[-1]
    for command in ("/settings", "/queue", "/history", "/cancel", "/start"):
        assert command in text
    assert "one" in text  # one link per message
    assert "Spotify" in text  # from adapter link labels
    assert "not affiliated" in text


async def test_settings_shows_supported_quality_buttons(app) -> None:
    await send_message(app, OWNER, "/settings")
    method = [m for m in app.session.requests if isinstance(m, SendMessage)][-1]
    assert "quality" in (method.text or "").lower()
    buttons = [
        button
        for row in (method.reply_markup.inline_keyboard if method.reply_markup else [])
        for button in row
    ]
    qualities = {b.callback_data for b in buttons}
    assert "pref:quality:HIGH" in qualities
    assert "pref:quality:LOSSLESS" in qualities
    assert len(qualities) == 6  # only verified Mornye tiers are offered


async def test_quality_callback_persists_preference(app) -> None:
    await send_callback(app, OWNER, "pref:quality:HIGH")
    assert await app.repo.get_pref(OWNER, "quality") == "HIGH"
    edits = [m for m in app.session.requests if isinstance(m, EditMessageText)]
    assert edits and "HIGH" in (edits[-1].text or "")


async def test_unverified_quality_value_is_rejected(app) -> None:
    await send_callback(app, OWNER, "pref:quality:MP3_999")
    assert await app.repo.get_pref(OWNER, "quality") is None


async def test_malformed_callback_payload_is_answered_safely(app) -> None:
    await send_callback(app, OWNER, "totally bogus :: payload!")
    assert await app.repo.get_pref(OWNER, "quality") is None
    assert not [m for m in app.session.requests if isinstance(m, EditMessageText)]


async def test_queue_empty_then_shows_job_with_cancel_button(app) -> None:
    await send_message(app, OWNER, "/queue")
    assert "empty" in sent_texts(app)[-1]

    await send_message(app, OWNER, TRACK_URL)
    await app.worker.run_once()  # expansion only

    await send_message(app, OWNER, "/queue")
    method = [m for m in app.session.requests if isinstance(m, SendMessage)][-1]
    parents = await app.repo.user_parents(OWNER, statuses=("queued", "running"))
    assert parents and parents[0].id in (method.text or "")
    buttons = [
        b
        for row in (method.reply_markup.inline_keyboard if method.reply_markup else [])
        for b in row
    ]
    assert any(b.callback_data == f"cancelp:{parents[0].id}" for b in buttons)


async def test_history_shows_completed_job(app) -> None:
    await send_message(app, OWNER, TRACK_URL)
    await run_worker_until_done(app)
    await send_message(app, OWNER, "/history")
    text = sent_texts(app)[-1]
    assert "completed" in text
    assert "1 done" in text


async def test_cancel_without_argument_shows_usage(app) -> None:
    await send_message(app, OWNER, "/cancel")
    assert "Usage" in sent_texts(app)[-1]


async def test_cancel_unknown_id_is_not_found(app) -> None:
    await send_message(app, OWNER, "/cancel deadbeef0000")
    assert "not found" in sent_texts(app)[-1].lower()


async def test_user2_cannot_see_or_cancel_owner_jobs(app) -> None:
    await send_message(app, OWNER, TRACK_URL)
    parents = await app.repo.user_parents(OWNER)
    job_id = parents[0].id

    # USER2 does not own the job: nothing is disclosed.
    await send_message(app, USER2, f"/cancel {job_id}")
    assert "not found" in sent_texts(app)[-1].lower()

    rows = await app.service.queue_rows(USER2)
    assert rows == []

    history = await app.service.history_rows(USER2)
    assert history == []


async def test_owner_can_cancel_other_users_jobs(app) -> None:
    await send_message(app, USER2, TRACK_URL)
    parents = await app.repo.user_parents(USER2)
    await send_message(app, OWNER, f"/cancel {parents[0].id}")
    refreshed = await app.repo.get_parent(parents[0].id)
    assert refreshed is not None
    assert refreshed.status in (JobStatus.CANCELLED,)
