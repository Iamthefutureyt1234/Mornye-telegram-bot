"""Persistence across restart: prefs, history, interrupted running work,
queued work that stays eligible, and no automatic duplicate downloads."""

from __future__ import annotations

import asyncio

from bot.models import JobStatus
from tests.conftest import OWNER, send_message, wait_for
from tests.fakes import HANG_URL, TRACK_URL


async def _submit(app, url: str, user: int = OWNER) -> str:
    await send_message(app, user, url)
    parents = await app.repo.user_parents(user, statuses=("queued", "running"))
    assert parents
    return parents[0].id


async def _reopen(app):
    await app.repo.close()
    from bot.db import open_database
    from bot.repo import Repository

    conn = await open_database(app.cfg.database_path)
    return Repository(conn)


async def test_preferences_persist_across_reopen(app) -> None:
    await app.service.set_quality(OWNER, "HIGH")
    repo = await _reopen(app)
    assert await repo.get_pref(OWNER, "quality") == "HIGH"
    await repo.close()


async def test_history_and_output_metadata_persist(app) -> None:
    job_id = await _submit(app, TRACK_URL)
    for _ in range(10):
        if not await app.worker.run_once():
            break
    repo = await _reopen(app)
    parents = await repo.user_parents(OWNER)
    assert parents and parents[0].status == JobStatus.COMPLETED
    counts = await repo.item_counts(job_id)
    assert counts.completed == 1
    items = await repo.parent_items(job_id)
    assert items[0].output_filename
    await repo.close()


async def test_running_work_becomes_interrupted_and_queued_survives(app) -> None:
    hang_job = await _submit(app, HANG_URL)
    await app.worker.run_once()  # expansion
    good_job = await _submit(app, TRACK_URL)  # stays queued behind the hang

    # Start the worker loop; wait until the hang item is genuinely running.
    asyncio.create_task(app.worker.run_forever())
    await app.fake.hang_started.wait()
    assert (await app.repo.parent_items(hang_job))[0].status == JobStatus.RUNNING

    # Simulate a hard process death mid-download: simply abandon everything
    # (the loop stays parked on the hanging download, nothing marks the row
    # terminal - exactly like a SIGKILLed process) and reopen the database.
    repo = await _reopen(app)

    # Startup recovery: running -> interrupted, queued stays queued.
    parents_marked, items_marked = await repo.startup_recover()
    assert parents_marked == 1
    assert items_marked == 1

    hang_parent = await repo.get_parent(hang_job)
    assert hang_parent is not None and hang_parent.status == JobStatus.INTERRUPTED
    hang_items = await repo.parent_items(hang_job)
    assert hang_items[0].status == JobStatus.INTERRUPTED
    assert hang_items[0].error_category == "interrupted"

    good_parent = await repo.get_parent(good_job)
    assert good_parent is not None and good_parent.status == JobStatus.QUEUED

    # History reports the interruption instead of hiding it.
    assert any(p.status == JobStatus.INTERRUPTED for p in await repo.user_parents(OWNER))

    # After restart the queued item is still processed...
    from bot.service import JobService
    from bot.worker import Worker
    from tests.conftest import FakeDelivery

    delivery = FakeDelivery()
    worker = Worker(repo, app.fake, delivery, app.cfg)
    service = JobService(repo, app.fake, app.cfg)
    service.bind_worker(worker)
    for _ in range(10):
        if not await worker.run_once():
            break

    good_items = await repo.parent_items(good_job)
    assert good_items[0].status == JobStatus.COMPLETED
    # ...and the interrupted download was NOT silently repeated.
    downloads = app.fake.download_calls()
    assert downloads.count(HANG_URL) == 1
    assert downloads.count(TRACK_URL) == 1
    await repo.close()


async def test_graceful_shutdown_interrupts_active_item(app) -> None:
    await _submit(app, HANG_URL)
    await app.worker.run_once()  # expansion

    loop_task = asyncio.create_task(app.worker.run_forever())
    await app.fake.hang_started.wait()
    await wait_for(lambda: app.worker._current_task is not None)

    await app.worker.stop(grace_s=0.1)
    await asyncio.wait_for(loop_task, timeout=5)

    parents = await app.repo.user_parents(OWNER)
    items = await app.repo.parent_items(parents[0].id)
    assert items[0].status == JobStatus.INTERRUPTED
    assert items[0].error_category == "interrupted"
    assert parents[0].status == JobStatus.INTERRUPTED
    assert any("interrupted" in t for t in app.delivery.texts_text)
    assert app.fake.temp_files() == []
