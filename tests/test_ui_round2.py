"""Round-2 UI critic spec: blockers B1-B8, real percent, golden surfaces."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage

from bot import ui
from bot.cards import PRIORITY_PERCENT, CardEditor
from bot.config import MAX_TRACKS_PER_PARENT
from bot.delivery import CountingFSInputFile, DeliveryError, classify_telegram_error
from bot.main import COMMAND_DESCRIPTIONS
from bot.models import (
    DownloadOutcome,
    ItemCounts,
    ItemJob,
    JobStatus,
    ParentJob,
    QueueRow,
    TransferProgress,
)
from bot.notify import TerminalNotifier, startup_terminal_fixup
from tests.conftest import (
    OWNER,
    USER2,
    edited_texts,
    make_non_text_update,
    run_worker_until_done,
    send_callback,
    send_message,
    sent_texts,
)
from tests.fakes import (
    ALBUM_PARTIAL_FAIL_URL,
    ALBUM_URL,
    BIG_ALBUM_URL,
    NO_MATCH_URL,
    TRACK_URL,
    UNKNOWN_URL,
)

GROUP = -100123
OTHER_GROUP = -200456


def _parent(**kw) -> ParentJob:
    base = dict(
        id="abcdef123456", user_id=OWNER, chat_id=OWNER, url=TRACK_URL,
        request_type="album", title="آلبوم نمونه", status=JobStatus.RUNNING,
        cancel_requested=False, created_at=time.time(), updated_at=time.time(),
    )
    base.update(kw)
    return ParentJob(**base)


def _counts(total=12, queued=8, running=1, completed=3, failed=0, cancelled=0, interrupted=0):
    return ItemCounts(total, queued, running, completed, failed, cancelled, interrupted)


def _item(title="آهنگ نمونه", performer="خواننده", duration=185.0, index=1) -> ItemJob:
    return ItemJob(
        id="item00000001", parent_id="abcdef123456", item_index=index,
        remote_ref=TRACK_URL, title=title, performer=performer,
        duration_s=duration, status=JobStatus.COMPLETED, cancel_requested=False,
        error_category=None, error_message=None, output_filename=None,
        output_size=None, output_format=None, created_at=0.0, updated_at=0.0,
    )


def _answers(app) -> list[str]:
    return [
        m.text or ""
        for m in app.session.requests
        if isinstance(m, AnswerCallbackQuery)
    ]


def _buttons(markup):
    return [b for row in (markup.inline_keyboard if markup else []) for b in row]


# ---------------------------------------------------------------------------
# golden snapshots + no-English allowlist + keyboard matrix
# ---------------------------------------------------------------------------


def test_golden_surfaces_exact():
    assert ui.DENIAL_TEXT == "🔒 این ربات خصوصیه."
    assert "ربانه" not in ui.START_TEXT and "مدیر ربات" in ui.START_TEXT
    assert ui.START_TEXT.startswith("🎧 <b>سلام! لینک آهنگ رو بفرست")
    assert ui.card_text(
        "downloading", title="آهنگ نمونه", performer="خواننده",
        percent=40, progress_mb=12.0, total_mb=30.0, speed_mbps=2.5, eta_s=7,
    ) == (
        "<b>📥 دارم دانلودش می‌کنم…</b>\n"
        "آهنگ نمونه — خواننده\n"
        "٪۴۰ · ۱۲٫۰ مگ از ۳۰٫۰ مگ · ۲٫۵ مگ بر ثانیه · حدود ۷ ثانیه مونده\n"
        "<code>‎▰▰▰▰▱▱▱▱▱▱</code>"
    )
    assert ui.card_text(
        "downloading", title="آلبوم نمونه", kind="album", finished=3, total=12,
        current_title="ترک چهارم", percent=40, progress_mb=12.0, total_mb=30.0,
    ) == (
        "<b>📥 دارم آلبوم رو می‌گیرم…</b>\n"
        "آلبوم نمونه\n"
        "۳ از ۱۲ ترک تموم شده · ٪۲۵\n"
        "الان: ترک چهارم · ٪۴۰\n"
        "۱۲٫۰ مگ از ۳۰٫۰ مگ\n"
        "<code>‎▰▰▰▰▱▱▱▱▱▱</code>"
    )
    assert ui.counts_line(_counts(total=5, queued=2, running=0, completed=2, failed=1)) == (
        "۲ تا رسیده، ۱ تا نشد، ۲ تا مونده"
    )
    row = QueueRow(parent=_parent(status=JobStatus.FAILED), counts=_counts(
        total=3, queued=0, running=0, completed=2, failed=1))
    assert ui.aggregate_done_text(row, ["ترک خراب"]) == (
        "⚠️ <b>«آلبوم نمونه» تموم شد</b>\n۲ تا رسیده، ۱ تا نشد\nنشد: ترک خراب"
    )
    assert ui.terminal_summary_text(row) == (
        "⚠️ آلبوم «آلبوم نمونه» تموم شد: ۲ تا رسیده، ۱ تا نشد. جزئیات روی کارت بالاست."
    )
    assert ui.upload_caption(
        _item(), "LOSSLESS",
        DownloadOutcome(ok=True, file_size=24 * 1024 * 1024 + 512 * 1024, file_format="flac"),
        parent=_parent(), total_items=12,
    ) == "<b>آهنگ نمونه</b> — خواننده\nآلبوم «آلبوم نمونه» · ترک ۲ از ۱۲ · ۳:۰۵\nFLAC · ۲۴٫۵ مگ"
    assert COMMAND_DESCRIPTIONS == (
        ("start", "شروع و معرفی"),
        ("help", "راهنما و لینک‌های پشتیبانی‌شده"),
        ("queue", "صف و کارهای در حال انجام"),
        ("history", "کارهای قبلی"),
        ("settings", "کیفیت صدا"),
        ("cancel", "لغو کار (دکمه‌ی روی کارت راحت‌تره)"),
    )


def test_no_english_outside_allowlist():
    now = time.time()
    row = QueueRow(parent=_parent(created_at=now), counts=_counts())
    failed = QueueRow(
        parent=_parent(status=JobStatus.FAILED, created_at=now),
        counts=_counts(total=1, queued=0, running=0, completed=0, failed=1),
    )
    surfaces = [
        ui.START_TEXT,
        ui.help_text(("Spotify", "Tidal"), True),
        ui.help_text((), False),
        ui.settings_text({"quality": "LOSSLESS"}, tuple(ui.QUALITY_LABELS)),
        ui.queue_text([row], now=now),
        ui.queue_text([]),
        ui.history_text([failed], now=now),
        ui.history_text([]),
        ui.card_text("queued", kind="track"),
        ui.card_text("resolving", title="آهنگ"),
        ui.card_text("downloading", title="آهنگ", percent=40, progress_mb=12, total_mb=30),
        ui.card_text("uploading", title="آهنگ", progress_mb=12),
        ui.card_text("failed", title="آهنگ", category="provider_error"),
        ui.card_text("interrupted", title="آهنگ", category="interrupted"),
        ui.aggregate_done_text(row),
        ui.terminal_summary_text(failed, card_ok=False, category="download_error"),
        ui.upload_caption(_item(), "LOSSLESS", DownloadOutcome(ok=True, file_size=10**7, file_format="flac")),
        ui.DENIAL_TEXT, ui.unsupported_link_text(), ui.multiple_links_text(),
        ui.no_link_text(), ui.unknown_command_text(), ui.non_text_text(),
        ui.cancel_usage_text(), ui.limit_text(5, 5), ui.global_limit_text(100),
        ui.terminal_summary_text(failed, card_ok=True),
        *[ui.friendly_reason(c) for c in (
            "unsupported_link", "no_match", "provider_error", "download_error",
            "telegram_delivery_error", "file_too_large", "cancelled",
            "interrupted", "internal_error", "too_many_tracks", None)],
        *[b.text for b in _buttons(ui.settings_keyboard(tuple(ui.QUALITY_LABELS), "HIGH", OWNER, OWNER))],
        *[b.text for b in _buttons(ui.queue_keyboard([row], OWNER, OWNER))],
        *[b.text for b in _buttons(ui.history_keyboard([failed], OWNER, OWNER))],
        *[b.text for b in _buttons(ui.nav_keyboard(OWNER, OWNER))],
    ]
    allowlist = ["Spotify", "Tidal", "FLAC", "/start", "/help", "/queue",
                 "/history", "/settings", "/cancel"]
    for surface in surfaces:
        text = re.sub(r"<[^>]+>", "", surface)
        for allowed in allowlist:
            text = text.replace(allowed, "")
        assert not re.search(r"[A-Za-z]", text), surface
        assert "Unknown" not in surface and "[LOSSLESS]" not in surface


def test_keyboard_callback_matrix():
    row = QueueRow(parent=_parent(), counts=_counts())
    failed = QueueRow(parent=_parent(status=JobStatus.FAILED),
                      counts=_counts(total=1, queued=0, running=0, completed=0, failed=1))
    markups = [
        ui.nav_keyboard(OWNER, GROUP),
        ui.settings_keyboard(tuple(ui.QUALITY_LABELS), "LOSSLESS", OWNER, GROUP),
        ui.queue_keyboard([row], OWNER, GROUP),
        ui.queue_keyboard([], OWNER, GROUP),
        ui.history_keyboard([failed], OWNER, GROUP),
        ui.history_keyboard([], OWNER, GROUP),
        ui.card_keyboard("downloading", "abcdef123456", 12),
        ui.card_keyboard("failed", "abcdef123456", 1, category="download_error"),
        ui.card_keyboard("failed", "abcdef123456", 0, category="too_many_tracks",
                         owner_id=OWNER, chat_id=GROUP),
        ui.retry_keyboard("abcdef123456"),
        ui.help_action_keyboard(OWNER, GROUP),
        ui.queue_action_keyboard(OWNER, GROUP),
    ]
    for markup in markups:
        assert markup is not None
        for button in _buttons(markup):
            assert len(button.callback_data.encode()) <= 64
            assert ui.parse_callback_data(button.callback_data) is not None, button.callback_data
            # Plain verb/page labels: no emoji except the ✓ current marker.
            assert not re.search(r"[\U0001F300-\U0001FAFF⏳🔎📥📤✅❌⚠️🔒⚙️📋🕘🎧]", button.text)
    # Settings: one quality per row, current marked, Persian labels.
    settings = ui.settings_keyboard(tuple(ui.QUALITY_LABELS), "HIGH", OWNER, OWNER)
    quality_rows = [r for r in settings.inline_keyboard if r[0].callback_data.startswith("pref:")]
    assert len(quality_rows) == 6 and all(len(r) == 1 for r in quality_rows)
    assert [r[0].text for r in quality_rows] == [
        "های‌رز لاس‌لس", "های‌رز", "لاس‌لس", "✓ بالا", "سبک", "دالبی اتمس"]
    # Refresh always present, even when empty; nav on every page.
    for markup in (ui.queue_keyboard([], OWNER, OWNER), ui.history_keyboard([], OWNER, OWNER)):
        datas = [b.callback_data for b in _buttons(markup)]
        assert any(d.startswith("refresh:") for d in datas)
        assert any(d.startswith("nav:help:") for d in datas)
    # Queue cancel covers running parents too.
    datas = [b.callback_data for b in _buttons(ui.queue_keyboard([row], OWNER, OWNER))]
    assert "cancelp:abcdef123456" in datas
    # History retry for failed rows.
    datas = [b.callback_data for b in _buttons(ui.history_keyboard([failed], OWNER, OWNER))]
    assert "retry:abcdef123456" in datas


def test_relative_time_persian():
    tehran = ZoneInfo("Asia/Tehran")
    now = datetime(2026, 12, 26, 15, 0, tzinfo=tehran).timestamp()
    assert ui.relative_time(now - 30, now) == "همین الان"
    assert ui.relative_time(now - 5 * 60, now) == "۵ دقیقه پیش"
    assert ui.relative_time(now - 2 * 3600, now) == "امروز ساعت ۱۳:۰۰"
    assert ui.relative_time(now - 26 * 3600, now) == "دیروز ساعت ۱۳:۰۰"
    assert ui.relative_time(now - 3 * 86400, now) == "۳ روز پیش"
    assert ui.relative_time(now - 14 * 86400, now) == "۲ هفته پیش"


# ---------------------------------------------------------------------------
# B5 truncation / filename / Unknown
# ---------------------------------------------------------------------------


def test_html_safe_truncation_hostile_titles():
    hostile = ("&<b>\"'" * 200) + "x" * 500
    for text in (
        ui.card_text("downloading", title=hostile, performer=hostile),
        ui.queue_text([QueueRow(parent=_parent(title=hostile), counts=_counts())] * 20),
        ui.history_text([QueueRow(parent=_parent(title=hostile), counts=_counts())] * 10),
        ui.upload_caption(_item(title=hostile, performer=hostile), "LOSSLESS",
                          DownloadOutcome(ok=True, file_size=10**7, file_format="flac"),
                          parent=_parent(title=hostile), total_items=12),
        ui.aggregate_done_text(
            QueueRow(parent=_parent(title=hostile), counts=_counts()),
            [hostile] * 10,
        ),
    ):
        assert len(text) <= 4096
        # No partial entities.
        assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#[0-9a-zA-Z]+;)", text)
    caption = ui.upload_caption(_item(title=hostile, performer=hostile), "LOSSLESS",
                                DownloadOutcome(ok=True, file_size=10**7, file_format="flac"))
    assert len(caption) <= 1024
    truncated = ui.truncate_html("<b>" + "&amp;" * 500 + "</b>", 100)
    assert len(truncated) <= 100 and truncated.endswith("</b>")
    assert not re.search(r"&(?!amp;)", truncated)


def test_filename_byte_cap_and_unknown():
    outcome = DownloadOutcome(ok=True, file_format="flac")
    name = ui.upload_filename(_item(title="آ" * 300, performer="ب" * 300), outcome)
    assert len(name.encode()) <= 180 and name.endswith(".flac")
    name.encode().decode()  # valid utf-8, no split codepoint
    assert ui.upload_filename(_item(title="Unknown", performer="Unknown Artist"), outcome) == "بدون اسم.flac"
    assert ui.upload_filename(_item(title="", performer=""), outcome) == "بدون اسم.flac"
    assert "Unknown" not in ui.upload_caption(_item(title="Unknown", performer="Unknown"), "LOSSLESS", outcome)
    assert "بدون اسم" in ui.upload_caption(_item(title="Unknown", performer="Unknown"), "LOSSLESS", outcome)


def test_unknown_prefix_sanitized():
    # Placeholder prefixed onto a real name: keep the real name.
    assert ui.clean_name("Unknown Artist - آهنگ نمونه") == "آهنگ نمونه"
    assert ui.clean_name("unknown - Song") == "Song"
    assert ui.clean_name("Unknown Album: آلبوم نمونه") == "آلبوم نمونه"
    assert ui.clean_name("Unknown Artist – Unknown Title", "بدون اسم") == "بدون اسم"
    # Qualified placeholder with nothing real behind it: fallback.
    assert ui.clean_name("Unknown Artist (Official)") == ""
    assert ui.clean_name("Unknown [2024]", "بدون اسم") == "بدون اسم"
    # Real names starting with "Unknown" are not placeholders.
    assert ui.clean_name("Unknown Pleasures") == "Unknown Pleasures"
    assert ui.clean_name("Unknown Mortal Orchestra") == "Unknown Mortal Orchestra"
    # Surfaces: caption/filename carry no Unknown leak either.
    outcome = DownloadOutcome(ok=True, file_format="flac")
    item = _item(title="Unknown Artist - آهنگ نمونه", performer="Unknown Artist")
    caption = ui.upload_caption(item, "LOSSLESS", outcome)
    assert "Unknown" not in caption and "آهنگ نمونه" in caption
    assert ui.upload_filename(item, outcome) == "آهنگ نمونه.flac"


async def test_unknown_metadata_never_leaks(app):
    await send_message(app, OWNER, UNKNOWN_URL)
    await run_worker_until_done(app)
    assert len(app.delivery.documents) == 1
    _, _, filename, caption = app.delivery.documents[0]
    assert filename == "بدون اسم.flac"
    assert "بدون اسم" in caption
    everything = " ".join(app.delivery.all_text + [caption, filename])
    assert "Unknown" not in everything


# ---------------------------------------------------------------------------
# percent semantics
# ---------------------------------------------------------------------------


def test_percent_of_rules():
    assert ui.percent_of(12, 30) == 40
    assert ui.percent_of(29.9, 30) == 99  # floor + cap 99 in flight
    assert ui.percent_of(30, 30) == 99
    assert ui.percent_of(5, 0) is None  # unknown total: MB only
    assert ui.percent_of(-1, 30) is None
    assert ui.percent_of(float("nan"), 30) is None
    assert ui.percent_of(5, float("inf")) is None
    # total=0 card shows megabytes, no percent sign anywhere
    text = ui.card_text("downloading", title="آهنگ", progress_mb=12.0, total_mb=0)
    assert "۱۲٫۰ مگ گرفته شده" in text and "٪" not in text


def test_album_count_percent_capped_99_until_terminal():
    # All tracks finished but parent not terminal yet: ٪۹۹, never ٪۱۰۰.
    for stage in ("queued", "downloading", "uploading"):
        text = ui.card_text(stage, title="آلبوم نمونه", kind="album", finished=3, total=3)
        assert "۳ از ۳ ترک تموم شده · ٪۹۹" in text, (stage, text)
        assert "٪۱۰۰" not in text
    # Truly terminal stages may show ٪۱۰۰.
    for stage in ("done", "failed"):
        text = ui.card_text(stage, title="آلبوم نمونه", kind="album", finished=3, total=3)
        assert "٪۱۰۰" in text, (stage, text)


async def test_percent_tracker_monotonic_quantize_restart(app):
    parent = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    editor = CardEditor(app.repo, app.delivery)
    editor.set_phase(parent.id, "downloading", current_title="آهنگ")

    def sample(progress, total=30.0, stage="downloading"):
        return TransferProgress(progress_mb=progress, total_mb=total, stage=stage)

    assert editor.set_progress(parent.id, sample(0)) is True  # ٪۰ first
    assert editor.set_progress(parent.id, sample(1.2)) is False  # 4% < 5pp
    assert editor.set_progress(parent.id, sample(1.5)) is True  # 5%
    assert editor.set_progress(parent.id, sample(1.4)) is False  # jitter down
    assert editor._progress[parent.id]["percent"] == 5  # monotonic
    # Total revised upward: percent holds instead of going backwards.
    assert editor.set_progress(parent.id, sample(1.5, total=60.0)) is False
    assert editor._progress[parent.id]["percent"] == 5
    # Provider restart: big drop resets visibly.
    assert editor.set_progress(parent.id, sample(0.1, total=30.0)) is True
    assert editor._progress[parent.id]["restarted"] is True
    assert editor._progress[parent.id]["percent"] == 0
    # Unknown total: megabytes quantized by 5 MiB.
    editor.set_phase(parent.id, "downloading")
    assert editor.set_progress(parent.id, sample(3, total=0)) is True
    assert editor.set_progress(parent.id, sample(6, total=0)) is False
    assert editor.set_progress(parent.id, sample(8.5, total=0)) is True
    assert editor._progress[parent.id]["percent"] is None


class _FakeBroadcaster:
    def __init__(self, emit_stats=None):
        self.queue = None
        self.subscribed = False
        self.unsubscribed = False
        self._emit_stats = emit_stats

    async def subscribe(self, queue):
        self.queue = queue
        self.subscribed = True

    async def unsubscribe(self, queue):
        self.unsubscribed = True

    def emit(self, stats):
        self.queue.put_nowait(stats)


async def test_adapter_broadcaster_percent_and_degrade(tmp_path):
    from bot.mornye import ItemDownloadRequest, RealMornyeAdapter

    out = tmp_path / "out"
    out.mkdir()
    song = out / "song.flac"
    song.write_bytes(b"\x00" * 1024)
    broadcaster = _FakeBroadcaster()

    class FakeClient:
        def application_config(self):
            return object()

        async def download_request(self, request):
            broadcaster.emit({"downloads": [{
                "status": "downloading", "progress": 12.0, "total_size": 30.0,
                "speed": 2.5, "eta_seconds": 7,
            }]})
            broadcaster.emit({"downloads": [{
                "status": "downloading", "progress": 5.0, "total_size": 0.0,
                "speed": 0.0, "eta_seconds": None,
            }]})
            await asyncio.sleep(0.05)
            return SimpleNamespace(
                succeeded=[SimpleNamespace(file_path=str(song), provider="fake", format="flac")],
                skipped=[], failed=[],
            )

    adapter = RealMornyeAdapter(
        output_dir=out, config_dir=tmp_path / "cfg",
        broadcaster_factory=lambda: broadcaster,
    )
    adapter._clients["LOSSLESS"] = FakeClient()
    samples = []
    outcome = await adapter.download(ItemDownloadRequest(
        ref=TRACK_URL, quality="LOSSLESS", on_progress=samples.append))
    assert outcome.ok
    assert broadcaster.subscribed and broadcaster.unsubscribed
    assert samples[0] == TransferProgress(12.0, 30.0, 2.5, 7.0, "downloading")
    assert samples[1].total_mb == 0.0 and samples[1].speed_mbps is None

    # Guarded import/factory failure degrades silently, download still works.
    def boom():
        raise ImportError("no broadcaster")

    adapter2 = RealMornyeAdapter(
        output_dir=out, config_dir=tmp_path / "cfg2", broadcaster_factory=boom)
    adapter2._clients["LOSSLESS"] = FakeClient()
    samples2 = []
    outcome2 = await adapter2.download(ItemDownloadRequest(
        ref=TRACK_URL, quality="LOSSLESS", on_progress=samples2.append))
    assert outcome2.ok and samples2 == []


async def test_upload_counting_input_file(tmp_path):
    path = tmp_path / "song.flac"
    path.write_bytes(b"\x00" * 300_000)
    seen = []
    counting = CountingFSInputFile(
        path=path, filename="song.flac",
        on_progress=lambda sent, total: seen.append((sent, total)),
    )
    chunks = [chunk async for chunk in counting.read(bot=None)]
    assert sum(len(c) for c in chunks) == 300_000
    assert seen and seen[-1] == (300_000, 300_000)
    # Even at 100% of bytes handed over, shown percent caps at 99.
    assert ui.percent_of(300_000 / 1048576, 300_000 / 1048576) == 99


async def test_worker_percent_reaches_card(app):
    app.cards._private_interval = 0
    app.fake.progress_samples = [
        TransferProgress(progress_mb=12.0, total_mb=30.0, speed_mbps=2.5, eta_s=7),
    ]
    await send_message(app, OWNER, TRACK_URL)
    await run_worker_until_done(app)
    await asyncio.sleep(0.05)
    edits = [t for _, _, t, _ in app.delivery.edits]
    assert any("٪۴۰" in t and "۱۲٫۰ مگ از ۳۰٫۰ مگ" in t for t in edits), edits
    # Upload counting percent also reached the card (FakeDelivery reports).
    assert any("📤" in t and ("٪۵۰" in t or "٪۹۹" in t) for t in edits), edits


# ---------------------------------------------------------------------------
# B1 group shared-message callbacks
# ---------------------------------------------------------------------------


async def test_group_page_callbacks_bound_owner_chat(app):
    # Foreign tap on owner's settings page in a group: generic toast, no
    # edit, no pref change, nothing leaked.
    await send_callback(
        app, USER2, f"pref:quality:HIGH:{OWNER}:{GROUP}",
        chat_id=GROUP, chat_type="group",
    )
    assert _answers(app) == ["این دکمه برای تو نیست."]
    assert await app.repo.get_pref(USER2, "quality") is None
    assert await app.repo.get_pref(OWNER, "quality") is None
    assert edited_texts(app) == []

    # Queue refresh foreign tap: no queue leak via edit.
    await send_callback(
        app, USER2, f"refresh:queue:{OWNER}:{GROUP}",
        chat_id=GROUP, chat_type="group",
    )
    assert _answers(app)[-1] == "این دکمه برای تو نیست."
    assert edited_texts(app) == []

    # Nav foreign tap denied too.
    await send_callback(
        app, USER2, f"nav:history:{OWNER}:{GROUP}",
        chat_id=GROUP, chat_type="group",
    )
    assert _answers(app)[-1] == "این دکمه برای تو نیست."
    assert edited_texts(app) == []

    # Owner tap in the bound chat works.
    await send_callback(
        app, OWNER, f"pref:quality:HIGH:{OWNER}:{GROUP}",
        chat_id=GROUP, chat_type="group",
    )
    assert await app.repo.get_pref(OWNER, "quality") == "HIGH"
    assert edited_texts(app)

    # Legacy unbound page callback in a group is refused.
    await send_callback(app, OWNER, "pref:quality:LOW", chat_id=GROUP, chat_type="group")
    assert _answers(app)[-1] == "این دکمه برای تو نیست."
    assert await app.repo.get_pref(OWNER, "quality") == "HIGH"


async def test_group_parent_callbacks_verify_owner_and_chat(app):
    await send_message(app, OWNER, ALBUM_URL, chat_id=GROUP, chat_type="group", reply_to_bot=True)
    parent = (await app.repo.user_parents(OWNER))[0]
    assert parent.chat_id == GROUP

    # Foreign tap on the shared card: generic toast, job untouched.
    await send_callback(app, USER2, f"cancelp:{parent.id}", chat_id=GROUP, chat_type="group")
    assert _answers(app)[-1] == "این دکمه برای تو نیست."
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.QUEUED

    # Cross-chat tap by the owner (different group): denied.
    await send_callback(app, OWNER, f"cancelp:{parent.id}", chat_id=OTHER_GROUP, chat_type="group")
    assert _answers(app)[-1] == "این دکمه برای تو نیست."
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.QUEUED

    # Owner from their private queue page: allowed.
    await send_callback(
        app, OWNER, f"cancelp:{parent.id}", chat_id=OWNER,
        button_datas=[f"refresh:queue:{OWNER}:{OWNER}"],
    )
    assert _answers(app)[-1] == "لغو شد."
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.CANCELLED


async def test_nav_edits_in_place_not_new_message(app):
    await send_message(app, OWNER, "/start")
    sends_before = len([m for m in app.session.requests if isinstance(m, SendMessage)])
    await send_callback(app, OWNER, f"nav:help:{OWNER}:{OWNER}", message_id=4242)
    sends_after = len([m for m in app.session.requests if isinstance(m, SendMessage)])
    assert sends_after == sends_before  # edited, not a new message
    edits = [m for m in app.session.requests if isinstance(m, EditMessageText)]
    assert edits and edits[-1].message_id == 4242
    assert "راهنما" in edits[-1].text
    assert _answers(app) == [""]  # exactly one answer


# ---------------------------------------------------------------------------
# B2 document-send 429 / classification
# ---------------------------------------------------------------------------


def test_delivery_error_classification():
    from aiogram.exceptions import (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramNetworkError,
        TelegramRetryAfter,
        TelegramServerError,
    )
    from aiogram.methods import SendDocument

    method = SendDocument(chat_id=1, document="x")
    flood = classify_telegram_error(
        TelegramRetryAfter(method=method, message="flood", retry_after=30))
    assert flood.kind == "flood" and flood.retry_after == 30 and flood.retryable
    assert classify_telegram_error(
        TelegramBadRequest(method=method, message="file is too big")).kind == "permanent"
    assert classify_telegram_error(
        TelegramForbiddenError(method=method, message="blocked")).kind == "permanent"
    assert classify_telegram_error(
        TelegramNetworkError(method=method, message="boom")).kind == "transient"
    assert classify_telegram_error(
        TelegramServerError(method=method, message="502")).kind == "transient"
    not_modified = classify_telegram_error(
        TelegramBadRequest(method=method, message="message is not modified"))
    assert not_modified.not_modified


async def test_document_429_retried_honoring_retry_after(app):
    waits = []

    async def fake_sleep(delay):
        waits.append(delay)

    app.worker._sleep = fake_sleep
    attempts = {"n": 0}
    real_send = app.delivery.send_document

    async def flaky(chat_id, path, filename, caption, *, on_progress=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise DeliveryError("flood", retry_after=30, kind="flood")
        return await real_send(chat_id, path, filename, caption, on_progress=on_progress)

    app.delivery.send_document = flaky
    await send_message(app, OWNER, TRACK_URL)
    await run_worker_until_done(app)
    assert attempts["n"] == 3
    assert waits == [30, 30]  # retry_after honored per attempt
    parent = (await app.repo.user_parents(OWNER))[0]
    assert parent.status == JobStatus.COMPLETED
    assert len(app.delivery.documents) == 1


async def test_document_429_exhausted_requeues_never_terminal_failed(app):
    waits = []

    async def fake_sleep(delay):
        waits.append(delay)

    app.worker._sleep = fake_sleep

    async def always_flood(chat_id, path, filename, caption, *, on_progress=None):
        raise DeliveryError("flood", retry_after=999, kind="flood")

    app.delivery.send_document = always_flood
    await send_message(app, OWNER, TRACK_URL)
    await run_worker_until_done(app)
    parent = (await app.repo.user_parents(OWNER))[0]
    item = (await app.repo.parent_items(parent.id))[0]
    # Bounded attempts, each wait capped at 120s, then requeued - not failed.
    assert waits[:3] == [120, 120, 120]
    assert item.status == JobStatus.QUEUED
    assert parent.status == JobStatus.QUEUED
    assert parent.terminal_notified is False
    assert app.delivery.documents == []
    # After cooldown with delivery healthy again, it completes.
    app.worker._delivery_cooldown_until.clear()
    del app.delivery.send_document  # restore bound method
    await run_worker_until_done(app)
    parent = await app.repo.get_parent(parent.id)
    assert parent.status == JobStatus.COMPLETED
    assert len(app.delivery.documents) == 1


# ---------------------------------------------------------------------------
# B3/B7 exactly-once terminal + startup notice
# ---------------------------------------------------------------------------


async def test_terminal_summary_exactly_once_across_restart(app):
    await send_message(app, OWNER, NO_MATCH_URL)
    await run_worker_until_done(app)
    summaries = [t for t in app.delivery.texts_text if "نشد رسید" in t]
    assert len(summaries) == 1
    parent = (await app.repo.user_parents(OWNER))[0]
    assert parent.terminal_notified is True
    # Simulated restart: fresh editor + notifier, notify again -> nothing.
    cards2 = CardEditor(app.repo, app.delivery)
    notifier2 = TerminalNotifier(app.repo, app.delivery, cards2)
    assert await notifier2.notify_parent(parent.id) is False
    assert await startup_terminal_fixup(app.repo, app.delivery, cards2) == 0
    assert [t for t in app.delivery.texts_text if "نشد رسید" in t] == summaries


async def test_album_terminal_one_summary_card_replaced(app):
    await send_message(app, OWNER, ALBUM_URL)
    await run_worker_until_done(app)
    summaries = [t for t in app.delivery.texts_text if "آلبوم «Fake Album» تموم شد" in t]
    assert len(summaries) == 1
    assert "۳ تا رسیده" in summaries[0]
    card_edits = [t for _, _, t, _ in app.delivery.edits if "«Fake Album» تموم شد" in t]
    assert card_edits and summaries[0] not in card_edits  # distinct, not duplicate
    # Notify again (restart) -> still one.
    assert await app.worker.notifier.notify_parent(
        (await app.repo.user_parents(OWNER))[0].id) is False
    assert len([t for t in app.delivery.texts_text if "آلبوم «Fake Album» تموم شد" in t]) == 1


async def test_startup_interrupted_notice_once_twice_restart(app):
    await send_message(app, OWNER, TRACK_URL)
    parent = (await app.repo.user_parents(OWNER))[0]
    await app.worker.run_once()  # expansion
    item = (await app.repo.parent_items(parent.id))[0]
    await app.repo.begin_item(item.id)
    await app.repo.startup_recover()
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.INTERRUPTED

    sent1 = await startup_terminal_fixup(app.repo, app.delivery, CardEditor(app.repo, app.delivery))
    texts_after_first = list(app.delivery.texts_text)
    sent2 = await startup_terminal_fixup(app.repo, app.delivery, CardEditor(app.repo, app.delivery))
    assert sent1 == 1 and sent2 == 0
    assert app.delivery.texts_text == texts_after_first  # one notice total
    assert any("قطع شد" in t for t in texts_after_first)
    # Retry button lives on the card edit.
    retry_edits = [
        m for _, _, t, m in app.delivery.edits
        if m and any(b.callback_data.startswith("retry:") for b in _buttons(m))
    ]
    assert retry_edits


async def test_album_retry_card_shows_queued_not_done(app):
    # Partially failed album: terminal card is the aggregate.  Tapping
    # retry re-queues the failed track; the handler renders with
    # terminal=True as a throttle bypass, but the card must show the live
    # queued state, not the aggregate "تموم شد" while QUEUED.
    await send_message(app, OWNER, ALBUM_PARTIAL_FAIL_URL)
    await run_worker_until_done(app)
    parent = (await app.repo.user_parents(OWNER))[0]
    assert parent.status == JobStatus.FAILED
    assert parent.status_message_id is not None
    edits_before = len(app.delivery.edits)

    await send_callback(app, OWNER, f"retry:{parent.id}",
                        message_id=parent.status_message_id)
    assert _answers(app)[-1] == "دوباره رفت توی صف ✓"
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.QUEUED
    new_edits = app.delivery.edits[edits_before:]
    assert new_edits, "retry must flip the tapped card immediately"
    _, _, text, markup = new_edits[-1]
    assert "⏳ لینکت رسید، تو صفی" in text
    assert "«Partly Broken Album» تموم شد" not in text
    assert "۲ از ۳ ترک تموم شده · ٪۶۶" in text
    datas = [b.callback_data for b in _buttons(markup)]
    assert datas == [f"cancelp:{parent.id}"]  # live card: cancel, no retry


async def test_startup_interrupted_without_card_one_fresh_message(app):
    # Interrupted parent whose card message never existed: startup sends
    # the fresh card, and that card IS the notification - no second fresh
    # summary, and a second restart sends nothing fresh at all.
    await send_message(app, OWNER, TRACK_URL)
    parent = (await app.repo.user_parents(OWNER))[0]
    await app.worker.run_once()  # expansion
    item = (await app.repo.parent_items(parent.id))[0]
    await app.repo.begin_item(item.id)
    await app.repo.startup_recover()
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.INTERRUPTED
    await app.repo.set_parent_card(parent.id, None)  # card never existed
    app.delivery.texts.clear()
    app.delivery.edits.clear()
    app.delivery.markups.clear()

    sent1 = await startup_terminal_fixup(
        app.repo, app.delivery, CardEditor(app.repo, app.delivery))
    assert sent1 == 0  # no summary: the fresh card notified by itself
    assert len(app.delivery.texts) == 1, app.delivery.texts_text
    assert "وسط کار قطع شد" in app.delivery.texts_text[0]
    # Retry button rides on that one fresh card.
    datas = [b.callback_data for b in _buttons(app.delivery.markups[-1])]
    assert datas == [f"retry:{parent.id}"]
    assert (await app.repo.get_parent(parent.id)).terminal_notified is True

    sent2 = await startup_terminal_fixup(
        app.repo, app.delivery, CardEditor(app.repo, app.delivery))
    assert sent2 == 0
    assert len(app.delivery.texts) == 1  # second restart: zero fresh


async def test_terminal_claim_migration_existing_rows(tmp_path):
    import aiosqlite

    from bot.db import apply_migrations

    conn = await aiosqlite.connect(str(tmp_path / "old.sqlite3"), isolation_level=None)
    conn.row_factory = aiosqlite.Row
    # Simulate a pre-round-2 database at migration 2 with history.
    await conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)")
    await conn.execute("INSERT INTO schema_migrations VALUES (2, 0)")
    await conn.execute(
        "CREATE TABLE parent_jobs (id TEXT PRIMARY KEY, telegram_user_id INTEGER,"
        " chat_id INTEGER, url TEXT, request_type TEXT, title TEXT, status TEXT,"
        " cancel_requested INTEGER, error_category TEXT, error_message TEXT,"
        " created_at REAL, updated_at REAL, status_message_id INTEGER)")
    await conn.execute(
        "INSERT INTO parent_jobs VALUES ('old1', 100, 100, 'u', 'track', 't',"
        " 'failed', 0, NULL, NULL, 0, 0, NULL)")
    await apply_migrations(conn)
    cursor = await conn.execute("SELECT terminal_notified FROM parent_jobs WHERE id='old1'")
    row = await cursor.fetchone()
    assert row[0] == 1  # existing history assumed notified: no re-notify spam
    await conn.close()


# ---------------------------------------------------------------------------
# B4 flood / transient / per-chat throttle / callback debounce
# ---------------------------------------------------------------------------


async def test_card_flood_terminal_rescheduled_not_dropped(app):
    parent = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    await app.repo.set_parent_card(parent.id, 777)
    now = [1000.0]
    waits = []

    async def fake_sleep(delay):
        waits.append(delay)
        now[0] += delay

    editor = CardEditor(app.repo, app.delivery, clock=lambda: now[0], sleep=fake_sleep)
    real_edit = app.delivery.edit_text
    state = {"n": 0}

    async def flood_once(chat_id, message_id, text, reply_markup=None):
        state["n"] += 1
        if state["n"] == 1:
            raise DeliveryError("flood", retry_after=999, kind="flood")
        return await real_edit(chat_id, message_id, text, reply_markup=reply_markup)

    app.delivery.edit_text = flood_once
    await app.repo.fail_parent(parent.id, "download_error", "x")
    editor.set_phase(parent.id, "failed", category="download_error")
    result = await editor.request_render(parent.id, terminal=True)
    assert result == "deferred"  # terminal bypasses interval, not 429
    await asyncio.sleep(0.05)  # let the rescheduled timer fire
    assert waits == [120]  # retry_after capped at 120 per wait
    assert any("نشد بگیرمش" in t for _, _, t, _ in app.delivery.edits)
    await editor.drain()


async def test_card_transient_backoff_and_per_chat_throttle(app):
    p1 = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    p2 = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    await app.repo.set_parent_card(p1.id, 701)
    await app.repo.set_parent_card(p2.id, 702)
    now = [1000.0]
    waits = []

    async def fake_sleep(delay):
        waits.append(delay)
        now[0] += delay

    async def hanging_sleep(delay):
        waits.append(delay)
        await asyncio.Event().wait()

    editor = CardEditor(app.repo, app.delivery, clock=lambda: now[0], sleep=hanging_sleep)
    editor.set_phase(p1.id, "resolving")
    assert await editor.request_render(p1.id) == "edited"
    # Same chat, inside 5s: stage + percent renders coalesce/defer.
    editor.set_phase(p2.id, "downloading")
    assert await editor.request_render(p2.id) == "deferred"
    assert await editor.request_render(p2.id, priority=PRIORITY_PERCENT) == "deferred"
    # Terminal bypasses the interval.
    await app.repo.fail_parent(p2.id, "download_error", "x")
    assert await editor.request_render(p2.id, terminal=True) == "edited"
    await editor.drain()

    # Transient edit failures back off 2s, 4s then succeed.
    p3 = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    await app.repo.set_parent_card(p3.id, 703)
    real_edit = app.delivery.edit_text
    state = {"n": 0}

    async def flaky(chat_id, message_id, text, reply_markup=None):
        state["n"] += 1
        if state["n"] <= 2:
            raise DeliveryError("transient", kind="transient")
        return await real_edit(chat_id, message_id, text, reply_markup=reply_markup)

    app.delivery.edit_text = flaky
    waits.clear()
    editor = CardEditor(app.repo, app.delivery, clock=lambda: now[0], sleep=fake_sleep)
    editor.set_phase(p3.id, "resolving")
    now[0] += 10
    assert await editor.request_render(p3.id) == "deferred"
    await asyncio.sleep(0.05)
    await asyncio.sleep(0.05)
    assert waits == [2.0, 4.0]
    assert any(mid == 703 for _, mid, _, _ in app.delivery.edits)
    await editor.drain()


async def test_concurrent_renders_same_chat_one_edit(app):
    # Two non-terminal renders for different parents in one chat, started
    # concurrently: both pass the request-time throttle check (no edit has
    # landed yet), so the interval must be re-checked inside the per-chat
    # lock - exactly one edits, the other defers.
    p1 = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    p2 = await app.repo.create_parent(OWNER, OWNER, TRACK_URL)
    await app.repo.set_parent_card(p1.id, 711)
    await app.repo.set_parent_card(p2.id, 712)
    now = [1000.0]
    waits = []

    async def hanging_sleep(delay):
        waits.append(delay)
        await asyncio.Event().wait()

    editor = CardEditor(app.repo, app.delivery, clock=lambda: now[0],
                        sleep=hanging_sleep)
    editor.set_phase(p1.id, "resolving")
    editor.set_phase(p2.id, "downloading")

    edit_started = asyncio.Event()
    release_edit = asyncio.Event()
    real_edit = app.delivery.edit_text
    state = {"n": 0}

    async def blocking_first_edit(chat_id, message_id, text, reply_markup=None):
        state["n"] += 1
        if state["n"] == 1:
            edit_started.set()
            await release_edit.wait()  # hold the per-chat lock mid-edit
        return await real_edit(chat_id, message_id, text, reply_markup=reply_markup)

    app.delivery.edit_text = blocking_first_edit
    first = asyncio.create_task(editor.request_render(p1.id))
    await asyncio.wait_for(edit_started.wait(), timeout=5)
    second = asyncio.create_task(editor.request_render(p2.id))
    await asyncio.sleep(0.05)  # second passes request check, waits on lock
    release_edit.set()
    results = await asyncio.gather(first, second)
    assert sorted(results) == ["deferred", "edited"]
    assert len(app.delivery.edits) == 1  # one edit inside the 5s interval
    assert waits == [5.0]  # deferred render coalesced for the interval
    await editor.drain()


async def test_callback_edit_debounce_dedupe_answer_once(app):
    # Two rapid pref taps on the same message: first edit immediate, second
    # coalesced; each callback answered exactly once.
    await send_callback(app, OWNER, "pref:quality:HIGH", message_id=555)
    await send_callback(app, OWNER, "pref:quality:LOW", message_id=555)
    edits = [m for m in app.session.requests if isinstance(m, EditMessageText)]
    assert len(edits) == 1 and "بالا" in edits[0].text
    assert _answers(app) == ["کیفیت شد بالا ✓", "کیفیت شد سبک ✓"]
    await asyncio.sleep(0.85)
    edits = [m for m in app.session.requests if isinstance(m, EditMessageText)]
    assert len(edits) == 2 and "سبک" in edits[-1].text
    assert await app.repo.get_pref(OWNER, "quality") == "LOW"


# ---------------------------------------------------------------------------
# B6 album cap + B8 unknown/non-text
# ---------------------------------------------------------------------------


async def test_album_over_cap_nothing_queued(app):
    assert MAX_TRACKS_PER_PARENT == 50
    assert app.cfg.max_tracks_per_parent == 50
    await send_message(app, OWNER, BIG_ALBUM_URL)
    await run_worker_until_done(app)
    parent = (await app.repo.user_parents(OWNER))[0]
    assert parent.status == JobStatus.FAILED
    assert parent.error_category == "too_many_tracks"
    assert await app.repo.parent_items(parent.id) == []  # nothing queued
    assert app.delivery.documents == []
    everything = " ".join(app.delivery.all_text)
    assert "۵۰ ترک" in everything
    # No retry button (same result guaranteed); help action instead.
    datas = [
        b.callback_data
        for _, _, _, m in app.delivery.edits if m
        for b in _buttons(m)
    ]
    assert not any(d.startswith("retry:") for d in datas)


async def test_unknown_command_and_non_text(app):
    await send_message(app, OWNER, "/frobnicate")
    assert "این دستور رو نمی‌شناسم" in sent_texts(app)[-1]
    method = [m for m in app.session.requests if isinstance(m, SendMessage)][-1]
    assert any(b.text == "راهنما رو ببین" for b in _buttons(method.reply_markup))

    # Group, unaddressed: silent. Addressed to the bot: friendly reply.
    before = len(sent_texts(app))
    await send_message(app, OWNER, "/frobnicate", chat_id=GROUP, chat_type="group")
    assert len(sent_texts(app)) == before
    await send_message(
        app, OWNER, "/frobnicate@mornye_test_bot", chat_id=GROUP, chat_type="group")
    assert "این دستور رو نمی‌شناسم" in sent_texts(app)[-1]
    await send_message(
        app, OWNER, "/frobnicate@some_other_bot", chat_id=GROUP, chat_type="group")
    assert sent_texts(app)[-1].count("نمی‌شناسم") == 1  # unchanged, still previous

    # Non-text: private gets guidance + help keyboard; group silent unless reply.
    await app.dp.feed_update(app.bot, make_non_text_update(OWNER))
    assert "فقط لینک آهنگ می‌گیرم" in sent_texts(app)[-1]
    before = len(sent_texts(app))
    await app.dp.feed_update(
        app.bot, make_non_text_update(OWNER, chat_id=GROUP, chat_type="group"))
    assert len(sent_texts(app)) == before
    await app.dp.feed_update(
        app.bot,
        make_non_text_update(OWNER, chat_id=GROUP, chat_type="group", reply_to_bot=True))
    assert "فقط لینک آهنگ می‌گیرم" in sent_texts(app)[-1]


async def test_history_retry_and_queue_cancel_running_surfaces(app):
    # Failed job appears in history with a retry button; tapping it requeues.
    await send_message(app, OWNER, NO_MATCH_URL)
    await run_worker_until_done(app)
    parent = (await app.repo.user_parents(OWNER))[0]
    await send_message(app, OWNER, "/history")
    method = [m for m in app.session.requests if isinstance(m, SendMessage)][-1]
    datas = [b.callback_data for b in _buttons(method.reply_markup)]
    assert f"retry:{parent.id}" in datas
    assert parent.id not in method.text  # no hex ids
    await send_callback(
        app, OWNER, f"retry:{parent.id}",
        button_datas=[f"refresh:history:{OWNER}:{OWNER}"],
    )
    assert _answers(app)[-1] == "دوباره رفت توی صف ✓"
    assert (await app.repo.get_parent(parent.id)).status == JobStatus.QUEUED
    assert (await app.repo.get_parent(parent.id)).terminal_notified is False
