"""Job lifecycle service: the API Telegram handlers are allowed to call.

Handlers never touch the repository, adapter or worker directly.  This keeps
authorization, ownership and limit enforcement in one auditable place.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from bot.config import AppConfig
from bot.models import ParentJob, QueueRow
from bot.mornye import LinkCheck, MornyeAdapter
from bot.repo import Repository
from bot.ui import extract_urls

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    job_id: str | None = None
    kind: str = "link"
    reason: str | None = None  # multiple | unsupported | limit_user | limit_global | no_url
    active: int = 0
    limit: int = 0


@dataclass(frozen=True)
class CancelOutcome:
    status: str  # cancelled | cancel_requested | not_found | not_cancellable
    job_id: str = ""
    cancelled_queued: int = 0
    flagged_running: int = 0
    detail: str = ""
    title: str = ""


class JobService:
    def __init__(
        self,
        repo: Repository,
        adapter: MornyeAdapter,
        cfg: AppConfig,
    ) -> None:
        self._repo = repo
        self._adapter = adapter
        self._cfg = cfg
        self._worker = None  # bound later to avoid a circular dependency

    def bind_worker(self, worker) -> None:
        """Give the service a cancel hook into the running worker item."""
        self._worker = worker

    # ------------------------------------------------------------------
    # link submission
    # ------------------------------------------------------------------

    async def submit(self, user_id: int, chat_id: int, text: str, *, defer_wake: bool = False) -> SubmitResult:
        urls = extract_urls(text)
        if not urls:
            return SubmitResult(ok=False, reason="no_url")
        if len(urls) > 1:
            return SubmitResult(ok=False, reason="multiple")

        url = urls[0]
        check: LinkCheck = self._adapter.check_link(url)
        if not check.supported:
            return SubmitResult(ok=False, reason="unsupported")

        active = await self._repo.active_parent_count(user_id)
        if active >= self._cfg.max_active_parent_jobs_per_user:
            return SubmitResult(
                ok=False,
                reason="limit_user",
                active=active,
                limit=self._cfg.max_active_parent_jobs_per_user,
            )
        queued_items = await self._repo.queued_item_count()
        if queued_items >= self._cfg.max_queued_items_global:
            return SubmitResult(
                ok=False, reason="limit_global", limit=self._cfg.max_queued_items_global
            )

        parent = await self._repo.create_parent(user_id, chat_id, url)
        logger.info(
            "job %s accepted from user %s (%s)", parent.id, user_id, check.kind
        )
        if self._worker is not None and not defer_wake:
            self._worker.wake()
        return SubmitResult(ok=True, job_id=parent.id, kind=check.kind or "link")

    # ------------------------------------------------------------------
    # views
    # ------------------------------------------------------------------

    async def queue_rows(self, user_id: int) -> list[QueueRow]:
        parents = await self._repo.user_parents(
            user_id, statuses=("queued", "running"), limit=20
        )
        rows = []
        for parent in parents:
            counts = await self._repo.item_counts(parent.id)
            rows.append(QueueRow(parent=parent, counts=counts))
        return rows

    async def history_rows(self, user_id: int, limit: int = 10) -> list[QueueRow]:
        parents = await self._repo.user_parents(user_id, limit=limit)
        rows = []
        for parent in parents:
            counts = await self._repo.item_counts(parent.id)
            rows.append(QueueRow(parent=parent, counts=counts))
        return rows

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------

    async def settings(self, user_id: int) -> tuple[dict[str, str], tuple[str, ...]]:
        qualities = self._adapter.supported_qualities()
        prefs: dict[str, str] = {}
        for key in ("quality",):
            value = await self._repo.get_pref(user_id, key)
            prefs[key] = value or "LOSSLESS"
        return prefs, qualities

    async def set_quality(self, user_id: int, value: str) -> bool:
        """Set the quality preference; only verified Mornye tiers are accepted."""
        if value not in self._adapter.supported_qualities():
            return False
        await self._repo.set_pref(user_id, "quality", value)
        logger.info("user %s set quality=%s", user_id, value)
        return True

    def link_labels(self) -> tuple[str, ...]:
        return self._adapter.supported_link_labels()

    def metadata_ready(self) -> bool:
        return self._adapter.metadata_ready()

    # ------------------------------------------------------------------
    # cancellation
    # ------------------------------------------------------------------

    async def cancel(self, user_id: int, job_id: str) -> CancelOutcome:
        """Cancel a parent request or a single item job owned by the caller.

        The owner may cancel any job; other users only their own.  Unknown or
        foreign ids are reported as 'not found' without disclosing anything.
        """
        parent = await self._repo.get_parent(job_id)
        if parent is not None:
            if parent.user_id != user_id and not self._cfg.is_owner(user_id):
                return CancelOutcome(status="not_found", job_id=job_id)
            result = await self._repo.request_cancel_parent(job_id)
            if result.outcome == "cancel_requested" and self._worker is not None:
                self._worker.request_cancel_running(parent_id=job_id)
            await self._repo.refresh_parent_status(job_id)
            return CancelOutcome(
                status=result.outcome,
                job_id=job_id,
                cancelled_queued=result.cancelled_queued,
                flagged_running=result.flagged_running,
                title=parent.title,
            )

        item = await self._repo.get_item(job_id)
        if item is not None:
            parent = await self._repo.get_parent(item.parent_id)
            if parent is None or (
                parent.user_id != user_id and not self._cfg.is_owner(user_id)
            ):
                return CancelOutcome(status="not_found", job_id=job_id)
            outcome = await self._repo.request_cancel_item(job_id)
            if outcome == "cancel_requested" and self._worker is not None:
                self._worker.request_cancel_running(item_id=job_id)
            await self._repo.refresh_parent_status(item.parent_id)
            return CancelOutcome(status=outcome, job_id=job_id, title=item.title)

        return CancelOutcome(status="not_found", job_id=job_id)


    # ------------------------------------------------------------------
    # status card + retry
    # ------------------------------------------------------------------

    async def parent_info(self, parent_id: str) -> ParentJob | None:
        """Parent row for callback owner/chat verification (handler-side)."""
        return await self._repo.get_parent(parent_id)

    async def attach_card(self, job_id: str, message_id: int) -> None:
        await self._repo.set_parent_card(job_id, message_id)

    def wake_worker(self) -> None:
        if self._worker is not None:
            self._worker.wake()

    async def retry(self, user_id: int, parent_id: str) -> str:
        """Retry only failed/interrupted items; ownership like cancel().

        Returns retried | not_found | not_retryable | limit_user | limit_global.
        """
        parent = await self._repo.get_parent(parent_id)
        if parent is None or (parent.user_id != user_id and not self._cfg.is_owner(user_id)):
            return "not_found"
        active = await self._repo.active_parent_count(parent.user_id)
        if active >= self._cfg.max_active_parent_jobs_per_user:
            return "limit_user"
        if await self._repo.queued_item_count() >= self._cfg.max_queued_items_global:
            return "limit_global"
        result = await self._repo.retry_parent(parent_id)
        if result == "retried":
            self.wake_worker()
        return result
