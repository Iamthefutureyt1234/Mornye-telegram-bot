"""End-to-end job lifecycle: happy path, failures, delivery problems."""

from __future__ import annotations

import pytest

from bot.models import ErrorCategory, JobStatus
from tests.conftest import OWNER, run_worker_until_done, send_message
from tests.fakes import (
    ALBUM_PARTIAL_FAIL_URL,
    ALBUM_URL,
    NO_MATCH_URL,
    TRACK_URL,
)


async def _submit(app, url: str) -> str:
    await send_message(app, OWNER, url)
    parents = await app.repo.user_parents(OWNER, statuses=("queued", "running"))
    assert parents
    return parents[0].id


async def test_single_track_downloads_delivers_and_cleans_up(app) -> None:
    job_id = await _submit(app, TRACK_URL)
    await run_worker_until_done(app)

    items = await app.repo.parent_items(job_id)
    assert len(items) == 1
    item = items[0]
    assert item.status == JobStatus.COMPLETED
    assert item.output_filename and item.output_filename.endswith(".flac")
    assert item.output_size == 4096
    assert item.output_format == "flac"

    assert len(app.delivery.documents) == 1
    chat_id, _path, filename, caption = app.delivery.documents[0]
    assert chat_id == OWNER
    assert "Artist" in filename and filename.endswith(".flac")
    assert "Test &lt;Track&gt;" in caption  # user text arrives HTML-escaped
    assert "[LOSSLESS]" in caption

    # Temporary artifacts are always cleaned after delivery.
    assert app.fake.temp_files() == []
    # Summary counts were reported.
    assert any("1 delivered" in t for t in app.delivery.texts_text)


async def test_album_runs_all_items_with_per_item_results(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    await run_worker_until_done(app)
    items = await app.repo.parent_items(job_id)
    assert [i.status for i in items] == [JobStatus.COMPLETED] * 3
    assert len(app.delivery.documents) == 3
    assert app.fake.temp_files() == []
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.COMPLETED
    assert any("3 delivered" in t for t in app.delivery.texts_text)


async def test_one_failed_item_does_not_abort_the_rest(app) -> None:
    job_id = await _submit(app, ALBUM_PARTIAL_FAIL_URL)
    await run_worker_until_done(app)
    items = await app.repo.parent_items(job_id)
    statuses = [i.status for i in items]
    assert statuses.count(JobStatus.COMPLETED) == 2
    assert statuses.count(JobStatus.FAILED) == 1
    failed = next(i for i in items if i.status == JobStatus.FAILED)
    assert failed.error_category == ErrorCategory.DOWNLOAD_ERROR.value
    assert len(app.delivery.documents) == 2
    # Per-item failure notice plus aggregate counts.
    assert any("Failed:" in t for t in app.delivery.texts_text)
    assert any("2 delivered, 1 failed" in t for t in app.delivery.texts_text)
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.FAILED
    assert app.fake.temp_files() == []


async def test_metadata_failure_marks_parent_failed(app) -> None:
    await _submit(app, NO_MATCH_URL)
    await run_worker_until_done(app)
    parents = await app.repo.user_parents(OWNER)
    assert parents[0].status == JobStatus.FAILED
    assert parents[0].error_category == ErrorCategory.NO_MATCH.value
    assert app.delivery.documents == []
    assert app.fake.temp_files() == []


async def test_telegram_upload_failure_is_recorded_not_retried(app) -> None:
    app.delivery.fail_documents = True
    job_id = await _submit(app, TRACK_URL)
    await run_worker_until_done(app)

    items = await app.repo.parent_items(job_id)
    assert items[0].status == JobStatus.FAILED
    assert items[0].error_category == ErrorCategory.TELEGRAM_DELIVERY_ERROR.value
    assert "could not deliver" in " ".join(app.delivery.texts_text)
    # Honest failure, no infinite retry: exactly one download attempt.
    assert app.fake.download_calls() == [TRACK_URL]
    assert app.fake.temp_files() == []
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.FAILED


@pytest.mark.parametrize(
    "app",
    [{"TELEGRAM_UPLOAD_LIMIT_MB": "1"}],
    indirect=True,
)
async def test_oversize_file_fails_with_clear_message(app) -> None:
    app.fake.file_size_override[TRACK_URL] = 2 * 1024 * 1024
    await _submit(app, TRACK_URL)
    await run_worker_until_done(app)

    items = await app.repo.parent_items((await app.repo.user_parents(OWNER))[0].id)
    item = items[0]
    assert item.status == JobStatus.FAILED
    assert item.error_category == ErrorCategory.TELEGRAM_DELIVERY_ERROR.value
    assert app.delivery.documents == []
    assert any("larger than the Telegram limit" in t for t in app.delivery.texts_text)
    assert app.fake.temp_files() == []
