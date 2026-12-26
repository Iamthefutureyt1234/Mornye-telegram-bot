"""Persistence repository: every SQL statement the bot issues lives here.

Transactions: writes run inside ``BEGIN IMMEDIATE`` blocks guarded by an
asyncio lock (the Telegram dispatcher and the worker share one connection),
so a status transition is always atomic and repeated user actions (double
callback presses) are naturally idempotent - the guarded ``UPDATE ...
WHERE status='...'`` returns 0 rows the second time.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import aiosqlite

from bot.models import (
    ItemCounts,
    ItemJob,
    JobStatus,
    ParentJob,
    ResolvedItem,
    new_id,
    now_ts,
)

logger = logging.getLogger(__name__)

_ACTIVE = ("queued", "running")


def _row_to_parent(row: aiosqlite.Row) -> ParentJob:
    return ParentJob(
        id=row["id"],
        user_id=row["telegram_user_id"],
        chat_id=row["chat_id"],
        url=row["url"],
        request_type=row["request_type"],
        title=row["title"],
        status=JobStatus(row["status"]),
        cancel_requested=bool(row["cancel_requested"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        error_category=row["error_category"],
        error_message=row["error_message"],
        status_message_id=row["status_message_id"] if "status_message_id" in row.keys() else None,
        terminal_notified=bool(row["terminal_notified"]) if "terminal_notified" in row.keys() else False,
    )


def _row_to_item(row: aiosqlite.Row) -> ItemJob:
    return ItemJob(
        id=row["id"],
        parent_id=row["parent_id"],
        item_index=row["item_index"],
        remote_ref=row["remote_ref"],
        title=row["title"],
        performer=row["performer"],
        duration_s=row["duration_s"],
        status=JobStatus(row["status"]),
        cancel_requested=bool(row["cancel_requested"]),
        error_category=row["error_category"],
        error_message=row["error_message"],
        output_filename=row["output_filename"],
        output_size=row["output_size"],
        output_format=row["output_format"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class CancelParentResult:
    """Outcome of cancelling a whole parent request."""

    def __init__(
        self,
        outcome: str,
        cancelled_queued: int = 0,
        flagged_running: int = 0,
    ) -> None:
        self.outcome = outcome
        self.cancelled_queued = cancelled_queued
        self.flagged_running = flagged_running


class Repository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        """Close the connection; tolerant of an already-closed connection."""
        try:
            await self._conn.close()
        except Exception:
            logger.debug("connection already closed", exc_info=True)

    # ------------------------------------------------------------------
    # transaction helper
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def _tx(self):
        await self._lock.acquire()
        try:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                await self._conn.execute("ROLLBACK")
                raise
            await self._conn.execute("COMMIT")
        finally:
            self._lock.release()

    async def _fetchone(self, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
        cursor = await self._conn.execute(sql, params)
        return await cursor.fetchone()

    async def _fetchall(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        cursor = await self._conn.execute(sql, params)
        return await cursor.fetchall()

    # ------------------------------------------------------------------
    # parent jobs
    # ------------------------------------------------------------------

    async def create_parent(
        self, user_id: int, chat_id: int, url: str, request_type: str = "unknown"
    ) -> ParentJob:
        job = ParentJob(
            id=new_id(),
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            request_type=request_type,
            title="",
            status=JobStatus.QUEUED,
            cancel_requested=False,
            created_at=now_ts(),
            updated_at=now_ts(),
        )
        async with self._tx():
            await self._conn.execute(
                "INSERT INTO parent_jobs (id, telegram_user_id, chat_id, url,"
                " request_type, title, status, cancel_requested, created_at, updated_at,"
                " terminal_notified)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0)",
                (
                    job.id,
                    job.user_id,
                    job.chat_id,
                    job.url,
                    job.request_type,
                    job.title,
                    job.status.value,
                    job.created_at,
                    job.updated_at,
                ),
            )
        return job

    async def get_parent(self, parent_id: str) -> ParentJob | None:
        row = await self._fetchone("SELECT * FROM parent_jobs WHERE id = ?", (parent_id,))
        return _row_to_parent(row) if row else None

    async def user_parents(
        self,
        user_id: int,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 20,
    ) -> list[ParentJob]:
        if statuses:
            marks = ",".join("?" for _ in statuses)
            rows = await self._fetchall(
                f"SELECT * FROM parent_jobs WHERE telegram_user_id = ?"
                f" AND status IN ({marks}) ORDER BY created_at DESC LIMIT ?",
                (user_id, *statuses, limit),
            )
        else:
            rows = await self._fetchall(
                "SELECT * FROM parent_jobs WHERE telegram_user_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            )
        return [_row_to_parent(r) for r in rows]

    async def active_parent_count(self, user_id: int) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS n FROM parent_jobs WHERE telegram_user_id = ?"
            " AND status IN ('queued', 'running')",
            (user_id,),
        )
        return int(row["n"]) if row else 0

    async def queued_item_count(self) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS n FROM item_jobs WHERE status = 'queued'"
        )
        return int(row["n"]) if row else 0

    async def fail_parent(self, parent_id: str, category: str, message: str) -> bool:
        """Fail a still-active parent at expansion; False if already terminal
        (e.g. cancelled while resolving - never overwrite that)."""
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE parent_jobs SET status = 'failed', error_category = ?,"
                " error_message = ?, updated_at = ? WHERE id = ?"
                " AND status IN ('queued', 'running')",
                (category, (message or "")[:200], now_ts(), parent_id),
            )
            failed = bool(cursor.rowcount)
        if failed:
            logger.warning("parent %s failed at expansion (%s): %s", parent_id, category, message)
        return failed

    async def set_parent_expansion(
        self,
        parent_id: str,
        request_type: str,
        title: str,
        items: list[ResolvedItem],
    ) -> bool:
        """Store resolved items. Returns False if the parent was cancelled
        while the link was being resolved (nothing is inserted then)."""
        ts = now_ts()
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE parent_jobs SET request_type = ?, title = ?, updated_at = ?"
                " WHERE id = ? AND status = 'queued'",
                (request_type, title, ts, parent_id),
            )
            if not cursor.rowcount:
                return False
            for index, item in enumerate(items):
                await self._conn.execute(
                    "INSERT INTO item_jobs (id, parent_id, item_index, remote_ref,"
                    " title, performer, duration_s, status, cancel_requested,"
                    " error_category, error_message, output_filename, output_size,"
                    " output_format, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, NULL, NULL,"
                    " NULL, NULL, NULL, ?, ?)",
                    (
                        new_id(),
                        parent_id,
                        index,
                        item.ref,
                        item.title,
                        item.performer,
                        item.duration_s,
                        ts,
                        ts,
                    ),
                )
        return True

    # ------------------------------------------------------------------
    # item jobs
    # ------------------------------------------------------------------

    async def get_item(self, item_id: str) -> ItemJob | None:
        row = await self._fetchone("SELECT * FROM item_jobs WHERE id = ?", (item_id,))
        return _row_to_item(row) if row else None

    async def parent_items(self, parent_id: str) -> list[ItemJob]:
        rows = await self._fetchall(
            "SELECT * FROM item_jobs WHERE parent_id = ? ORDER BY item_index",
            (parent_id,),
        )
        return [_row_to_item(r) for r in rows]

    async def item_counts(self, parent_id: str) -> ItemCounts:
        rows = await self._fetchall(
            "SELECT status, COUNT(*) AS n FROM item_jobs WHERE parent_id = ?"
            " GROUP BY status",
            (parent_id,),
        )
        by_status = {row["status"]: int(row["n"]) for row in rows}
        return ItemCounts(
            total=sum(by_status.values()),
            queued=by_status.get("queued", 0),
            running=by_status.get("running", 0),
            completed=by_status.get("completed", 0),
            failed=by_status.get("failed", 0),
            cancelled=by_status.get("cancelled", 0),
            interrupted=by_status.get("interrupted", 0),
        )

    async def next_expansion_parent(self) -> ParentJob | None:
        """Oldest queued parent that has no items yet (link not yet resolved)."""
        row = await self._fetchone(
            "SELECT * FROM parent_jobs WHERE status = 'queued' AND NOT EXISTS"
            " (SELECT 1 FROM item_jobs WHERE item_jobs.parent_id = parent_jobs.id)"
            " ORDER BY created_at ASC LIMIT 1"
        )
        return _row_to_parent(row) if row else None

    async def next_queued_item(
        self, exclude_parent_ids: tuple[str, ...] = ()
    ) -> tuple[ItemJob, ParentJob] | None:
        """Oldest queued item job together with its parent.

        ``exclude_parent_ids`` skips parents in a delivery-flood cooldown so
        one throttled chat never blocks everybody else's work.
        """
        exclusion = ""
        params: tuple = ()
        if exclude_parent_ids:
            marks = ",".join("?" for _ in exclude_parent_ids)
            exclusion = f" AND i.parent_id NOT IN ({marks})"
            params = tuple(exclude_parent_ids)
        row = await self._fetchone(
            "SELECT i.* FROM item_jobs i JOIN parent_jobs p ON p.id = i.parent_id"
            f" WHERE i.status = 'queued'{exclusion}"
            " ORDER BY p.created_at ASC, i.item_index ASC LIMIT 1",
            params,
        )
        if not row:
            return None
        item = _row_to_item(row)
        parent = await self.get_parent(item.parent_id)
        if parent is None:  # pragma: no cover - FK guarantees existence
            return None
        return item, parent

    async def begin_item(self, item_id: str) -> bool:
        """Atomically move a queued item to running (and its parent to
        'running'); False if the item is no longer queued."""
        ts = now_ts()
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE item_jobs SET status = 'running', updated_at = ?"
                " WHERE id = ? AND status = 'queued'",
                (ts, item_id),
            )
            if not cursor.rowcount:
                return False
            parent_id_row = await self._fetchone(
                "SELECT parent_id FROM item_jobs WHERE id = ?", (item_id,)
            )
            if parent_id_row is not None:
                await self._conn.execute(
                    "UPDATE parent_jobs SET status = 'running', updated_at = ?"
                    " WHERE id = ? AND status = 'queued'",
                    (ts, parent_id_row["parent_id"]),
                )
            return True

    async def finish_item(
        self,
        item_id: str,
        status: JobStatus,
        *,
        error_category: str | None = None,
        error_message: str | None = None,
        output_filename: str | None = None,
        output_size: int | None = None,
        output_format: str | None = None,
    ) -> bool:
        """Persist a terminal transition from 'running'. Idempotent-safe."""
        message = (error_message or "")[:200]
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE item_jobs SET status = ?, error_category = ?, error_message = ?,"
                " output_filename = ?, output_size = ?, output_format = ?, updated_at = ?"
                " WHERE id = ? AND status = 'running'",
                (
                    status.value,
                    error_category,
                    message,
                    output_filename,
                    output_size,
                    output_format,
                    now_ts(),
                    item_id,
                ),
            )
            return bool(cursor.rowcount)

    # ------------------------------------------------------------------
    # cancellation
    # ------------------------------------------------------------------

    async def request_cancel_item(self, item_id: str) -> str:
        """Cancel one item. Returns 'missing' | 'not_cancellable' | 'cancelled' |
        'cancel_requested' (the latter means: running, flagged best-effort)."""
        async with self._tx():
            row = await self._fetchone(
                "SELECT status FROM item_jobs WHERE id = ?", (item_id,)
            )
            if row is None:
                return "missing"
            status = row["status"]
            if status in {s.value for s in JobStatus.terminal()}:
                return "not_cancellable"
            if status == "running":
                await self._conn.execute(
                    "UPDATE item_jobs SET cancel_requested = 1, updated_at = ?"
                    " WHERE id = ?",
                    (now_ts(), item_id),
                )
                return "cancel_requested"
            if status == "queued":
                await self._conn.execute(
                    "UPDATE item_jobs SET status = 'cancelled', updated_at = ?"
                    " WHERE id = ? AND status = 'queued'",
                    (now_ts(), item_id),
                )
                return "cancelled"
            return "not_cancellable"  # pragma: no cover - defensive

    async def request_cancel_parent(self, parent_id: str) -> CancelParentResult:
        """Cancel a whole parent request (queued items cancelled, running flagged)."""
        async with self._tx():
            row = await self._fetchone(
                "SELECT * FROM parent_jobs WHERE id = ?", (parent_id,)
            )
            if row is None:
                return CancelParentResult("missing")
            if row["status"] in {s.value for s in JobStatus.terminal()}:
                return CancelParentResult("not_cancellable")

            item_row = await self._fetchone(
                "SELECT COUNT(*) AS n FROM item_jobs WHERE parent_id = ?", (parent_id,)
            )
            if not item_row or int(item_row["n"]) == 0:
                # Expansion never happened: the request as a whole is still pending.
                await self._conn.execute(
                    "UPDATE parent_jobs SET status = 'cancelled', updated_at = ?"
                    " WHERE id = ?",
                    (now_ts(), parent_id),
                )
                return CancelParentResult("cancelled")

            cursor = await self._conn.execute(
                "UPDATE item_jobs SET status = 'cancelled', updated_at = ?"
                " WHERE parent_id = ? AND status = 'queued'",
                (now_ts(), parent_id),
            )
            cancelled = int(cursor.rowcount or 0)
            cursor = await self._conn.execute(
                "UPDATE item_jobs SET cancel_requested = 1, updated_at = ?"
                " WHERE parent_id = ? AND status = 'running'",
                (now_ts(), parent_id),
            )
            flagged = int(cursor.rowcount or 0)
            await self._conn.execute(
                "UPDATE parent_jobs SET cancel_requested = 1, updated_at = ?"
                " WHERE id = ?",
                (now_ts(), parent_id),
            )
            outcome = "cancelled" if flagged == 0 else "cancel_requested"
            return CancelParentResult(outcome, cancelled, flagged)

    async def clear_parent_cancel_flag(self, parent_id: str) -> None:
        async with self._tx():
            await self._conn.execute(
                "UPDATE parent_jobs SET cancel_requested = 0, updated_at = ?"
                " WHERE id = ?",
                (now_ts(), parent_id),
            )

    # ------------------------------------------------------------------
    # aggregate status
    # ------------------------------------------------------------------

    async def refresh_parent_status(self, parent_id: str) -> JobStatus | None:
        """Recompute and persist the parent aggregate status."""
        parent = await self.get_parent(parent_id)
        if parent is None:
            return None
        counts = await self.item_counts(parent_id)
        if counts.total == 0:
            return parent.status
        if counts.running:
            new_status = JobStatus.RUNNING
        elif counts.queued:
            new_status = JobStatus.QUEUED
        elif counts.interrupted:
            new_status = JobStatus.INTERRUPTED
        elif counts.failed:
            new_status = JobStatus.FAILED
        elif counts.cancelled:
            new_status = JobStatus.CANCELLED
        else:
            new_status = JobStatus.COMPLETED
        if new_status != parent.status:
            async with self._tx():
                await self._conn.execute(
                    "UPDATE parent_jobs SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status.value, now_ts(), parent_id),
                )
            logger.info("parent %s status %s -> %s", parent_id, parent.status.value, new_status.value)
        return new_status

    # ------------------------------------------------------------------
    # startup recovery
    # ------------------------------------------------------------------

    async def startup_recover(self) -> tuple[int, int]:
        """Mark work left 'running' by a previous process as interrupted.

        Queued work stays queued and remains eligible after restart.
        Returns (marked parents, marked items).
        """
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE parent_jobs SET status = 'interrupted', updated_at = ?"
                " WHERE status = 'running'",
                (now_ts(),),
            )
            parents = int(cursor.rowcount or 0)
            cursor = await self._conn.execute(
                "UPDATE item_jobs SET status = 'interrupted', error_category = 'interrupted',"
                " error_message = 'stopped by bot restart', updated_at = ?"
                " WHERE status = 'running'",
                (now_ts(),),
            )
            items = int(cursor.rowcount or 0)
        if items:
            # Parents whose items were interrupted get their aggregate
            # recomputed (a parent with remaining queued items stays queued).
            rows = await self._fetchall(
                "SELECT DISTINCT parent_id FROM item_jobs WHERE status = 'interrupted'"
                " AND error_category = 'interrupted'"
                " AND error_message = 'stopped by bot restart'"
            )
            for row in rows:
                await self.refresh_parent_status(row["parent_id"])
        if parents or items:
            logger.warning(
                "startup recovery: %d parent(s) and %d item(s) marked interrupted",
                parents,
                items,
            )
        return parents, items

    # ------------------------------------------------------------------
    # status card + retry
    # ------------------------------------------------------------------

    async def set_parent_card(self, parent_id: str, message_id: int) -> None:
        async with self._tx():
            await self._conn.execute(
                "UPDATE parent_jobs SET status_message_id = ?, updated_at = ? WHERE id = ?",
                (message_id, now_ts(), parent_id),
            )

    async def retry_parent(self, parent_id: str) -> str:
        """Reset only failed/interrupted items (never completed ones).

        Returns: retried | not_retryable.  A resolve-failed parent with no
        items goes back to the expansion queue.  Unsupported / too-large
        failures are not retryable.  Atomic: double-tap second call finds
        nothing resettable.
        """
        parent = await self.get_parent(parent_id)
        if parent is None or parent.status not in (JobStatus.FAILED, JobStatus.INTERRUPTED):
            return "not_retryable"
        counts = await self.item_counts(parent_id)
        async with self._tx():
            if counts.total == 0:
                if parent.error_category in ("unsupported_link", "file_too_large", "too_many_tracks"):
                    return "not_retryable"
                cur = await self._conn.execute(
                    "UPDATE parent_jobs SET status='queued', cancel_requested=0,"
                    " error_category=NULL, error_message=NULL, terminal_notified=0,"
                    " updated_at=?"
                    " WHERE id=? AND status IN ('failed','interrupted')",
                    (now_ts(), parent_id),
                )
                return "retried" if cur.rowcount else "not_retryable"
            cur = await self._conn.execute(
                "UPDATE item_jobs SET status='queued', cancel_requested=0,"
                " error_category=NULL, error_message=NULL, output_filename=NULL,"
                " output_size=NULL, output_format=NULL, updated_at=?"
                " WHERE parent_id=? AND status IN ('failed','interrupted')"
                " AND COALESCE(error_category,'') NOT IN"
                " ('unsupported_link','file_too_large','too_many_tracks')",
                (now_ts(), parent_id),
            )
            if not cur.rowcount:
                return "not_retryable"
            await self._conn.execute(
                "UPDATE parent_jobs SET status='queued', cancel_requested=0,"
                " error_category=NULL, error_message=NULL, terminal_notified=0,"
                " updated_at=? WHERE id=?",
                (now_ts(), parent_id),
            )
        return "retried"

    async def interrupted_parents(self) -> list[ParentJob]:
        rows = await self._fetchall(
            "SELECT * FROM parent_jobs WHERE status='interrupted' ORDER BY created_at"
        )
        return [_row_to_parent(r) for r in rows]

    async def failed_item_titles(self, parent_id: str) -> list[str]:
        rows = await self._fetchall(
            "SELECT title FROM item_jobs WHERE parent_id=? AND status IN ('failed','interrupted')"
            " ORDER BY item_index",
            (parent_id,),
        )
        return [r["title"] or "" for r in rows]

    # ------------------------------------------------------------------
    # exactly-once terminal notification + delivery requeue
    # ------------------------------------------------------------------

    async def claim_terminal_notification(self, parent_id: str) -> bool:
        """Atomically claim the one terminal notification for a parent.

        True only for the first caller, across restarts (persisted flag).
        Claim-before-send gives at-most-once delivery: a crash between claim
        and send loses the summary but can never duplicate it.
        """
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE parent_jobs SET terminal_notified = 1, updated_at = ?"
                " WHERE id = ? AND terminal_notified = 0",
                (now_ts(), parent_id),
            )
            return bool(cursor.rowcount)

    async def release_terminal_notification(self, parent_id: str) -> None:
        """Undo a claim after a *definite* non-delivery (Telegram 429 after
        bounded retries): the summary provably never arrived, so a later
        trigger/startup may send the still-owed one."""
        async with self._tx():
            await self._conn.execute(
                "UPDATE parent_jobs SET terminal_notified = 0, updated_at = ?"
                " WHERE id = ?",
                (now_ts(), parent_id),
            )

    async def unnotified_terminal_parents(self) -> list[ParentJob]:
        """Terminal parents whose one summary is still owed (crash window)."""
        rows = await self._fetchall(
            "SELECT * FROM parent_jobs WHERE terminal_notified = 0"
            " AND status IN ('completed','failed','cancelled','interrupted')"
            " ORDER BY created_at"
        )
        return [_row_to_parent(r) for r in rows]

    async def requeue_item(self, item_id: str) -> bool:
        """Running -> queued again (delivery flood/transient exhaustion).

        The item is never terminal-failed for a Telegram 429; it simply
        waits for its cooldown and is downloaded/sent again.
        """
        async with self._tx():
            cursor = await self._conn.execute(
                "UPDATE item_jobs SET status = 'queued', cancel_requested = 0,"
                " error_category = NULL, error_message = NULL, updated_at = ?"
                " WHERE id = ? AND status = 'running'",
                (now_ts(), item_id),
            )
            if not cursor.rowcount:
                return False
            row = await self._fetchone(
                "SELECT parent_id FROM item_jobs WHERE id = ?", (item_id,)
            )
            if row is not None:
                await self._conn.execute(
                    "UPDATE parent_jobs SET status = 'queued', updated_at = ?"
                    " WHERE id = ? AND status = 'running'",
                    (now_ts(), row["parent_id"]),
                )
            return True

    # ------------------------------------------------------------------
    # user preferences
    # ------------------------------------------------------------------

    async def get_pref(self, user_id: int, key: str, default: str | None = None) -> str | None:
        row = await self._fetchone(
            "SELECT pref_value FROM user_prefs WHERE telegram_user_id = ? AND pref_key = ?",
            (user_id, key),
        )
        return row["pref_value"] if row else default

    async def set_pref(self, user_id: int, key: str, value: str) -> None:
        async with self._tx():
            await self._conn.execute(
                "INSERT INTO user_prefs (telegram_user_id, pref_key, pref_value)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(telegram_user_id, pref_key)"
                " DO UPDATE SET pref_value = excluded.pref_value",
                (user_id, key, value),
            )
