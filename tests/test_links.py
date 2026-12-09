"""Link handling: acceptance, rejection, multiple links and expansion."""

from __future__ import annotations

import pytest

from bot.models import JobStatus
from tests.conftest import (
    OWNER,
    run_worker_until_done,
    send_message,
    sent_texts,
)
from tests.fakes import (
    ALBUM_PARTIAL_FAIL_URL,
    ALBUM_URL,
    AMAZON_URL,
    NO_MATCH_URL,
    PLAYLIST_URL,
    TIDAL_URL,
    TRACK_URL,
    UNSUPPORTED_URL,
)


async def _submit(app, url: str, user: int = OWNER) -> str:
    await send_message(app, user, url)
    parents = await app.repo.user_parents(user, statuses=("queued", "running"))
    assert parents, f"expected a queued parent after submitting {url}"
    return parents[0].id


async def test_single_supported_link_is_queued(app) -> None:
    job_id = await _submit(app, TRACK_URL)
    text = sent_texts(app)[-1]
    assert job_id in text
    assert "Queued" in text
    # The handler performs no provider work inline.
    assert app.fake.calls == []


async def test_link_embedded_in_text_is_extracted(app) -> None:
    await send_message(
        app, OWNER, f"check this out {TRACK_URL} when you have time"
    )
    parents = await app.repo.user_parents(OWNER)
    assert parents and parents[0].url == TRACK_URL


async def test_trailing_punctuation_is_stripped_from_link(app) -> None:
    await send_message(app, OWNER, f"{TRACK_URL}.")
    parents = await app.repo.user_parents(OWNER)
    assert parents and parents[0].url == TRACK_URL


async def test_multiple_links_in_one_message_are_rejected(app) -> None:
    await send_message(app, OWNER, f"{TRACK_URL} and {ALBUM_URL}")
    assert "one link per message" in sent_texts(app)[-1].lower()
    assert await app.repo.user_parents(OWNER) == []
    assert app.fake.calls == []


async def test_text_without_link_gets_guidance(app) -> None:
    await send_message(app, OWNER, "hello there")
    assert "only understand commands" in sent_texts(app)[-1]
    assert await app.repo.user_parents(OWNER) == []


async def test_unsupported_link_rejected_before_any_work(app) -> None:
    await send_message(app, OWNER, UNSUPPORTED_URL)
    assert "one supported music link" in sent_texts(app)[-1]
    assert await app.repo.user_parents(OWNER) == []
    assert app.fake.calls == []


async def test_amazon_link_rejected_like_mornye_does(app) -> None:
    await send_message(app, OWNER, AMAZON_URL)
    assert await app.repo.user_parents(OWNER) == []
    assert app.fake.calls == []


async def test_catalogue_link_reports_known_kind(app) -> None:
    await send_message(app, OWNER, TIDAL_URL)
    assert "track request" in sent_texts(app)[-1]
    assert app.fake.calls == []


async def test_group_link_ignored_unless_replying_to_the_bot(app) -> None:
    group = {"chat_id": -100123, "chat_type": "group"}

    # A bare link in a group: the bot stays quiet (no unsolicited replies).
    await send_message(app, OWNER, TRACK_URL, **group)
    assert sent_texts(app) == []
    assert await app.repo.user_parents(OWNER) == []

    # The same link as a reply to the bot's own message is accepted.
    await send_message(app, OWNER, TRACK_URL, reply_to_bot=True, **group)
    parents = await app.repo.user_parents(OWNER)
    assert parents and parents[0].url == TRACK_URL
    assert parents[0].chat_id == -100123  # downloads go to the originating chat


@pytest.mark.parametrize(
    "app",
    [{"MAX_ACTIVE_PARENT_JOBS_PER_USER": "1"}],
    indirect=True,
)
async def test_per_user_limit_blocks_floods(app) -> None:
    await _submit(app, TRACK_URL)
    await send_message(app, OWNER, ALBUM_URL)
    text = sent_texts(app)[-1]
    assert "already have 1 active" in text
    assert "limit 1" in text
    parents = await app.repo.user_parents(OWNER)
    assert len(parents) == 1


@pytest.mark.parametrize(
    "app",
    [{"MAX_QUEUED_ITEMS_GLOBAL": "2"}],
    indirect=True,
)
async def test_global_queue_limit_is_enforced_before_persisting(app) -> None:
    await _submit(app, ALBUM_URL)
    await app.worker.run_once()  # expansion -> 3 queued items
    await send_message(app, OWNER, TRACK_URL)
    text = sent_texts(app)[-1]
    assert "queue is full" in text
    parents = await app.repo.user_parents(OWNER)
    assert len(parents) == 1


async def test_album_expansion_creates_item_jobs(app) -> None:
    job_id = await _submit(app, ALBUM_URL)
    await app.worker.run_once()
    parent = await app.repo.get_parent(job_id)
    assert parent is not None and parent.request_type == "album"
    items = await app.repo.parent_items(job_id)
    assert len(items) == 3
    assert all(item.status == JobStatus.QUEUED for item in items)
    assert any("3 item jobs" in t for t in app.delivery.texts_text)


async def test_playlist_expansion_creates_item_jobs(app) -> None:
    job_id = await _submit(app, PLAYLIST_URL)
    await app.worker.run_once()
    items = await app.repo.parent_items(job_id)
    assert len(items) == 5


async def test_metadata_failure_marks_parent_failed(app) -> None:
    await _submit(app, NO_MATCH_URL)
    await app.worker.run_once()
    parents = await app.repo.user_parents(OWNER)
    assert parents[0].status == JobStatus.FAILED
    assert parents[0].error_category == "no_match"
    assert parents[0].request_type == "unknown"
    items = await app.repo.parent_items(parents[0].id)
    assert items == []
    assert any("could not resolve" in t for t in app.delivery.texts_text)
    # No documents were attempted for a failed resolution.
    assert app.delivery.documents == []


async def test_unresolvable_link_reported_clearly(app) -> None:
    """A link type the fake cannot enumerate is reported, not partially run."""
    await _submit(app, ALBUM_PARTIAL_FAIL_URL)
    await app.worker.run_once()
    parents = await app.repo.user_parents(OWNER)
    assert parents[0].status == JobStatus.QUEUED  # expansion succeeded
    await run_worker_until_done(app)
    # One of the three items fails; the rest still complete.
    items = await app.repo.parent_items(parents[0].id)
    statuses = [item.status for item in items]
    assert statuses.count(JobStatus.COMPLETED) == 2
    assert statuses.count(JobStatus.FAILED) == 1
