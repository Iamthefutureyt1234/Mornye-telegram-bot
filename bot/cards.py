"""Single-writer status-card editor with per-chat throttling.

One card per parent job, edited in place on material changes only.
Handlers and the worker never edit directly; they request a render here.
The editor re-reads fresh DB state at render time, dedupes identical
text+markup, and coalesces bursts per chat (min interval 5s private /
15s group between edits in the same chat).

Priorities: terminal > stage > percent.  Terminal renders bypass the
coalescing interval but never a Telegram flood (429) quiet period: they
are rescheduled after ``min(retry_after, 120)`` seconds and retried, not
dropped.  Transient edit failures back off exponentially; percent renders
are the lowest priority and may be dropped after a couple of failures.
A card failure never breaks a download.

Real percent: :meth:`CardEditor.set_progress` consumes
:class:`~bot.models.TransferProgress` samples (Mornye broadcaster stats via
the adapter, or upload byte counting via delivery).  Percent is floored,
capped at 99 in flight, monotonic per track (a provider restart resets it
visibly), shown only when a total is known, and edits are quantized to
>=5 percentage-point changes (or >=5 MiB when the total is unknown).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections.abc import Awaitable, Callable

from bot import ui
from bot.delivery import DeliveryError
from bot.models import JobStatus, TransferProgress
from bot.repo import Repository

logger = logging.getLogger(__name__)

PRIORITY_TERMINAL = 0
PRIORITY_STAGE = 1
PRIORITY_PERCENT = 2

_TERMINAL_STAGE = {
    JobStatus.COMPLETED: "done",
    JobStatus.FAILED: "failed",
    JobStatus.CANCELLED: "cancelled",
    JobStatus.INTERRUPTED: "interrupted",
}


class CardEditor:
    def __init__(
        self,
        repo: Repository,
        delivery,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        private_interval: float = 5.0,
        group_interval: float = 15.0,
    ):
        self._repo = repo
        self._delivery = delivery
        self._clock = clock
        self._sleep = sleep
        self._private_interval = private_interval
        self._group_interval = group_interval
        self.phases: dict[str, dict] = {}  # parent_id -> {stage, current_title, ...}
        self._progress: dict[str, dict] = {}
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._last: dict[str, tuple[float, str]] = {}
        self._chat_last_edit: dict[int, float] = {}
        self._chat_quiet_until: dict[int, float] = {}
        self._timers: dict[str, asyncio.Task] = {}
        self._timer_deadline: dict[str, float] = {}
        self._pending: dict[str, tuple[int, bool]] = {}  # parent -> (priority, terminal)
        self._attempts: dict[str, int] = {}
        self._dead: set[str] = set()

    # ------------------------------------------------------------------
    # phase + progress intake
    # ------------------------------------------------------------------

    def set_phase(self, parent_id: str, stage: str, **kw) -> None:
        # A phase set starts a fresh transfer context: percent must not bleed
        # across stages (download -> upload) or across album tracks.
        self._progress.pop(parent_id, None)
        self.phases[parent_id] = {"stage": stage, **kw}

    def forget(self, parent_id: str) -> None:
        """Reset all per-parent state (retry starts a fresh run)."""
        self.phases.pop(parent_id, None)
        self._progress.pop(parent_id, None)
        self._last.pop(parent_id, None)
        self._attempts.pop(parent_id, None)
        self._dead.discard(parent_id)
        self._pending.pop(parent_id, None)
        timer = self._timers.pop(parent_id, None)
        if timer is not None and not timer.done():
            timer.cancel()

    def reset_progress(self, parent_id: str, stage: str, *, restarted: bool = True) -> None:
        """Explicit transfer restart (e.g. upload retry after a 429)."""
        self._progress.pop(parent_id, None)
        phase = self.phases.setdefault(parent_id, {"stage": stage})
        phase["stage"] = stage
        phase["restarted"] = restarted

    def set_progress(
        self,
        parent_id: str,
        sample: TransferProgress,
        *,
        current_title: str = "",
        performer: str = "",
    ) -> bool:
        """Fold one progress sample in; True when an edit is worth asking for
        (>=5pp percent change, >=5 MiB unknown-total change, or a restart)."""
        try:
            progress = float(sample.progress_mb)
            total = float(sample.total_mb or 0.0)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(progress) or progress < 0:
            return False
        if not math.isfinite(total) or total < 0:
            total = 0.0

        phase = self.phases.setdefault(parent_id, {"stage": sample.stage})
        if phase.get("stage") != sample.stage:
            phase["stage"] = sample.stage
            self._progress.pop(parent_id, None)
        if current_title:
            phase["current_title"] = current_title
        if performer:
            phase["performer"] = performer

        state = self._progress.get(parent_id)
        restarted = False
        if state is not None and state["stage"] == sample.stage:
            drop = state["progress_mb"] - progress
            if progress < state["progress_mb"] * 0.5 and drop > 0.5:
                # Provider restarted the transfer from (near) zero: reset
                # monotonicity visibly instead of silently going backwards.
                restarted = True
                state = None
        if state is None:
            state = {
                "stage": sample.stage,
                "progress_mb": progress,
                "total_mb": total,
                "percent": ui.percent_of(progress, total),
                "speed_mbps": sample.speed_mbps,
                "eta_s": sample.eta_s,
                "restarted": restarted or bool(phase.pop("restarted", False)),
                "last_shown_percent": None,
                "last_shown_mb": None,
            }
            self._progress[parent_id] = state
        else:
            # Monotonic per track: jitter / revised totals never move the
            # shown percent or megabytes backwards.
            state["progress_mb"] = max(state["progress_mb"], progress)
            if total > 0:
                state["total_mb"] = total
            percent = ui.percent_of(state["progress_mb"], total)
            if percent is None:
                state["percent"] = None
            elif state["percent"] is None:
                state["percent"] = percent
            else:
                state["percent"] = max(state["percent"], percent)
            state["speed_mbps"] = sample.speed_mbps
            state["eta_s"] = sample.eta_s

        percent = state["percent"]
        if restarted or state["restarted"]:
            state["last_shown_percent"] = percent
            state["last_shown_mb"] = state["progress_mb"]
            return True
        if percent is not None:
            last = state["last_shown_percent"]
            if last is None or percent - last >= 5:
                state["last_shown_percent"] = percent
                state["last_shown_mb"] = state["progress_mb"]
                return True
            return False
        last_mb = state["last_shown_mb"]
        if state["progress_mb"] > 0 and (last_mb is None or state["progress_mb"] - last_mb >= 5):
            state["last_shown_mb"] = state["progress_mb"]
            return True
        return False

    # ------------------------------------------------------------------
    # render requests (throttle / coalesce)
    # ------------------------------------------------------------------

    async def request_render(
        self,
        parent_id: str,
        *,
        terminal: bool = False,
        priority: int | None = None,
    ) -> str:
        """Ask for a card render.  Returns edited|sent|deduped|deferred|
        dead|failed|missing.  Deferred renders are coalesced and happen
        later via a timer; terminal renders bypass the interval but not a
        flood quiet period."""
        if priority is None:
            priority = PRIORITY_TERMINAL if terminal else PRIORITY_STAGE
        parent = await self._repo.get_parent(parent_id)
        if parent is None:
            return "missing"
        if parent.status in JobStatus.terminal():
            terminal = True
            priority = PRIORITY_TERMINAL
        if parent_id in self._dead and not terminal:
            return "dead"
        now = self._clock()
        quiet_until = self._chat_quiet_until.get(parent.chat_id, 0.0)
        if now < quiet_until:
            self._schedule(parent_id, quiet_until - now, priority, terminal)
            return "deferred"
        if not terminal:
            wait = self._throttle_wait(parent_id, parent.chat_id, now)
            if wait > 0:
                self._schedule(parent_id, wait, priority, terminal)
                return "deferred"
        return await self._render(parent_id, terminal=terminal, priority=priority)

    def _throttle_wait(self, parent_id: str, chat_id: int, now: float) -> float:
        """Seconds until a non-terminal render may edit in this chat (0 = now).

        Per-parent and per-chat last-edit times both count, so two cards in
        one chat share the interval."""
        interval = self._group_interval if chat_id < 0 else self._private_interval
        last = max(
            self._last.get(parent_id, (0.0, ""))[0],
            self._chat_last_edit.get(chat_id, 0.0),
        )
        if last and now - last < interval:
            return interval - (now - last)
        return 0.0

    def _schedule(self, parent_id: str, delay: float, priority: int, terminal: bool) -> None:
        pending = self._pending.get(parent_id)
        if pending is not None:
            priority = min(priority, pending[0])
            terminal = terminal or pending[1]
        self._pending[parent_id] = (priority, terminal)
        deadline = self._clock() + max(0.0, delay)
        existing = self._timers.get(parent_id)
        if existing is not None and not existing.done():
            if self._timer_deadline.get(parent_id, deadline) <= deadline:
                return  # an earlier (or equal) wake-up is already coming
            existing.cancel()

        async def later() -> None:
            try:
                await self._sleep(max(0.0, delay))
            except asyncio.CancelledError:
                return
            self._timers.pop(parent_id, None)
            self._timer_deadline.pop(parent_id, None)
            pending_priority, pending_terminal = self._pending.pop(
                parent_id, (PRIORITY_STAGE, False)
            )
            try:
                await self.request_render(
                    parent_id, terminal=pending_terminal, priority=pending_priority
                )
            except Exception:
                logger.exception("scheduled card render crashed for %s", parent_id)

        self._timer_deadline[parent_id] = deadline
        self._timers[parent_id] = asyncio.create_task(later())

    async def _render(self, parent_id: str, *, terminal: bool, priority: int) -> str:
        parent = await self._repo.get_parent(parent_id)
        if parent is None:
            return "missing"
        lock = self._chat_locks.setdefault(parent.chat_id, asyncio.Lock())
        async with lock:
            parent = await self._repo.get_parent(parent_id)
            if parent is None:
                return "missing"
            # Re-check flood quiet inside the per-chat lock: another card in
            # this chat may have hit a 429 while we waited.
            now = self._clock()
            quiet_until = self._chat_quiet_until.get(parent.chat_id, 0.0)
            if now < quiet_until:
                self._schedule(parent_id, quiet_until - now, priority, terminal)
                return "deferred"
            if parent_id in self._dead:
                return "dead"
            # ``terminal=True`` from a caller is only a throttle bypass (the
            # retry handler uses it to flip a re-queued card immediately);
            # the parent's own status decides terminal rendering.
            parent_terminal = parent.status in JobStatus.terminal()
            if parent_terminal:
                terminal = True
            if not terminal:
                # Re-check the per-chat interval inside the lock: concurrent
                # renders in one chat all pass the request-time check before
                # any of them edits, so without this they would each edit
                # back-to-back inside the interval.
                wait = self._throttle_wait(parent_id, parent.chat_id, now)
                if wait > 0:
                    self._schedule(parent_id, wait, priority, terminal)
                    return "deferred"
            counts = await self._repo.item_counts(parent_id)
            phase = self.phases.get(parent_id, {})
            stage = phase.get("stage")
            if parent_terminal:
                stage = _TERMINAL_STAGE[parent.status]
            elif stage is None or stage in _TERMINAL_STAGE.values():
                # A stale terminal phase must not outlive a re-queued parent.
                stage = "queued" if parent.status == JobStatus.QUEUED else "downloading"
            if parent.cancel_requested and stage not in _TERMINAL_STAGE.values():
                stage = "cancelling"
            category = phase.get("category") or parent.error_category
            if parent_terminal and counts.total > 1:
                # Album summary replaces the progress card in place.
                text = ui.aggregate_done_text(
                    ui.QueueRow(parent=parent, counts=counts),
                    await self._repo.failed_item_titles(parent_id),
                )
                markup = ui.card_keyboard(
                    stage, parent_id, counts.total,
                    category=category, owner_id=parent.user_id, chat_id=parent.chat_id,
                )
            else:
                progress = self._progress.get(parent_id, {})
                show_progress = stage in ("downloading", "uploading") and progress.get("stage") == stage
                text = ui.card_text(
                    stage,
                    title=parent.title,
                    performer=phase.get("performer", ""),
                    kind=parent.request_type,
                    finished=counts.finished,
                    total=counts.total,
                    current_title=phase.get("current_title", ""),
                    category=category,
                    detail=phase.get("detail", ""),
                    percent=progress.get("percent") if show_progress else None,
                    progress_mb=progress.get("progress_mb") if show_progress else None,
                    total_mb=progress.get("total_mb") if show_progress else None,
                    speed_mbps=progress.get("speed_mbps") if show_progress else None,
                    eta_s=progress.get("eta_s") if show_progress else None,
                    restarted=bool(progress.get("restarted")) if show_progress else False,
                )
                markup = ui.card_keyboard(
                    stage, parent_id, counts.total,
                    category=category, owner_id=parent.user_id, chat_id=parent.chat_id,
                )
            digest = hashlib.sha256(
                (text + (markup.model_dump_json() if markup else "")).encode()
            ).hexdigest()
            if self._last.get(parent_id, (0.0, ""))[1] == digest:
                return "deduped"
            try:
                if parent.status_message_id is None:
                    msg_id = await self._delivery.send_text(
                        parent.chat_id, text, reply_markup=markup
                    )
                    await self._repo.set_parent_card(parent_id, msg_id)
                    result = "sent"
                else:
                    await self._delivery.edit_text(
                        parent.chat_id, parent.status_message_id, text, reply_markup=markup
                    )
                    result = "edited"
                self._last[parent_id] = (self._clock(), digest)
                self._chat_last_edit[parent.chat_id] = self._clock()
                self._attempts.pop(parent_id, None)
                if terminal:
                    # A terminal render supersedes any coalesced timer.
                    self._pending.pop(parent_id, None)
                    timer = self._timers.pop(parent_id, None)
                    if timer is not None and not timer.done():
                        timer.cancel()
                progress_state = self._progress.get(parent_id)
                if progress_state is not None:
                    progress_state["restarted"] = False
                return result
            except DeliveryError as exc:
                if exc.not_modified:
                    self._last[parent_id] = (self._clock(), digest)
                    self._chat_last_edit[parent.chat_id] = self._clock()
                    return "deduped"
                if exc.kind == "flood" or exc.retry_after:
                    wait = min(float(exc.retry_after or 5.0), 120.0)
                    self._chat_quiet_until[parent.chat_id] = self._clock() + wait
                    logger.warning(
                        "card edit flood in chat %s, quiet %.0fs (retry_after=%s)",
                        parent.chat_id, wait, exc.retry_after,
                    )
                    # Reschedule, never drop: terminal/stage renders are owed;
                    # percent renders ride along coalesced (latest state wins).
                    self._schedule(parent_id, wait, priority, terminal)
                    return "deferred"
                if exc.permanent:
                    self._dead.add(parent_id)
                    logger.warning("card dead for %s: %s", parent_id, exc.detail)
                    return "dead"
                # Transient: exponential backoff, bounded.
                attempts = self._attempts.get(parent_id, 0) + 1
                self._attempts[parent_id] = attempts
                limit = 2 if priority >= PRIORITY_PERCENT else 5
                if attempts <= limit:
                    backoff = min(2.0**attempts, 60.0)
                    logger.warning(
                        "card edit transient failure for %s (attempt %d), backoff %.0fs",
                        parent_id, attempts, backoff,
                    )
                    self._schedule(parent_id, backoff, priority, terminal)
                    return "deferred"
                logger.warning("card edit giving up for %s: %s", parent_id, exc.detail)
                return "failed"
            except Exception:
                logger.exception("card render crashed for %s", parent_id)
                return "failed"

    async def drain(self) -> None:
        for task in list(self._timers.values()):
            task.cancel()
        if self._timers:
            await asyncio.gather(*self._timers.values(), return_exceptions=True)
        self._timers.clear()
        self._timer_deadline.clear()
        self._pending.clear()
