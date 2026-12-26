"""The single background worker: one item at a time, best-effort cancellation.

Contract highlights:

- Handlers only *enqueue*; all provider/network work happens here, never in
  a Telegram handler.
- Exactly one item is processed at a time (resource control).
- Cancellation of a queued item is immediate; cancellation of the running
  item is best-effort: the asyncio task is cancelled and the item is marked
  ``cancelled`` only after the underlying coroutine actually terminated -
  never while it is still running.  If the provider operation cannot be
  interrupted, the item finishes normally and the queue reply says so.
- Shutdown waits ``grace`` seconds for the running item, then cancels it
  and marks it ``interrupted``.  Nothing is auto-retried after a restart.
- Temporary files are removed on every terminal path (``finally``).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from bot import ui
from bot.config import AppConfig
from bot.delivery import DeliveryError
from bot.cards import PRIORITY_PERCENT
from bot.models import (
    DownloadOutcome,
    ErrorCategory,
    ItemJob,
    JobStatus,
    ParentJob,
    ResolvedItem,
    TransferProgress,
)
from bot.notify import TerminalNotifier
from bot.mornye import AdapterError, ItemDownloadRequest, MornyeAdapter
from bot.repo import Repository

if TYPE_CHECKING:
    from bot.delivery import TelegramDelivery

logger = logging.getLogger(__name__)

#: Bounded document-send attempts; a Telegram 429 is retryable and must
#: never terminal-fail a finished download (exhaustion requeues instead).
MAX_DELIVERY_ATTEMPTS = 4
_DELIVERY_BACKOFF_S = (2.0, 5.0, 10.0)


def purge_temp_dir(path: Path) -> int:
    """Delete leftover files (and empty subdirs) from the temp directory.

    Called at startup (single-instance guarantee: no other process owns
    pending files) and after the worker has stopped on shutdown.
    """
    removed = 0
    if not path.exists():
        return 0
    for child in sorted(path.rglob("*")):
        try:
            if child.is_file():
                child.unlink()
                removed += 1
            elif child.is_dir():
                child.rmdir()
        except OSError:
            logger.warning("could not remove temp entry %s", child, exc_info=True)
    return removed


class Worker:
    def __init__(
        self,
        repo: Repository,
        adapter: MornyeAdapter,
        delivery: TelegramDelivery,
        cfg: AppConfig,
        cards=None,
        sleep=None,
    ) -> None:
        self._repo = repo
        self._adapter = adapter
        self._delivery = delivery
        self._cfg = cfg
        if cards is None:
            from bot.cards import CardEditor
            cards = CardEditor(repo, delivery)
        self.cards = cards
        self._sleep = sleep or asyncio.sleep
        self.notifier = TerminalNotifier(repo, delivery, cards, sleep=self._sleep)
        self._delivery_cooldown_until: dict[str, float] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._stopping = False
        self._current_task: asyncio.Task | None = None
        self._current_item_id: str | None = None
        self._current_parent_id: str | None = None
        self._cancel_reasons: dict[str, str] = {}
        self._loop_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # control
    # ------------------------------------------------------------------

    def wake(self) -> None:
        self._wake.set()

    def request_cancel_running(
        self, item_id: str | None = None, parent_id: str | None = None
    ) -> bool:
        """Best-effort cancel of the in-flight item; True if delivered."""
        task = self._current_task
        if task is None or task.done() or self._current_item_id is None:
            return False
        matches = (item_id is not None and self._current_item_id == item_id) or (
            parent_id is not None and self._current_parent_id == parent_id
        )
        if not matches:
            return False
        self._cancel_reasons[self._current_item_id] = "user"
        task.cancel()
        logger.info("best-effort cancellation requested for running item %s", self._current_item_id)
        return True

    async def stop(self, grace_s: float) -> None:
        """Orderly shutdown: stop intake, finish or interrupt the running item."""
        logger.info("worker stopping (grace %.1fs)", grace_s)
        self._stopping = True
        self._stop.set()
        self._wake.set()
        task = self._current_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=grace_s)
            except TimeoutError:
                if self._current_item_id:
                    self._cancel_reasons[self._current_item_id] = "shutdown"
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            except asyncio.CancelledError:  # pragma: no cover - defensive
                pass
        for bg in list(self._background_tasks):
            bg.cancel()
        await self.cards.drain()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------

    async def run_forever(self) -> None:
        logger.info("worker started (single item at a time)")
        self._loop_task = asyncio.current_task()
        while not self._stop.is_set():
            try:
                did_work = await self.run_once()
            except Exception:
                logger.exception("worker iteration failed")
                did_work = False
                await asyncio.sleep(1.0)
            if did_work:
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            except TimeoutError:
                pass
        logger.info("worker loop exited")

    async def run_once(self) -> bool:
        """Process one unit of work; True if something was done."""
        parent = await self._repo.next_expansion_parent()
        if parent is not None:
            if self._stopping:
                return False
            await self._expand(parent)
            return True
        now = asyncio.get_running_loop().time()
        cooled = tuple(
            pid for pid, until in self._delivery_cooldown_until.items() if until > now
        )
        for pid in [pid for pid, until in self._delivery_cooldown_until.items() if until <= now]:
            del self._delivery_cooldown_until[pid]
        pair = await self._repo.next_queued_item(exclude_parent_ids=cooled)
        if pair is None:
            return False
        if self._stopping:
            return False
        item, parent = pair
        await self._process(item, parent)
        return True

    # ------------------------------------------------------------------
    # phase 1: expansion (link resolution)
    # ------------------------------------------------------------------

    async def _expand(self, parent: ParentJob) -> None:
        started = asyncio.get_running_loop().time()
        logger.info("resolving job %s (%s)", parent.id, parent.request_type)
        self.cards.set_phase(parent.id, "resolving")
        await self.cards.request_render(parent.id)
        try:
            resolution = await self._adapter.resolve(parent.url)
        except AdapterError as exc:
            logger.warning(
                "job %s resolution failed (%s): %s",
                parent.id,
                exc.category.value,
                exc.detail,
            )
            await self._repo.fail_parent(parent.id, exc.category.value, exc.safe_message)
            self.cards.set_phase(parent.id, "failed", category=exc.category.value)
            await self.notifier.notify_parent(parent.id, category=exc.category.value)
            return
        except asyncio.CancelledError:  # pragma: no cover - defensive
            raise
        except Exception:
            logger.exception("job %s resolution crashed", parent.id)
            await self._repo.fail_parent(parent.id, "internal_error", "Resolution crashed.")
            self.cards.set_phase(parent.id, "failed", category="internal_error")
            await self.notifier.notify_parent(parent.id, category="internal_error")
            return

        items = [ResolvedItem(ref=r.ref, title=r.title, performer=r.performer, duration_s=r.duration_s) for r in resolution.items]
        if len(items) > self._cfg.max_tracks_per_parent:
            # Album/playlist cap: nothing is queued, friendly Persian card.
            logger.warning(
                "job %s over track cap: %d > %d", parent.id, len(items),
                self._cfg.max_tracks_per_parent,
            )
            await self._repo.fail_parent(
                parent.id,
                ErrorCategory.TOO_MANY_TRACKS.value,
                f"{len(items)} tracks over cap {self._cfg.max_tracks_per_parent}",
            )
            self.cards.set_phase(parent.id, "failed", category="too_many_tracks")
            await self.notifier.notify_parent(parent.id, category="too_many_tracks")
            return
        stored = await self._repo.set_parent_expansion(
            parent.id, resolution.kind, resolution.title, items
        )
        if not stored:
            # The request was cancelled while the link was being resolved.
            logger.info("job %s was cancelled during resolution; dropping result", parent.id)
            await self.notifier.notify_parent(parent.id)
            return
        elapsed = asyncio.get_running_loop().time() - started
        logger.info(
            "job %s resolved: %s “%s” -> %d item(s) in %.1fs",
            parent.id,
            resolution.kind,
            resolution.title,
            len(items),
            elapsed,
        )
        self.cards.set_phase(parent.id, "downloading")
        await self.cards.request_render(parent.id)
        self.wake()

    # ------------------------------------------------------------------
    # phase 2: item download + delivery
    # ------------------------------------------------------------------

    async def _process(self, item: ItemJob, parent: ParentJob) -> None:
        # A cancel flag set while queued but not yet observed: do it now.
        if item.cancel_requested or parent.cancel_requested:
            await self._repo.request_cancel_item(item.id)
            logger.info("item %s skipped (cancel requested before start)", item.id)
            await self._after_item_safe(parent)
            return
        if not await self._repo.begin_item(item.id):
            return  # cancelled or already picked elsewhere
        task = asyncio.create_task(self._run_item(item, parent))
        self._current_task = task
        self._current_item_id = item.id
        self._current_parent_id = parent.id
        try:
            await task
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if me is not None and me.cancelling() > 0:
                # The worker loop itself was cancelled (hard stop): never
                # swallow that - let the loop task die.
                raise
            # The item task was cancelled (user / graceful shutdown); the
            # item persisted its own terminal status. Continue.
        finally:
            self._current_task = None
            self._current_item_id = None
            self._current_parent_id = None

    async def _run_item(self, item: ItemJob, parent: ParentJob) -> None:
        file_path: str | None = None
        outcome: DownloadOutcome | None = None
        started = asyncio.get_running_loop().time()
        # Everything that appears in the temp dir from here on belongs to
        # this item (single worker, single instance) and is removed on every
        # terminal path - even when the adapter never returned a path.
        known_before = self._temp_snapshot()
        logger.info("item %s (job %s) running: “%s”", item.id, parent.id, item.title)
        self.cards.set_phase(parent.id, "downloading", current_title=item.title, performer=item.performer)
        await self.cards.request_render(parent.id)
        try:
            quality = await self._repo.get_pref(parent.user_id, "quality", "LOSSLESS") or "LOSSLESS"

            def on_download_progress(sample: TransferProgress) -> None:
                if self.cards.set_progress(
                    parent.id, sample,
                    current_title=item.title, performer=item.performer,
                ):
                    self._spawn(
                        self.cards.request_render(parent.id, priority=PRIORITY_PERCENT)
                    )

            outcome = await self._adapter.download(
                ItemDownloadRequest(
                    ref=item.remote_ref,
                    title=item.title,
                    performer=item.performer,
                    quality=quality,
                    on_progress=on_download_progress,
                )
            )
            file_path = outcome.file_path
            if file_path is None:  # pragma: no cover - defensive
                raise AdapterError(
                    ErrorCategory.DOWNLOAD_ERROR, "The download produced no file."
                )

            if (outcome.file_size or 0) > self._cfg.upload_limit_bytes:
                await self._repo.finish_item(
                    item.id,
                    JobStatus.FAILED,
                    error_category=ErrorCategory.FILE_TOO_LARGE.value,
                    error_message=f"File exceeds the Telegram upload limit "
                    f"({self._cfg.telegram_upload_limit_mb} MB).",
                )
                self.cards.set_phase(parent.id, "failed", category="file_too_large")
                await self._after_item(parent, category="file_too_large")
                return

            filename = ui.upload_filename(item, outcome)
            counts = await self._repo.item_counts(parent.id)
            fresh_parent = await self._repo.get_parent(parent.id) or parent
            caption = ui.upload_caption(
                item, quality, outcome, parent=fresh_parent, total_items=counts.total
            )
            self.cards.set_phase(parent.id, "uploading", current_title=item.title, performer=item.performer)
            await self.cards.request_render(parent.id)

            def on_upload_progress(sent_bytes: int, total_bytes: int) -> None:
                sample = TransferProgress(
                    progress_mb=sent_bytes / (1024 * 1024),
                    total_mb=total_bytes / (1024 * 1024),
                    stage="uploading",
                )
                if self.cards.set_progress(
                    parent.id, sample,
                    current_title=item.title, performer=item.performer,
                ):
                    self._spawn(
                        self.cards.request_render(parent.id, priority=PRIORITY_PERCENT)
                    )

            delivery_error: DeliveryError | None = None
            for attempt in range(1, MAX_DELIVERY_ATTEMPTS + 1):
                try:
                    await self._delivery.send_document(
                        parent.chat_id, Path(file_path), filename, caption,
                        on_progress=on_upload_progress,
                    )
                    delivery_error = None
                    break
                except DeliveryError as exc:
                    delivery_error = exc
                    if not exc.retryable or attempt >= MAX_DELIVERY_ATTEMPTS:
                        break
                    # 429/transient: honor retry_after (cap 120s per wait),
                    # then try again.  Never terminal-fail for a flood.
                    wait = (
                        min(float(exc.retry_after or 5.0), 120.0)
                        if exc.kind == "flood" or exc.retry_after
                        else _DELIVERY_BACKOFF_S[min(attempt - 1, len(_DELIVERY_BACKOFF_S) - 1)]
                    )
                    logger.warning(
                        "item %s delivery %s (attempt %d/%d), waiting %.0fs",
                        item.id, exc.kind, attempt, MAX_DELIVERY_ATTEMPTS, wait,
                    )
                    self.cards.reset_progress(parent.id, "uploading", restarted=False)
                    self.cards.phases[parent.id].update(
                        current_title=item.title, performer=item.performer,
                        detail="تلگرام شلوغه؛ یه کم دیگه دوباره می‌فرستمش.",
                    )
                    await self.cards.request_render(parent.id)
                    await self._sleep(wait)
            if delivery_error is not None:
                exc = delivery_error
                if exc.retryable:
                    # Bounded attempts exhausted under flood/transient errors:
                    # requeue with a cooldown instead of terminal-failing.
                    # The file is swept; the item downloads again later.
                    cooldown = min(float(exc.retry_after or 60.0), 120.0)
                    logger.warning(
                        "item %s delivery exhausted (%s); requeueing, cooldown %.0fs",
                        item.id, exc.kind, cooldown,
                    )
                    await self._repo.requeue_item(item.id)
                    self._delivery_cooldown_until[parent.id] = (
                        asyncio.get_running_loop().time() + cooldown
                    )

                    async def wake_after_cooldown(delay: float = cooldown) -> None:
                        await self._sleep(delay)
                        self.wake()

                    self._spawn(wake_after_cooldown())
                    self.cards.set_phase(
                        parent.id, "queued", current_title=item.title,
                        performer=item.performer,
                        detail="تلگرام شلوغه؛ یه کم دیگه دوباره تلاش می‌کنم.",
                    )
                    await self.cards.request_render(parent.id)
                    return
                logger.warning("item %s delivery failed: %s", item.id, exc.detail)
                await self._repo.finish_item(
                    item.id,
                    JobStatus.FAILED,
                    error_category=ErrorCategory.TELEGRAM_DELIVERY_ERROR.value,
                    error_message=exc.safe_message,
                )
                self.cards.set_phase(parent.id, "failed", category="telegram_delivery_error")
                await self._after_item(parent, category="telegram_delivery_error")
                return

            await self._repo.finish_item(
                item.id,
                JobStatus.COMPLETED,
                output_filename=filename,
                output_size=outcome.file_size,
                output_format=outcome.file_format,
            )
            elapsed = asyncio.get_running_loop().time() - started
            logger.info(
                "item %s completed in %.1fs (%d bytes, provider=%s)",
                item.id,
                elapsed,
                outcome.file_size or 0,
                outcome.provider,
            )
            await self._after_item(parent)
        except asyncio.CancelledError:
            reason = self._cancel_reasons.pop(item.id, "user")
            if reason == "shutdown":
                status = JobStatus.INTERRUPTED
                category = ErrorCategory.INTERRUPTED.value
                message = "Stopped by bot shutdown; not retried automatically."
            else:
                status = JobStatus.CANCELLED
                category = ErrorCategory.CANCELLED.value
                message = "Cancelled by user (best-effort stop of the running download)."
            try:
                await self._repo.finish_item(
                    item.id,
                    status,
                    error_category=category,
                    error_message=message,
                )
            except Exception:
                logger.exception("could not persist cancellation of item %s", item.id)
            logger.info("item %s %s (cancel reason: %s)", item.id, status.value, reason)
            self.cards.set_phase(parent.id, status.value, category=category)
            await self._after_item_safe(parent, category=category)
            raise
        except AdapterError as exc:
            logger.warning(
                "item %s failed (%s): %s", item.id, exc.category.value, exc.detail
            )
            await self._repo.finish_item(
                item.id,
                JobStatus.FAILED,
                error_category=exc.category.value,
                error_message=exc.safe_message,
            )
            self.cards.set_phase(parent.id, "failed", category=exc.category.value)
            await self._after_item(parent, category=exc.category.value)
        except Exception:
            logger.exception("item %s crashed", item.id)
            try:
                await self._repo.finish_item(
                    item.id,
                    JobStatus.FAILED,
                    error_category=ErrorCategory.INTERNAL_ERROR.value,
                    error_message="Internal error while processing this item.",
                )
            except Exception:
                logger.exception("could not persist failure of item %s", item.id)
            self.cards.set_phase(parent.id, "failed", category="internal_error")
            await self._after_item_safe(parent, category="internal_error")
        finally:
            if file_path:
                self._remove_file(file_path)
            self._sweep_new_files(known_before)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _temp_snapshot(self) -> frozenset[Path]:
        root = self._cfg.download_temp_dir
        if not root.exists():
            return frozenset()
        try:
            return frozenset(p.resolve() for p in root.rglob("*") if p.is_file())
        except OSError:  # pragma: no cover - defensive
            return frozenset()

    def _sweep_new_files(self, known_before: frozenset[Path]) -> None:
        """Remove every file that appeared since the snapshot; prune subdirs."""
        root = self._cfg.download_temp_dir
        if not root.exists():
            return
        removed = 0
        try:
            for child in sorted(root.rglob("*")):
                try:
                    if child.is_file() and child.resolve() not in known_before:
                        child.unlink()
                        removed += 1
                except OSError:
                    logger.warning("could not remove temp file %s", child, exc_info=True)
            for child in sorted(
                (p for p in root.rglob("*") if p.is_dir()), reverse=True
            ):
                try:
                    child.rmdir()
                except OSError:
                    pass
        except OSError:  # pragma: no cover - defensive
            logger.warning("temp sweep failed", exc_info=True)
        if removed:
            logger.info("swept %d leftover temp file(s)", removed)

    async def _after_item(self, parent: ParentJob, category: str | None = None) -> None:
        """Render the card; on terminal, exactly-once summary via notifier."""
        try:
            status = await self._repo.refresh_parent_status(parent.id)
        except Exception:
            logger.exception("could not refresh parent %s", parent.id)
            return
        if status is None or status not in JobStatus.terminal():
            await self.cards.request_render(parent.id)
            return
        await self.notifier.notify_parent(parent.id, category=category)

    async def _after_item_safe(self, parent: ParentJob, category: str | None = None) -> None:
        try:
            await self._after_item(parent, category=category)
        except Exception:
            logger.exception("post-item handling failed for parent %s", parent.id)

    def _remove_file(self, path: str) -> None:
        try:
            target = Path(path)
            root = self._cfg.download_temp_dir.resolve()
            if target.resolve().is_relative_to(root):
                target.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not remove temp file %s", path, exc_info=True)
