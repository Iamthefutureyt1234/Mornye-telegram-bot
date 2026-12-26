"""Persian UI: progress bar, status card, friendly reasons, retry, throttle."""

from __future__ import annotations

import pytest

from bot import ui
from bot.cards import CardEditor
from bot.models import JobStatus
from tests.conftest import OWNER, USER2, run_worker_until_done, send_callback, send_message
from tests.fakes import ALBUM_PARTIAL_FAIL_URL, NO_MATCH_URL, TRACK_URL


def test_progress_bar_stages_and_real_percent():
    assert ui.progress_bar("queued") == "▱" * 10
    assert ui.progress_bar("resolving") == "◐" + "▱" * 9
    assert ui.progress_bar("downloading") == "▰◐" + "▱" * 8
    assert ui.progress_bar("uploading") == "▰▰◐" + "▱" * 7
    assert ui.progress_bar("done") == "▰" * 10
    # No percent invented without a total; real percent drives the bar.
    assert "٪" not in ui.card_text("downloading", title="X")
    assert ui.progress_bar("downloading", percent=40) == "▰" * 4 + "▱" * 6
    assert ui.progress_bar("downloading", percent=99) == "▰" * 9 + "▱"


def test_progress_bar_album_real_counts():
    assert ui.progress_bar("downloading", 0, 10) == "▱" * 10
    assert ui.progress_bar("downloading", 5, 10) == "▰" * 5 + "▱" * 5
    assert ui.progress_bar("downloading", 99, 10) == "▰" * 10  # clamped


def test_card_escapes_and_hides_raw_reason():
    text = ui.card_text("failed", title="Test <Track>", category="provider_error")
    assert "Test &lt;Track&gt;" in text
    assert "verification" not in text.lower()
    assert "محدودم کرده" in text


def test_friendly_reason_all_categories():
    for cat in ("unsupported_link", "no_match", "provider_error", "download_error",
                "telegram_delivery_error", "file_too_large", "cancelled",
                "interrupted", "persistence_error", "internal_error", None, "weird"):
        assert ui.friendly_reason(cat)


def test_retry_callback_parsing():
    assert ui.parse_callback_data("retry:abcdef123456").action == "retry_parent"
    assert ui.parse_callback_data("retry:xyz") is None
    assert ui.parse_callback_data("retry:abcdef:extra") is None
    assert ui.parse_callback_data("nav:help").action == "nav"
    assert ui.parse_callback_data("nav:evil") is None
    assert ui.parse_callback_data("refresh:extra") is None


async def test_single_track_card_lifecycle(app):
    await send_message(app, OWNER, TRACK_URL)
    await run_worker_until_done(app)
    assert len(app.delivery.documents) == 1
    edits = [t for _, _, t, _ in app.delivery.edits]
    assert any("تموم شد" in t for t in edits)
    # No separate aggregate message for a single-track success.
    assert not any("تا رسید" in t for t in app.delivery.texts_text)


async def test_failed_job_card_retry_and_one_distinct_summary(app):
    await send_message(app, OWNER, NO_MATCH_URL)
    await run_worker_until_done(app)
    # Retry button on the card itself (an edit), not on a duplicate message.
    card_edits = [(t, m) for _, _, t, m in app.delivery.edits if "نشد بگیرمش" in t]
    assert card_edits
    datas = [
        b.callback_data
        for _, markup in card_edits if markup
        for row in markup.inline_keyboard for b in row
    ]
    assert any(d.startswith("retry:") for d in datas)
    # Exactly one fresh summary, distinct from the card text.
    summaries = [t for t in app.delivery.texts_text if "نشد رسید" in t]
    assert len(summaries) == 1
    assert summaries[0] not in [t for t, _ in card_edits]


async def test_retry_only_failed_items_and_ownership(app):
    await send_message(app, OWNER, ALBUM_PARTIAL_FAIL_URL)
    await run_worker_until_done(app)
    parent = (await app.repo.user_parents(OWNER))[0]
    assert len(app.delivery.documents) == 2
    # Foreign user cannot retry.
    assert await app.service.retry(USER2, parent.id) == "not_found"
    # Owner retry resets only the failed item.
    assert await app.service.retry(OWNER, parent.id) == "retried"
    items = await app.repo.parent_items(parent.id)
    assert [i.status for i in items].count(JobStatus.QUEUED) == 1
    assert [i.status for i in items].count(JobStatus.COMPLETED) == 2
    # Double-tap: second retry is a no-op.
    assert await app.service.retry(OWNER, parent.id) == "not_retryable"


async def test_card_editor_throttles_and_dedupes(app):
    parent = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    now = [1000.0]
    editor = CardEditor(app.repo, app.delivery, clock=lambda: now[0])
    editor.set_phase(parent.id, "resolving")
    await editor.request_render(parent.id)
    await editor.request_render(parent.id)  # inside 5s window -> coalesced
    editor.set_phase(parent.id, "downloading")
    await editor.request_render(parent.id)  # still throttled
    assert len(app.delivery.edits) + len(app.delivery.texts) == 1
    now[0] += 6
    await editor.request_render(parent.id, terminal=True)
    await editor.drain()
