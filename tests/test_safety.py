"""Safety: escaping, secret redaction in logs, safe filenames, URL extraction."""

from __future__ import annotations

import logging

from bot.logsetup import RedactingFilter, redact_text, setup_logging
from bot.models import DownloadOutcome, ItemJob
from bot.ui import escape, extract_urls, parse_callback_data, upload_filename
from tests.fakes import TRACK_URL

TOKEN = "54321:TEST_TOKEN_abcdefghijklmnop"


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


def test_escape_html() -> None:
    assert escape("<b>x&y</b>") == "&lt;b&gt;x&amp;y&lt;/b&gt;"


def test_extract_urls_shapes() -> None:
    assert extract_urls("plain text") == []
    assert extract_urls(f"see {TRACK_URL}.") == [TRACK_URL]
    assert extract_urls("spotify:track:abc123 now") == ["spotify:track:abc123"]
    assert len(extract_urls(f"{TRACK_URL} {TRACK_URL}")) == 1  # deduped
    assert extract_urls(f"{TRACK_URL} https://open.spotify.com/album/x") == [
        TRACK_URL,
        "https://open.spotify.com/album/x",
    ]


def test_redact_text_masks_tokens_and_query_secrets() -> None:
    message = (
        f"failed request https://api.example.com/v1?token=supersecretvalue123456 "
        f"bot={TOKEN} Authorization: Bearer abcdefghijklmnopqrstuvwxyz"
    )
    redacted = redact_text(message, extra_secrets=(TOKEN,))
    assert TOKEN not in redacted
    assert "supersecretvalue123456" not in redacted
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "<redacted-token>" in redacted
    assert "<redacted>" in redacted
    # The URL itself survives in redacted form.
    assert "https://api.example.com/v1" in redacted


def test_redacting_filter_rewrites_log_records() -> None:
    handler = ListHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(RedactingFilter(extra_secrets=(TOKEN,)))

    logger = logging.getLogger("safety.test")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        logger.info("cannot auth with %s", TOKEN)
    finally:
        logger.removeHandler(handler)

    assert handler.records, "expected the log record to be emitted"
    assert TOKEN not in handler.records[0]
    assert "<redacted-token>" in handler.records[0]


def test_setup_logging_installs_redaction() -> None:
    setup_logging("INFO", secrets=(TOKEN,))
    handler = ListHandler()
    root = logging.getLogger()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    try:
        logging.getLogger("setup.check").info("token was %s", TOKEN)
    finally:
        root.removeHandler(handler)
    assert TOKEN not in handler.records[0]


def _item(title: str, performer: str) -> ItemJob:
    return ItemJob(
        id="item00000001",
        parent_id="parent000001",
        item_index=0,
        remote_ref=TRACK_URL,
        title=title,
        performer=performer,
        duration_s=100.0,
        status="completed",
        cancel_requested=False,
        error_category=None,
        error_message=None,
        output_filename=None,
        output_size=None,
        output_format=None,
        created_at=0.0,
        updated_at=0.0,
    )


def test_upload_filename_blocks_path_traversal() -> None:
    outcome = DownloadOutcome(
        ok=True, file_path="/tmp/x/../../etc/passwd.flac", file_format="flac"
    )
    name = upload_filename(_item("../../evil/name", "a:b*c"), outcome)
    assert "/" not in name
    assert "\\" not in name
    assert ":" not in name and "*" not in name
    assert not name.startswith("..")
    assert name.endswith(".flac")


def test_parse_callback_data_rejects_garbage() -> None:
    assert parse_callback_data(None) is None
    assert parse_callback_data("") is None
    assert parse_callback_data("pref") is None  # missing key/value
    assert parse_callback_data("pref:quality:not a tier!") is None
    assert parse_callback_data("cancelp:not-hex-id!") is None
    assert parse_callback_data("cancel;rm -rf") is None
    assert parse_callback_data("x" * 200) is None
    ok = parse_callback_data("cancelp:abcdef123456")
    assert ok is not None and ok.action == "cancel_parent" and ok.arg == "abcdef123456"
    pref = parse_callback_data("pref:quality:HI_RES")
    assert pref is not None and pref.arg == "quality" and pref.value == "HI_RES"
