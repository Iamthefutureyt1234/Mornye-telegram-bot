"""Cancellation: queued jobs immediately, running jobs best-effort."""

from __future__ import annotations

import asyncio

from aiogram.methods import AnswerCallbackQuery

from bot.models import JobStatus
from tests.conftest import (
    OWNER,
    USER2,
    run_worker_until_done,
    send_callback,
    send_message,
    sent_texts,
    wait_for,
)
from tests.fakes import ALBUM_URL, HANG_URL, SHIELD_URL, TRACK_URL


async def _item_status(app, job_id: str, index: int = 0):
    items = await app.repo.parent_items(job_id)
    return items[index].status


async def _submit(app, url: str, user: int = OWNER) -> str:
    await send_message(app, user, url)
    parents = await app.repo.user_parents(user, statuses=("queued", "running"))
    assert parents
    return parents[0].id


async def _expand(app, job_id: str):
    await app.worker.run_once()
    return await app.repo.parent_items(job_id)


async def test_cancel_queued_album_via_command(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    await _expand(app, job_id)

    await send_message(app, OWNER, f"/cancel {job_id}")
    assert "cancelled 3 pending item(s)" in sent_texts(app)[-1]

    items = await app.repo.parent_items(job_id)
    assert all(i.status == JobStatus.CANCELLED for i in items)
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.CANCELLED

    # The worker no longer picks anything up for this job.
    assert not await app.worker.run_once()


async def test_cancel_queued_job_via_callback_button(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    await _expand(app, job_id)

    await send_callback(app, OWNER, f"cancelp:{job_id}")
    answers = [m for m in app.session.requests if isinstance(m,AnswerCallbackQuery)]
    assert answers and "Cancelled 3 pending item(s)" in (answers[-1].text or "")
    items = await app.repo.parent_items(job_id)
    assert all(i.status == JobStatus.CANCELLED for i in items)


async def test_repeated_cancel_press_is_idempotent(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    await _expand(app, job_id)

    await send_callback(app, OWNER, f"cancelp:{job_id}")
    await send_callback(app, OWNER, f"cancelp:{job_id}")  # double press

    answers = [m for m in app.session.requests if isinstance(m, AnswerCallbackQuery)]
    assert answers and "Already finished" in (answers[-1].text or "")
    items = await app.repo.parent_items(job_id)
    assert all(i.status == JobStatus.CANCELLED for i in items)
    # No duplicate aggregate side effects: queue view still empty.
    assert await app.service.queue_rows(OWNER) == []


async def test_cancel_single_queued_item_leaves_siblings(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    items = await _expand(app, job_id)
    second = items[1]

    await send_message(app, OWNER, f"/cancel {second.id}")

    statuses = [i.status for i in await app.repo.parent_items(job_id)]
    assert statuses.count(JobStatus.CANCELLED) == 1
    assert statuses.count(JobStatus.QUEUED) == 2

    await run_worker_until_done(app)
    assert len(app.delivery.documents) == 2
    counts = await app.repo.item_counts(job_id)
    assert counts.completed == 2 and counts.cancelled == 1
    assert any("2 delivered, 0 failed, 1 cancelled" in t for t in app.delivery.texts_text)


async def test_cancel_pending_parent_before_expansion(app) -> None:
    job_id = await _submit(app, ALBUM_URL)  # not expanded yet
    await send_message(app, OWNER, f"/cancel {job_id}")
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.CANCELLED
    # The worker must not expand a cancelled request.
    assert not await app.worker.run_once()
    assert app.fake.resolve_calls() == []


async def test_cancel_running_item_is_best_effort_and_cleans_up(app) -> None:
    job_id = await _submit(app, HANG_URL)
    await _expand(app, job_id)

    loop_task = asyncio.create_task(app.worker.run_forever())
    await app.fake.hang_started.wait()
    assert await _item_status(app, job_id) == JobStatus.RUNNING

    await send_message(app, OWNER, f"/cancel {job_id}")
    assert "best-effort" in sent_texts(app)[-1]

    async def is_cancelled():
        return await _item_status(app, job_id) == JobStatus.CANCELLED

    await wait_for(is_cancelled)
    await app.worker.stop(0.1)
    await asyncio.wait_for(loop_task, timeout=5)

    item = (await app.repo.parent_items(job_id))[0]
    assert item.status == JobStatus.CANCELLED
    assert item.error_category == "cancelled"
    assert any("best effort" in t for t in app.delivery.texts_text)
    # The partially-downloaded temp file was removed.
    assert app.fake.temp_files() == []


async def test_unstoppable_download_finishes_normally_after_cancel_request(app) -> None:
    """If the underlying provider call cannot be interrupted, the item is
    reported honestly as completed, never as cancelled-while-running."""
    job_id = await _submit(app, SHIELD_URL)
    await _expand(app, job_id)

    loop_task = asyncio.create_task(app.worker.run_forever())

    async def is_running():
        return await _item_status(app, job_id) == JobStatus.RUNNING

    await wait_for(is_running)

    await send_message(app, OWNER, f"/cancel {job_id}")
    reply = sent_texts(app)[-1]
    assert "best-effort" in reply
    assert "finishes normally" in reply

    async def is_completed():
        return await _item_status(app, job_id) == JobStatus.COMPLETED

    await wait_for(is_completed, timeout=5)
    await app.worker.stop(0.1)
    await asyncio.wait_for(loop_task, timeout=5)

    item = (await app.repo.parent_items(job_id))[0]
    assert item.status == JobStatus.COMPLETED  # honest: it could not be stopped
    assert len(app.delivery.documents) == 1


async def test_cancel_other_users_job_as_non_owner_is_not_found(app) -> None:
    job_id = await _submit(app, ALBUM_URL, user=USER2)
    await send_message(app, OWNER, f"/cancel {job_id}")  # OWNER owns everything: allowed
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.status == JobStatus.CANCELLED

    # Reverse: USER2 cannot touch OWNER's job.
    owner_job = await _submit(app, TRACK_URL, user=OWNER)
    await send_message(app, USER2, f"/cancel {owner_job}")
    assert "not found" in sent_texts(app)[-1].lower()
    parent = await app.repo.get_parent(owner_job)
    assert parent is not None and parent.status == JobStatus.QUEUED
