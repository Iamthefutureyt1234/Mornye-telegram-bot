"""Single-writer status-card editor.

One card per parent job, edited in place on material changes only.
Handlers and the worker never edit directly; they request a render here.
The editor re-reads fresh DB state at render time, dedupes identical
text+markup, coalesces bursts (min interval 5s private / 15s group),
lets terminal renders through immediately, and never lets a card
failure break a download.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable

from bot import ui
from bot.delivery import DeliveryError
from bot.models import JobStatus
from bot.repo import Repository

logger = logging.getLogger(__name__)


class CardEditor:
    def __init__(self, repo: Repository, delivery, *, clock: Callable[[], float] = time.monotonic):
        self._repo = repo
        self._delivery = delivery
        self._clock = clock
        self.phases: dict[str, dict] = {}  # parent_id -> {stage, current_title, category}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, tuple[float, str]] = {}
        self._timers: dict[str, asyncio.Task] = {}
        self._dead: set[str] = set()
        self._quiet_until: dict[str, float] = {}

    def set_phase(self, parent_id: str, stage: str, **kw) -> None:
        self.phases[parent_id] = {"stage": stage, **kw}

    async def request_render(self, parent_id: str, *, terminal: bool = False) -> None:
        if parent_id in self._dead and not terminal:
            return
        now = self._clock()
        if not terminal and now < self._quiet_until.get(parent_id, 0):
            self._schedule(parent_id, self._quiet_until[parent_id] - now)
            return
        last_at, _ = self._last.get(parent_id, (0.0, ""))
        parent = await self._repo.get_parent(parent_id)
        interval = 15.0 if parent and parent.chat_id < 0 else 5.0
        if not terminal and last_at and now - last_at < interval:
            self._schedule(parent_id, interval - (now - last_at))
            return
        await self._render(parent_id, terminal=terminal)

    def _schedule(self, parent_id: str, delay: float) -> None:
        if parent_id in self._timers and not self._timers[parent_id].done():
            return

        async def later():
            try:
                await asyncio.sleep(max(0.0, delay))
                await self._render(parent_id, terminal=False)
            except asyncio.CancelledError:
                pass

        self._timers[parent_id] = asyncio.create_task(later())

    async def _render(self, parent_id: str, *, terminal: bool) -> None:
        lock = self._locks.setdefault(parent_id, asyncio.Lock())
        async with lock:
            parent = await self._repo.get_parent(parent_id)
            if parent is None:
                return
            counts = await self._repo.item_counts(parent_id)
            phase = self.phases.get(parent_id, {})
            stage = phase.get("stage")
            if parent.status in JobStatus.terminal():
                stage = {
                    JobStatus.COMPLETED: "done",
                    JobStatus.FAILED: "failed",
                    JobStatus.CANCELLED: "cancelled",
                    JobStatus.INTERRUPTED: "interrupted",
                }[parent.status]
            elif stage is None:
                stage = "queued" if parent.status == JobStatus.QUEUED else "downloading"
            if parent.cancel_requested and stage not in ("done", "failed", "cancelled", "interrupted"):
                stage = "cancelling"
            category = phase.get("category") or parent.error_category
            if stage == "failed" and counts.total > 1:
                # Album aggregate: counts lead, card shows summary state.
                text = ui.aggregate_done_text(
                    ui.QueueRow(parent=parent, counts=counts),
                    await self._repo.failed_item_titles(parent_id),
                )
                markup = None
            else:
                text = ui.card_text(
                    stage,
                    title=parent.title,
                    performer=phase.get("performer", ""),
                    kind=parent.request_type,
                    finished=counts.finished,
                    total=counts.total,
                    current_title=phase.get("current_title", ""),
                    category=category,
                )
                markup = None if terminal or stage in ("done", "failed", "cancelled", "interrupted", "cancelling") else ui.card_keyboard(stage, parent_id, counts.total)
            digest = hashlib.sha256((text + repr(markup)).encode()).hexdigest()
            if self._last.get(parent_id, (0, ""))[1] == digest:
                return
            try:
                if parent.status_message_id is None:
                    if parent.status in JobStatus.terminal() and not terminal:
                        return
                    msg_id = await self._delivery.send_text(parent.chat_id, text, reply_markup=markup)
                    await self._repo.set_parent_card(parent_id, msg_id)
                else:
                    await self._delivery.edit_text(parent.chat_id, parent.status_message_id, text, reply_markup=markup)
                self._last[parent_id] = (self._clock(), digest)
            except DeliveryError as exc:
                if exc.not_modified:
                    self._last[parent_id] = (self._clock(), digest)
                elif exc.retry_after:
                    self._quiet_until[parent_id] = self._clock() + min(exc.retry_after, 120)
                    logger.warning("card edit flood for %s, quiet %.0fs", parent_id, exc.retry_after)
                elif exc.permanent:
                    self._dead.add(parent_id)
                    logger.warning("card dead for %s: %s", parent_id, exc.detail)
                else:
                    logger.warning("card edit failed for %s: %s", parent_id, exc.detail)
            except Exception:
                logger.exception("card render crashed for %s", parent_id)

    async def drain(self) -> None:
        for task in list(self._timers.values()):
            task.cancel()
        if self._timers:
            await asyncio.gather(*self._timers.values(), return_exceptions=True)
        self._timers.clear()
