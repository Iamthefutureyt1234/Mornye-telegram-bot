"""User-facing text, keyboards and safe formatting.

Everything rendered to users is HTML-escaped here.  Callback payloads are
treated as untrusted input and parsed defensively by
:func:`parse_callback_data`.
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models import DownloadOutcome, ItemJob, JobStatus, QueueRow

_URL_RE = re.compile(r"(https?://[^\s<>\"]+|spotify:[A-Za-z0-9][^\s]*)")
_TRAILING_PUNCT = ".,!?;:'\")]}>"
_CALLBACK_RE = re.compile(r"^(?P<action>[a-z]+)(?::(?P<rest>.+))?$")


def escape(text: str) -> str:
    """HTML-escape arbitrary (user/provider) text before formatting."""
    return html.escape(str(text or ""), quote=True)


def extract_urls(text: str) -> list[str]:
    """All music-link-shaped tokens in a message, with trailing noise stripped."""
    found = _URL_RE.findall(text or "")
    cleaned = []
    for url in found:
        url = url.rstrip(_TRAILING_PUNCT)
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


def format_ts(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def format_mb(size: float) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


# ---------------------------------------------------------------------------
# callback payloads (untrusted input)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallbackAction:
    action: str  # cancel_parent | refresh | pref
    arg: str | None = None
    value: str | None = None


def callback_data_for_parent(parent_id: str) -> str:
    return f"cancelp:{parent_id}"


def callback_data_for_refresh() -> str:
    return "refresh"


def callback_data_for_pref(key: str, value: str) -> str:
    return f"pref:{key}:{value}"


def parse_callback_data(data: str | None) -> CallbackAction | None:
    """Parse a callback payload defensively; None means unparseable."""
    if not data or len(data) > 128 or ":" in data.split(":", 1)[0]:
        return None
    match = _CALLBACK_RE.match(data.strip())
    if match is None:
        return None
    action = match.group("action")
    rest = match.group("rest") or ""
    if action == "cancelp":
        job_id = rest.strip()
        if not job_id or not re.fullmatch(r"[0-9a-f]{4,32}", job_id):
            return None
        return CallbackAction("cancel_parent", arg=job_id)
    if action == "refresh":
        return CallbackAction("refresh")
    if action == "pref":
        parts = rest.split(":", 1)
        if len(parts) != 2:
            return None
        key, value = parts[0].strip(), parts[1].strip()
        if not re.fullmatch(r"[a-z_]{1,32}", key) or not re.fullmatch(
            r"[A-Z0-9_]{1,32}", value
        ):
            return None
        return CallbackAction("pref", arg=key, value=value)
    return None


# ---------------------------------------------------------------------------
# static texts
# ---------------------------------------------------------------------------

DENIAL_TEXT = "⛔ This bot is private. You are not allowed to use it."

START_TEXT = (
    "🎧 <b>Mornye private bot</b>\n\n"
    "Send me a single supported music link and I will fetch the audio and "
    "return it here as a file. Albums and playlists are expanded into one "
    "job per track.\n\n"
    "• <b>Who can use it:</b> only Telegram users the operator explicitly "
    "allowlisted. This is a private, self-hosted bot.\n"
    "• <b>Where data goes:</b> jobs, preferences and history are stored only "
    "on the operator's own server. Downloaded files are deleted right after "
    "delivery to Telegram.\n"
    "• <b>Not affiliated:</b> this bot is an independent tool, not affiliated "
    "with or endorsed by Mornye or any music provider. You and the operator "
    "are responsible for complying with applicable laws and provider terms.\n\n"
    "Type /help for commands and supported links."
)


def help_text(link_labels: tuple[str, ...], metadata_ready: bool) -> str:
    labels = ", ".join(escape(label) for label in link_labels) or "none detected"
    lines = [
        "<b>Commands</b>",
        "/start — introduction, privacy and access expectations",
        "/help — this text",
        "/settings — your preferences (e.g. audio quality)",
        "/queue — your active and pending jobs, with cancel buttons",
        "/history — your recent finished jobs",
        "/cancel &lt;job id&gt; — cancel one of your pending jobs",
        "",
        "<b>How to request music</b>",
        "• Send exactly <b>one</b> supported link per message.",
        "• Album and playlist links are expanded into per-track jobs.",
        "• If a link type cannot be enumerated by the server's Mornye setup, "
        "you will get a clear failure message, not a partial download.",
        "",
        f"<b>Link types known to this server:</b> {labels}",
    ]
    if not metadata_ready:
        lines.append(
            "\n⚠️ <b>Operator note:</b> no Mornye metadata extensions are "
            "installed on this server yet — links will fail to resolve until "
            "the operator installs them (see the project README)."
        )
    lines.append(
        "\nThis bot is independent and not affiliated with Mornye or any "
        "music provider; use it only for content you are allowed to obtain."
    )
    return "\n".join(lines)


def unsupported_link_text() -> str:
    return (
        "🚫 This doesn't look like a link the server's Mornye setup can "
        "handle. Send one supported music link (see /help for the list)."
    )


def multiple_links_text() -> str:
    return "Please send <b>one link per message</b> — I found several in yours."


def no_link_text() -> str:
    return "I only understand commands and music links. Send one supported link (see /help)."


# ---------------------------------------------------------------------------
# dynamic texts
# ---------------------------------------------------------------------------


def ack_text(job_id: str, kind: str) -> str:
    label = {"track": "track", "album": "album", "playlist": "playlist"}.get(kind, "link")
    return (
        f"✅ Queued your {escape(label)} request as job <code>{escape(job_id)}</code>.\n"
        "I will send the audio here when it is ready. Use /queue to check status."
    )


def expansion_queued_text(kind: str, title: str, count: int) -> str:
    label = {"track": "track", "album": "album", "playlist": "playlist"}.get(kind, "request")
    return (
        f"📚 “{escape(title or 'your link')}” ({escape(label)}) queued as "
        f"{count} item job{'s' if count != 1 else ''}."
    )


def item_terminal_text(item: ItemJob, status: JobStatus) -> str:
    title = escape(item.title or "Unknown")
    if status == JobStatus.CANCELLED:
        return f"✕ Cancelled “{title}” (stopped at your request, best effort)."
    return (
        f"⚠️ “{title}” was interrupted by a restart/shutdown and was not retried "
        "automatically. Send the link again if you still want it."
    )


def cancel_usage_text() -> str:
    return "Usage: /cancel &lt;job id&gt; — find the id in /queue."


def cancel_result_text(result) -> str:
    job = escape(result.job_id)
    if result.status == "not_found":
        return "Job not found (or it is not one of yours to cancel)."
    if result.status == "not_cancellable":
        return f"Job <code>{job}</code> has already finished — nothing to cancel."
    if result.status == "cancelled":
        part = f"cancelled {result.cancelled_queued} pending item(s)" if result.cancelled_queued else "cancelled"
        return f"✕ Job <code>{job}</code>: {part}."
    # cancel_requested
    return (
        f"✕ Job <code>{job}</code>: cancelled {result.cancelled_queued} pending "
        f"item(s); the running item will be stopped <i>best-effort</i> "
        "(it finishes normally if the download cannot be interrupted)."
    )


def cancel_brief_text(result) -> str:
    if result.status == "not_found":
        return "Job not found."
    if result.status == "not_cancellable":
        return "Already finished."
    if result.status == "cancelled":
        return f"Cancelled {result.cancelled_queued} pending item(s)."
    return "Pending cancelled; running item stopped best-effort."


def limit_text(active: int, maximum: int) -> str:
    return (
        f"⏳ You already have {active} active requests (limit {maximum}). "
        "Wait for some to finish, then send the link again."
    )


def global_limit_text(maximum: int) -> str:
    return (
        f"⏳ The server download queue is full ({maximum} pending items). "
        "Please try again later."
    )


def queue_text(rows: list[QueueRow]) -> str:
    if not rows:
        return "Your queue is empty. Send a music link to start one."
    lines = ["<b>Your queue</b>"]
    for row in rows:
        parent = row.parent
        title = escape(parent.title) or escape(parent.url.split("//", 1)[-1][:40])
        lines.append(
            f"• <code>{escape(parent.id)}</code> [{status_word(parent.status)}] "
            f"{escape(parent.request_type)} “{title}” — {row.counts.as_line()}"
        )
    lines.append("\nUse /cancel &lt;job id&gt; or the buttons to cancel pending work.")
    return "\n".join(lines)


def history_text(rows: list[QueueRow]) -> str:
    if not rows:
        return "No history yet — finished jobs will appear here."
    lines = ["<b>Your recent jobs</b>"]
    for row in rows:
        parent = row.parent
        title = escape(parent.title) or escape(parent.url.split("//", 1)[-1][:40])
        lines.append(
            f"• {format_ts(parent.created_at)} <code>{escape(parent.id)}</code> "
            f"[{status_word(parent.status)}] {escape(parent.request_type)} "
            f"“{title}” — {row.counts.as_line()}"
        )
    return "\n".join(lines)


def status_word(status: JobStatus) -> str:
    return {
        JobStatus.QUEUED: "queued",
        JobStatus.RUNNING: "running",
        JobStatus.COMPLETED: "completed",
        JobStatus.FAILED: "failed",
        JobStatus.CANCELLED: "cancelled",
        JobStatus.INTERRUPTED: "interrupted",
    }[status]


def settings_text(prefs: dict[str, str]) -> str:
    current = prefs.get("quality", "LOSSLESS")
    return (
        "<b>Your settings</b>\n"
        f"• Audio quality: <b>{escape(current)}</b>\n\n"
        "Tap a button to change quality. It applies to your future jobs. "
        "Only options the verified Mornye API supports are offered."
    )


def upload_caption(item: ItemJob, quality: str) -> str:
    title = escape(item.title or "Unknown title")
    performer = escape(item.performer or "Unknown artist")
    return f"{title} — {performer} [{escape(quality)}]"


def item_failed_text(item: ItemJob, safe_message: str) -> str:
    return (
        f"❌ Failed: “{escape(item.title or 'Unknown')}” — {escape(safe_message)}"
    )


def delivery_failed_text(item: ItemJob, safe_message: str) -> str:
    return (
        f"📦 Downloaded “{escape(item.title or 'Unknown')}” but could not "
        f"deliver it through Telegram: {escape(safe_message)}"
    )


def aggregate_done_text(row: QueueRow) -> str:
    counts = row.counts
    title = escape(row.parent.title) or "your request"
    return (
        f"🏁 Finished “{title}”: {counts.completed} delivered, "
        f"{counts.failed} failed, {counts.cancelled} cancelled, "
        f"{counts.interrupted} interrupted."
    )


def interrupted_notice_text() -> str:
    return (
        "⚠️ A previous process stopped while some of your jobs were running; "
        "they are marked <i>interrupted</i> and were not retried automatically "
        "to avoid duplicate downloads. Send the link again if you still want it."
    )


# ---------------------------------------------------------------------------
# keyboards
# ---------------------------------------------------------------------------


def settings_keyboard(
    qualities: tuple[str, ...], current: str
) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=("✓ " if quality == current else "") + quality,
            callback_data=callback_data_for_pref("quality", quality),
        )
        for quality in qualities
    ]
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    markup.inline_keyboard = rows
    return markup


def queue_keyboard(rows: list[QueueRow]) -> InlineKeyboardMarkup | None:
    """Cancel button per active parent; None when nothing is cancellable."""
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        if row.counts.queued > 0 or (
            row.parent.status == JobStatus.QUEUED and row.counts.total == 0
        ):
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"✕ Cancel pending ({row.parent.id})",
                        callback_data=callback_data_for_parent(row.parent.id),
                    )
                ]
            )
    if not buttons:
        return None
    buttons.append(
        [InlineKeyboardButton(text="↻ Refresh", callback_data=callback_data_for_refresh())]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------------------------------------------------------------------------
# safe upload filename
# ---------------------------------------------------------------------------

_UNSAFE_FILENAME = re.compile(r'[\\/*?:"<>|\x00-\x1f]')


def upload_filename(item: ItemJob, outcome: DownloadOutcome) -> str:
    """Build a safe Telegram filename from item metadata (never a provider path)."""
    stem = f"{item.title or 'Unknown'} - {item.performer or 'Unknown'}"
    stem = _UNSAFE_FILENAME.sub("", stem).strip().strip(".") or "track"
    stem = " ".join(stem.split())
    extension = ""
    if outcome.file_format:
        extension = "." + outcome.file_format.lower()
    elif outcome.file_path:
        extension = "." + str(outcome.file_path).rsplit(".", 1)[-1].lower()[:5]
    stem = stem[: 200 - len(extension.encode())]
    return stem + extension
