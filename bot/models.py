"""Domain model: job statuses, transitions and dataclasses.

Status lifecycle (legal transitions):

``queued -> running -> completed | failed | cancelled | interrupted``
``queued -> cancelled``                         (user cancels a pending item)
``queued(parent) -> failed``                   (link resolution failed)

Terminal statuses are ``completed``, ``failed``, ``cancelled``, ``interrupted``.

``interrupted`` is only entered when a running item stops because the process
died (marked at the next startup) or the operator shut the bot down before
the item finished.  Interrupted items are never retried automatically - the
download may already have consumed provider quota, so a blind retry could
duplicate work; the user can submit the link again deliberately.

Parent aggregate status is derived from its items:

- any item ``interrupted``  -> ``interrupted``
- else any item ``failed``  -> ``failed``
- else any item ``cancelled`` -> ``cancelled``
- else all items terminal and none failed -> ``completed`` (or ``cancelled``
  when every item was cancelled)
- while any item is still queued/running the parent is ``queued``/``running``.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"

    @classmethod
    def terminal(cls) -> frozenset[JobStatus]:
        return frozenset(
            {cls.COMPLETED, cls.FAILED, cls.CANCELLED, cls.INTERRUPTED}
        )

    @classmethod
    def active(cls) -> frozenset[JobStatus]:
        return frozenset({cls.QUEUED, cls.RUNNING})


class ErrorCategory(str, Enum):
    """Short, safe failure categories shown to users and stored in history."""

    UNSUPPORTED_LINK = "unsupported_link"
    NO_MATCH = "no_match"
    PROVIDER_ERROR = "provider_error"
    DOWNLOAD_ERROR = "download_error"
    TELEGRAM_DELIVERY_ERROR = "telegram_delivery_error"
    FILE_TOO_LARGE = "file_too_large"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    PERSISTENCE_ERROR = "persistence_error"
    INTERNAL_ERROR = "internal_error"
    TOO_MANY_TRACKS = "too_many_tracks"


def new_id() -> str:
    """Short, stable, unguessable job identifier used in commands/callbacks."""
    return uuid.uuid4().hex[:12]


def now_ts() -> float:
    return time.time()


@dataclass(frozen=True)
class ParentJob:
    id: str
    user_id: int
    chat_id: int
    url: str
    request_type: str  # unknown | track | album | playlist
    title: str
    status: JobStatus
    cancel_requested: bool
    created_at: float
    updated_at: float
    error_category: str | None = None
    error_message: str | None = None
    status_message_id: int | None = None
    #: Exactly-once terminal notification claim (persisted; see bot.notify).
    terminal_notified: bool = False


@dataclass(frozen=True)
class ItemJob:
    id: str
    parent_id: str
    item_index: int
    remote_ref: str  # the provider link handed back to the adapter
    title: str
    performer: str
    duration_s: float
    status: JobStatus
    cancel_requested: bool
    error_category: str | None
    error_message: str | None
    output_filename: str | None
    output_size: int | None
    output_format: str | None
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class ItemCounts:
    total: int
    queued: int
    running: int
    completed: int
    failed: int
    cancelled: int
    interrupted: int

    @property
    def finished(self) -> int:
        return self.completed + self.failed + self.cancelled + self.interrupted



@dataclass(frozen=True)
class QueueRow:
    """One row of the /queue and /history views."""

    parent: ParentJob
    counts: ItemCounts


@dataclass(frozen=True)
class ResolvedItem:
    """A single downloadable track produced by link resolution."""

    ref: str
    title: str
    performer: str
    duration_s: float = 0.0


@dataclass(frozen=True)
class Resolution:
    kind: str  # track | album | playlist
    title: str
    items: tuple[ResolvedItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DownloadOutcome:
    """Result of one item download; ``ok=False`` carries a safe message."""

    ok: bool
    file_path: str | None = None
    file_size: int | None = None
    file_format: str | None = None
    provider: str | None = None
    skipped: bool = False
    error_category: ErrorCategory = ErrorCategory.DOWNLOAD_ERROR
    error_message: str = ""


@dataclass(frozen=True)
class TransferProgress:
    """One real transfer-progress sample (download or upload).

    Sizes are MiB as reported by the source (Mornye's broadcaster stats use
    MiB; upload counting converts bytes).  ``total_mb == 0`` means the total
    is unknown: show megabytes only, never an invented percentage.
    """

    progress_mb: float
    total_mb: float = 0.0
    speed_mbps: float | None = None
    eta_s: float | None = None
    stage: str = "downloading"  # downloading | uploading
