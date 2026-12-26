"""The real aiogram delivery path: FSInputFile documents, captions, failures."""

from __future__ import annotations

from aiogram.enums import ParseMode
from aiogram.methods import SendDocument
from aiogram.types import FSInputFile

from bot.models import ErrorCategory, JobStatus
from tests.conftest import OWNER, edited_texts, run_worker_until_done, send_message, sent_texts
from tests.fakes import TRACK_URL


async def _submit(live_app, url: str) -> str:
    await send_message(live_app, OWNER, url)
    parents = await live_app.repo.user_parents(
        OWNER, statuses=("queued", "running")
    )
    assert parents
    return parents[0].id


async def test_successful_upload_uses_fsinputfile_and_html(live_app) -> None:
    job_id = await _submit(live_app, TRACK_URL)
    await run_worker_until_done(live_app)

    documents = [
        m for m in live_app.session.requests if isinstance(m, SendDocument)
    ]
    assert len(documents) == 1
    method = documents[0]
    assert method.chat_id == OWNER
    assert isinstance(method.document, FSInputFile)
    assert (method.document.filename or "").endswith(".flac")
    assert "Test &lt;Track&gt;" in (method.caption or "")  # escaped, parse_mode HTML
    assert method.parse_mode == ParseMode.HTML

    items = await live_app.repo.parent_items(job_id)
    assert items[0].status == JobStatus.COMPLETED
    # Temp file was removed after successful delivery.
    assert live_app.fake.temp_files() == []


async def test_telegram_rejecting_upload_fails_item_honestly(live_app) -> None:
    live_app.session.fail_send_document_message = "Bad Request: file is too big"
    job_id = await _submit(live_app, TRACK_URL)
    await run_worker_until_done(live_app)

    items = await live_app.repo.parent_items(job_id)
    assert items[0].status == JobStatus.FAILED
    assert items[0].error_category == ErrorCategory.TELEGRAM_DELIVERY_ERROR.value
    # Reason lives on the card (edit); the one fresh summary is distinct.
    assert "قبول نکرد" in " ".join(edited_texts(live_app))
    assert "نشد رسید" in " ".join(sent_texts(live_app))
    # Exactly one upload attempt - no retry loop.
    documents = [
        m for m in live_app.session.requests if isinstance(m, SendDocument)
    ]
    assert len(documents) == 1
    assert live_app.fake.temp_files() == []
    parent = await live_app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.FAILED
