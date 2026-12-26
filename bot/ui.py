"""User-facing text (casual Persian), keyboards and safe formatting.

Everything rendered to users is HTML-escaped here, with truncation applied
*before* escaping and re-checked after it, so a hostile title can neither
break the markup nor blow past Telegram's length caps.  Raw provider/adapter
messages NEVER reach this module's output: failures are mapped from their
error category to a friendly Persian reason.  Callback payloads are
untrusted input, parsed defensively by :func:`parse_callback_data`.

Callback binding (group shared-message safety): page callbacks
(nav / pref / refresh) carry the bound owner user id and chat id, so another
allowed user tapping a shared group message gets a generic denial instead of
seeing or hijacking the owner's page.  Parent callbacks (cancel / retry) are
verified against the database row (owner + chat) by the handler.

Emoji canon, one per headline: 🎧 start, ⏳ queue, 🔎 resolving,
📥 download, 📤 upload, ✅ done, ❌ failed, ⚠️ warning, 🔒 denial,
⚙️ settings, 📋 help, 🕘 history.  Buttons are plain verbs
(لغو کن / دوباره تلاش کن / تازه‌سازی), except ✓ marking the current choice.
"""

from __future__ import annotations

import html
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models import DownloadOutcome, ItemCounts, ItemJob, JobStatus, ParentJob, QueueRow

_URL_RE = re.compile(r"(https?://[^\s<>\"]+|spotify:[A-Za-z0-9][^\s]*)")
_TRAILING_PUNCT = ".,!?;:'\")]}>"
_CALLBACK_RE = re.compile(r"^(?P<action>[a-z]+)(?::(?P<rest>.+))?$")
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_TEHRAN = ZoneInfo("Asia/Tehran")

#: Categories where a retry button would be a lie (same result guaranteed).
NON_RETRYABLE_CATEGORIES = frozenset({"unsupported_link", "file_too_large", "too_many_tracks"})

QUALITY_LABELS = {
    "HI_RES_LOSSLESS": "های‌رز لاس‌لس",
    "HI_RES": "های‌رز",
    "LOSSLESS": "لاس‌لس",
    "HIGH": "بالا",
    "LOW": "سبک",
    "DOLBY_ATMOS": "دالبی اتمس",
}

_UNKNOWN_NAMES = frozenset(
    {"unknown", "unknown artist", "unknown title", "unknown album", "none", "null", "n/a", "-"}
)
# Provider placeholders also arrive prefixed onto a real name
# ("Unknown Artist - Song") or qualified ("Unknown Artist (Official)").
# Only a placeholder phrase followed by a separator (or a trailing
# qualifier) is stripped, so real names like "Unknown Pleasures" or
# "Unknown Mortal Orchestra" survive untouched.
_UNKNOWN_PHRASE = r"(?:unknown(?:\s+(?:artists?|title|album|track))?|none|null|n/a)"
_UNKNOWN_PREFIX_RE = re.compile(
    rf"^{_UNKNOWN_PHRASE}\s*(?:[-–—:|/]\s*)+", re.IGNORECASE
)
_UNKNOWN_QUALIFIED_RE = re.compile(
    rf"^{_UNKNOWN_PHRASE}\s*(?:\([^)]*\)|\[[^\]]*\])$", re.IGNORECASE
)


def escape(text: str) -> str:
    return html.escape(str(text or ""), quote=True)


def fa_num(value: int | float) -> str:
    """Persian digits for user-facing numbers."""
    if isinstance(value, float):
        text = f"{value:.1f}".replace(".", "٫")
    else:
        text = str(value)
    return text.translate(_FA_DIGITS)


def fa_percent(percent: int) -> str:
    return f"٪{fa_num(int(percent))}"


def extract_urls(text: str) -> list[str]:
    found = _URL_RE.findall(text or "")
    cleaned = []
    for url in found:
        url = url.rstrip(_TRAILING_PUNCT)
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


def clean_name(value: str | None, fallback: str = "") -> str:
    """Collapse whitespace and kill provider "Unknown" leaks everywhere,
    including "Unknown Artist - <real name>" prefixes."""
    text = " ".join(str(value or "")[:1000].split())
    while True:
        stripped = _UNKNOWN_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    if text.lower() in _UNKNOWN_NAMES or _UNKNOWN_QUALIFIED_RE.match(text):
        return fallback
    return text or fallback


def _truncate_raw(text: str, limit: int) -> str:
    text = " ".join(str(text or "")[:2000].split())
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def escape_capped(text: str, *, raw_limit: int, escaped_limit: int) -> str:
    """Truncate pre-escape, then guarantee the escaped form fits its cap.

    Escaping can expand a character up to 5x (``&`` -> ``&amp;``), so the
    raw text is shortened until the escaped result is within
    ``escaped_limit``; no entity is ever cut in half.
    """
    raw = _truncate_raw(clean_name(text), raw_limit)
    escaped = escape(raw)
    while len(escaped) > escaped_limit and raw:
        raw = raw[:-2].rstrip() + "…" if len(raw) > 2 else ""
        escaped = escape(raw)
    return escaped


_TAG_OR_ENTITY_RE = re.compile(r"(<[^>]+>|&(?:[a-zA-Z]+|#\d+);)")
_OPEN_TAG_RE = re.compile(r"^<([a-zA-Z]+)(?:\s[^>]*)?>$")
_CLOSE_TAG_RE = re.compile(r"^</([a-zA-Z]+)>$")


def truncate_html(text: str, limit: int) -> str:
    """Last-resort HTML-safe truncation: never splits a tag or an entity,
    and closes any tags left open.  Input is our own ui HTML (user text is
    already escaped), so stray ``<`` cannot appear outside real tags."""
    text = str(text or "")
    if len(text) <= limit:
        return text
    out: list[str] = []
    out_len = 0
    open_tags: list[str] = []
    for token in _TAG_OR_ENTITY_RE.split(text):
        if not token:
            continue
        is_tag = token.startswith("<")
        closing = "".join(f"</{tag}>" for tag in reversed(open_tags))
        reserve = len(closing)
        if is_tag:
            match = _OPEN_TAG_RE.match(token)
            close_match = _CLOSE_TAG_RE.match(token)
            if match:
                reserve += len(match.group(1)) + 3
            elif close_match and open_tags and open_tags[-1] == close_match.group(1):
                reserve -= len(close_match.group(1)) + 3
            if out_len + len(token) + reserve > limit:
                break
            out.append(token)
            out_len += len(token)
            if match:
                open_tags.append(match.group(1))
            elif close_match and open_tags and open_tags[-1] == close_match.group(1):
                open_tags.pop()
        elif token.startswith("&"):
            if out_len + len(token) + reserve > limit:
                break
            out.append(token)
            out_len += len(token)
        else:
            room = limit - out_len - reserve
            if room <= 0:
                break
            piece = token[:room]
            out.append(piece)
            out_len += len(piece)
            if len(piece) < len(token):
                break
    out.extend(f"</{tag}>" for tag in reversed(open_tags))
    return "".join(out)


def format_mb(size_bytes: float) -> str:
    if 0 < size_bytes < 1024 * 1024:
        return f"{fa_num(max(1, round(size_bytes / 1024)))} کیلوبایت"
    return f"{fa_num(size_bytes / (1024 * 1024))} مگ"


def format_mib(mib: float) -> str:
    return f"{fa_num(float(mib))} مگ"


def format_duration(seconds: float) -> str:
    total = int(round(float(seconds or 0)))
    if total <= 0:
        return ""
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        text = f"{hours}:{minutes:02d}:{secs:02d}"
    else:
        text = f"{minutes}:{secs:02d}"
    return text.translate(_FA_DIGITS)


def relative_time(ts: float, now: float | None = None) -> str:
    """Relative Persian time: همین الان / امروز / دیروز / N روز پیش …"""
    now = time.time() if now is None else now
    diff = now - float(ts or 0)
    if diff < 60:
        return "همین الان"
    if diff < 3600:
        return f"{fa_num(int(diff // 60))} دقیقه پیش"
    moment = datetime.fromtimestamp(ts, _TEHRAN)
    today = datetime.fromtimestamp(now, _TEHRAN).date()
    clock = moment.strftime("%H:%M").translate(_FA_DIGITS)
    if moment.date() == today:
        return f"امروز ساعت {clock}"
    if moment.date() == today - timedelta(days=1):
        return f"دیروز ساعت {clock}"
    days = int(diff // 86400)
    if days < 7:
        return f"{fa_num(days)} روز پیش"
    if days < 30:
        return f"{fa_num(days // 7)} هفته پیش"
    if days < 365:
        return f"{fa_num(days // 30)} ماه پیش"
    return f"{fa_num(days // 365)} سال پیش"


def kind_label(kind: str) -> str:
    return {"track": "آهنگ", "album": "آلبوم", "playlist": "پلی‌لیست"}.get(kind, "آهنگ")


def quality_label(quality: str) -> str:
    return QUALITY_LABELS.get(quality, "لاس‌لس")


def percent_of(progress_mb: float, total_mb: float) -> int | None:
    """Honest percent: only with a real total, floored, capped at 99 while
    a transfer is in flight (100 is reserved for actually done)."""
    try:
        progress, total = float(progress_mb), float(total_mb)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(progress) and math.isfinite(total)):
        return None
    if total <= 0 or progress < 0:
        return None
    return max(0, min(99, math.floor(100 * progress / total)))


# ---------------------------------------------------------------------------
# callback payloads (untrusted input)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallbackAction:
    action: str  # cancel_parent | refresh | pref | retry_parent | nav
    arg: str | None = None
    value: str | None = None
    owner_id: int | None = None  # bound owner for page callbacks
    chat_id: int | None = None  # bound chat for page callbacks


def callback_data_for_parent(parent_id: str) -> str:
    return f"cancelp:{parent_id}"


def callback_data_for_retry(parent_id: str) -> str:
    return f"retry:{parent_id}"


def callback_data_for_refresh(
    target: str = "queue", owner_id: int | None = None, chat_id: int | None = None
) -> str:
    if owner_id is None or chat_id is None:
        return "refresh"
    return f"refresh:{target}:{owner_id}:{chat_id}"


def callback_data_for_pref(
    key: str, value: str, owner_id: int | None = None, chat_id: int | None = None
) -> str:
    if owner_id is None or chat_id is None:
        return f"pref:{key}:{value}"
    return f"pref:{key}:{value}:{owner_id}:{chat_id}"


def callback_data_for_nav(
    target: str, owner_id: int | None = None, chat_id: int | None = None
) -> str:
    if owner_id is None or chat_id is None:
        return f"nav:{target}"
    return f"nav:{target}:{owner_id}:{chat_id}"


def _parse_binding(parts: list[str]) -> tuple[int | None, int | None] | None:
    """[] -> unbound (legacy, private-only); [owner, chat] -> bound."""
    if not parts:
        return None, None
    if len(parts) != 2:
        return None
    owner, chat = parts
    if not re.fullmatch(r"\d{1,16}", owner) or not re.fullmatch(r"-?\d{1,16}", chat):
        return None
    return int(owner), int(chat)


def parse_callback_data(data: str | None) -> CallbackAction | None:
    if not data or len(data.encode()) > 64:
        return None
    match = _CALLBACK_RE.match(data.strip())
    if match is None:
        return None
    action = match.group("action")
    rest = (match.group("rest") or "").strip()
    if action in ("cancelp", "retry"):
        if not re.fullmatch(r"[0-9a-f]{4,32}", rest):
            return None
        return CallbackAction(
            "cancel_parent" if action == "cancelp" else "retry_parent", arg=rest
        )
    if action == "refresh":
        if not rest:
            return CallbackAction("refresh", arg="queue")
        parts = rest.split(":")
        if parts[0] not in ("queue", "history"):
            return None
        binding = _parse_binding(parts[1:])
        if binding is None:
            return None
        return CallbackAction("refresh", arg=parts[0], owner_id=binding[0], chat_id=binding[1])
    if action == "nav":
        parts = rest.split(":") if rest else []
        if not parts or parts[0] not in ("start", "help", "settings", "queue", "history"):
            return None
        binding = _parse_binding(parts[1:])
        if binding is None:
            return None
        return CallbackAction("nav", arg=parts[0], owner_id=binding[0], chat_id=binding[1])
    if action == "pref":
        parts = rest.split(":")
        if len(parts) < 2:
            return None
        key, value = parts[0].strip(), parts[1].strip()
        if not re.fullmatch(r"[a-z_]{1,32}", key) or not re.fullmatch(r"[A-Z0-9_]{1,32}", value):
            return None
        binding = _parse_binding(parts[2:])
        if binding is None:
            return None
        return CallbackAction("pref", arg=key, value=value, owner_id=binding[0], chat_id=binding[1])
    return None


# ---------------------------------------------------------------------------
# friendly failure reasons (category -> Persian; never raw provider text)
# ---------------------------------------------------------------------------

_REASONS = {
    "unsupported_link": "این لینک رو نمی‌شناسم یا پشتیبانی نمی‌شه. لینک خود آهنگ یا آلبوم رو بفرست.",
    "no_match": "برای این لینک آهنگی پیدا نکردم. شاید حذف شده یا در دسترس نیست؛ یه لینک دیگه رو امتحان کن.",
    "provider_error": "سرویس دانلود موقتاً محدودم کرده یا جواب نداد. چند دقیقه صبر کن و دوباره بفرست؛ لینکت مشکلی نداره.",
    "download_error": "دانلود نشد. دوباره تلاش کن؛ اگه باز تکرار شد، کیفیت رو از /settings پایین‌تر بیار.",
    "telegram_delivery_error": "تلگرام فایل رو قبول نکرد؛ احتمالاً حجمش زیاده. کیفیت رو از /settings پایین‌تر بیار و دوباره بفرست.",
    "file_too_large": "حجم فایل از سقف ارسال تلگرام بیشتره. کیفیت رو از /settings پایین‌تر بیار و لینک رو دوباره بفرست.",
    "cancelled": "خودت لغوش کردی.",
    "interrupted": "وسط کار قطع شد (ربات ری‌استارت شده) و خودکار دوباره تلاش نکردم که فایل تکراری نیاد.",
    "persistence_error": "یه مشکل داخلی پیش اومد؛ تقصیر لینک تو نیست. دوباره تلاش کن.",
    "internal_error": "یه مشکل داخلی پیش اومد؛ تقصیر لینک تو نیست. دوباره تلاش کن.",
    "too_many_tracks": "این درخواست بیشتر از ۵۰ ترک داره و هیچ‌کدوم رو توی صف نذاشتم. یه آلبوم کوچیک‌تر یا تک‌آهنگ بفرست.",
}


def friendly_reason(category: str | None) -> str:
    return _REASONS.get(category or "", "دانلود نشد. دوباره تلاش کن.")


# ---------------------------------------------------------------------------
# progress bar + status card
# ---------------------------------------------------------------------------

_STAGE_BAR = {
    "queued": "▱" * 10,
    "resolving": "◐" + "▱" * 9,
    "downloading": "▰◐" + "▱" * 8,
    "uploading": "▰▰◐" + "▱" * 7,
    "cancelling": "▰◐" + "▱" * 8,
    "done": "▰" * 10,
}


def progress_bar(
    stage: str, finished: int = 0, total: int = 0, percent: int | None = None
) -> str:
    """10 cells reflecting the real percent when one is known.

    With a transfer percent the bar is that percent (floored to cells, so
    ۹۹٪ is never a full bar).  Albums without a transfer percent show the
    finished-count share; a single track without percent shows its stage.
    """
    if percent is not None:
        filled = max(0, min(10, int(percent) * 10 // 100))
        return "▰" * filled + "▱" * (10 - filled)
    if total > 1:
        filled = max(0, min(10, min(finished, total) * 10 // total))
        return "▰" * filled + "▱" * (10 - filled)
    return _STAGE_BAR.get(stage, "▱" * 10)


def counts_line(counts: ItemCounts) -> str:
    """«۲ تا رسیده، ۱ تا نشد، ۲ تا مونده» - one consistent vocabulary."""
    parts = []
    if counts.completed:
        parts.append(f"{fa_num(counts.completed)} تا رسیده")
    if counts.failed:
        parts.append(f"{fa_num(counts.failed)} تا نشد")
    if counts.cancelled:
        parts.append(f"{fa_num(counts.cancelled)} تا لغو شد")
    if counts.interrupted:
        parts.append(f"{fa_num(counts.interrupted)} تا ناتموم موند")
    pending = counts.queued + counts.running
    if pending:
        parts.append(f"{fa_num(pending)} تا مونده")
    return "، ".join(parts) or "هنوز شروع نشده"


def _transfer_line(
    stage: str,
    percent: int | None,
    progress_mb: float | None,
    total_mb: float | None,
    speed_mbps: float | None,
    eta_s: float | None,
) -> str:
    """Percent / megabytes / speed / ETA - only what is real and sane."""
    bits: list[str] = []
    progress = float(progress_mb) if progress_mb is not None else None
    total = float(total_mb) if total_mb is not None else None
    if percent is not None:
        bits.append(fa_percent(percent))
        if progress is not None and total:
            bits.append(f"{format_mib(progress)} از {format_mib(total)}")
    elif progress is not None and math.isfinite(progress) and progress > 0:
        verb = "فرستاده شده" if stage == "uploading" else "گرفته شده"
        bits.append(f"{format_mib(progress)} {verb}")
    if speed_mbps is not None:
        speed = float(speed_mbps)
        if math.isfinite(speed) and 0 < speed <= 1000:
            bits.append(f"{fa_num(speed)} مگ بر ثانیه")
    if eta_s is not None:
        eta = float(eta_s)
        if math.isfinite(eta) and 0 < eta <= 3600:
            if eta < 90:
                bits.append(f"حدود {fa_num(max(1, round(eta)))} ثانیه مونده")
            else:
                bits.append(f"حدود {fa_num(round(eta / 60))} دقیقه مونده")
    return " · ".join(bits)


def card_text(
    stage: str,
    *,
    title: str = "",
    performer: str = "",
    kind: str = "link",
    finished: int = 0,
    total: int = 0,
    current_title: str = "",
    category: str | None = None,
    detail: str = "",
    percent: int | None = None,
    progress_mb: float | None = None,
    total_mb: float | None = None,
    speed_mbps: float | None = None,
    eta_s: float | None = None,
    restarted: bool = False,
) -> str:
    """The one status card per parent job, edited in place."""
    name = escape_capped(title, raw_limit=60, escaped_limit=180) or escape(
        f"لینک {kind_label(kind)}"
    )
    performer_text = escape_capped(performer, raw_limit=40, escaped_limit=120)
    if performer_text and total <= 1:
        name = f"{name} — {performer_text}"
    headline = {
        "queued": "⏳ لینکت رسید، تو صفی",
        "resolving": "🔎 دارم لینک رو باز می‌کنم…",
        "downloading": (
            "📥 دارم دانلودش می‌کنم…"
            if total <= 1
            else f"📥 دارم {kind_label(kind)} رو می‌گیرم…"
        ),
        "uploading": "📤 دانلود شد، دارم می‌فرستمش…",
        "cancelling": "⚠️ دارم لغوش می‌کنم…",
        "done": "✅ تموم شد، بفرما",
        "failed": "❌ نشد بگیرمش",
        "cancelled": "⚠️ لغو شد",
        "interrupted": "⚠️ وسط کار قطع شد",
    }.get(stage, "⏳ تو صفی")
    lines = [f"<b>{headline}</b>", name]
    if total > 1 and stage in ("queued", "downloading", "uploading", "done", "failed", "cancelled", "interrupted"):
        count_percent = math.floor(100 * min(finished, total) / total)
        if stage not in ("done", "failed", "cancelled", "interrupted"):
            # ٪۱۰۰ is reserved for a truly terminal card, same as the
            # transfer percent: all tracks finished but the parent still
            # uploading/aggregating (or re-queued) shows ٪۹۹.
            count_percent = min(99, count_percent)
        lines.append(
            f"{fa_num(finished)} از {fa_num(total)} ترک تموم شده · {fa_percent(count_percent)}"
        )
        current = escape_capped(current_title, raw_limit=60, escaped_limit=180)
        if current and stage in ("downloading", "uploading"):
            current_line = f"الان: {current}"
            if percent is not None:
                current_line += f" · {fa_percent(percent)}"
            lines.append(current_line)
    if stage in ("downloading", "uploading"):
        transfer = _transfer_line(stage, percent, progress_mb, total_mb, speed_mbps, eta_s)
        # Album current-track percent already sits on the «الان» line; the
        # transfer line then carries megabytes/speed/ETA without repeating it.
        if total > 1 and percent is not None and transfer.startswith(fa_percent(percent)):
            transfer = transfer[len(fa_percent(percent)) :].lstrip(" ·")
        if transfer:
            lines.append(transfer)
        if restarted:
            lines.append("منبع از اول شروع کرد؛ درصد از نو حساب می‌شه.")
    if stage in ("failed", "interrupted"):
        lines.append(escape(friendly_reason(category)))
    elif stage == "cancelling":
        lines.append("اگه نشد متوقفش کنم، فایلش میاد.")
    elif detail:
        lines.append(escape_capped(detail, raw_limit=120, escaped_limit=300))
    if stage not in ("failed", "cancelled", "interrupted"):
        bar_percent = percent if stage in ("downloading", "uploading") else None
        lines.append(f"<code>‎{progress_bar(stage, finished, total, bar_percent)}</code>")
    return "\n".join(lines)


def aggregate_done_text(row: QueueRow, failed_titles: list[str] | None = None) -> str:
    """Album/playlist terminal card: replaces the progress card in place."""
    counts = row.counts
    title = escape_capped(row.parent.title, raw_limit=60, escaped_limit=180) or escape(
        f"لینک {kind_label(row.parent.request_type)}"
    )
    bad = counts.failed or counts.interrupted
    icon = "⚠️" if bad else "✅"
    if counts.cancelled and not counts.completed and not bad:
        icon = "⚠️"
        headline = f"{icon} <b>«{title}» لغو شد</b>"
    else:
        headline = f"{icon} <b>«{title}» تموم شد</b>"
    lines = [headline, counts_line(counts)]
    if failed_titles:
        shown = "، ".join(
            escape_capped(clean_name(t, "بدون اسم"), raw_limit=40, escaped_limit=120)
            for t in failed_titles[:5]
        )
        extra = len(failed_titles) - 5
        lines.append("نشد: " + shown + (f" و {fa_num(extra)} تای دیگه" if extra > 0 else ""))
    return "\n".join(lines)


def terminal_summary_text(
    row: QueueRow,
    *,
    category: str | None = None,
    card_ok: bool = True,
    failed_titles: list[str] | None = None,
) -> str:
    """The ONE fresh terminal summary (edits are silent, so this notifies).

    Always distinct from the card text - never an identical duplicate.  When
    the card itself could not be edited (``card_ok=False``) the summary
    carries the reason itself and the caller puts the retry button here.
    """
    parent = row.parent
    counts = row.counts
    title = escape_capped(parent.title, raw_limit=60, escaped_limit=180) or escape(
        f"لینک {kind_label(parent.request_type)}"
    )
    if counts.total > 1:
        bad = counts.failed or counts.interrupted
        icon = "⚠️" if bad or parent.status == JobStatus.CANCELLED else "✅"
        verb = "لغو شد" if parent.status == JobStatus.CANCELLED and not counts.completed else "تموم شد"
        text = f"{icon} {kind_label(parent.request_type)} «{title}» {verb}: {counts_line(counts)}."
        if card_ok:
            text += " جزئیات روی کارت بالاست."
        elif failed_titles:
            shown = "، ".join(
                escape_capped(clean_name(t, "بدون اسم"), raw_limit=40, escaped_limit=120)
                for t in failed_titles[:5]
            )
            text += f" نشد: {shown}."
        return text
    if parent.status == JobStatus.INTERRUPTED:
        text = f"⚠️ «{title}» وسط کار قطع شد و ناتموم موند."
    else:
        text = f"❌ «{title}» نشد رسید."
    if card_ok:
        text += " دلیلش روی کارت بالاست؛ از همون‌جا دوباره تلاش کن."
    else:
        text += f" {escape(friendly_reason(category or parent.error_category))}"
    return text


# ---------------------------------------------------------------------------
# static texts
# ---------------------------------------------------------------------------

DENIAL_TEXT = "🔒 این ربات خصوصیه."

START_TEXT = (
    "🎧 <b>سلام! لینک آهنگ رو بفرست، فایلش رو تحویل بگیر.</b>\n"
    "تک‌آهنگ، آلبوم و پلی‌لیست قبول می‌کنم — آلبوم و پلی‌لیست رو ترک‌به‌ترک می‌فرستم.\n\n"
    "ربات خصوصیه و فقط مدیر ربات و کسایی که خودش اضافه کرده بهش دسترسی دارن؛ "
    "به هیچ سرویس موزیکی وابسته نیست. فقط چیزی رو بگیر که اجازه‌ی گرفتنش رو داری."
)


def help_text(link_labels: tuple[str, ...], metadata_ready: bool) -> str:
    labels = "، ".join(
        escape_capped(label, raw_limit=40, escaped_limit=120) for label in link_labels
    ) or "فعلاً هیچی شناسایی نشده"
    lines = []
    if not metadata_ready:
        lines.append("⚠️ هنوز افزونه‌های دانلود روی سرور نصب نیستن — لینک‌ها فعلاً باز نمی‌شن.\n")
    lines += [
        "📋 <b>راهنما</b>",
        "یه لینک بفرست، همین. یه کارت میاد که مرحله‌به‌مرحله نشون می‌ده کجای کاریم: "
        "باز کردن لینک، دانلود و ارسال، با درصد واقعی هر مرحله.",
        "هر پیام فقط <b>یه</b> لینک؛ آلبوم و پلی‌لیست (تا ۵۰ ترک) ترک‌به‌ترک میان.",
        "",
        f"<b>لینک‌هایی که می‌شناسم:</b> {labels}",
        "",
        "<b>دستورها</b>",
        "/start — شروع و معرفی",
        "/help — همین راهنما",
        "/queue — صف و کارهای در حال انجام",
        "/history — کارهای قبلی",
        "/settings — کیفیت صدا",
        "/cancel — لغو (دکمه‌ی روی کارت یا صف راحت‌تره)",
        "",
        "ربات خصوصیه و به هیچ سرویسی وابسته نیست؛ فقط برای چیزی ازش استفاده کن که اجازه‌ی گرفتنش رو داری.",
    ]
    return "\n".join(lines)


def unsupported_link_text() -> str:
    return "❌ این لینک رو نمی‌شناسم. لیست لینک‌های پشتیبانی‌شده توی راهنماست."


def multiple_links_text() -> str:
    return "⚠️ هر پیام فقط <b>یه لینک</b> — توی پیامت چندتا پیدا کردم. دونه‌دونه بفرستشون."


def no_link_text() -> str:
    return "📋 من فقط لینک آهنگ می‌فهمم. یه لینک بفرست، یا راهنما رو ببین."


def unknown_command_text() -> str:
    return "📋 این دستور رو نمی‌شناسم. یه لینک آهنگ بفرست، یا راهنما رو ببین."


def non_text_text() -> str:
    return "📋 این رو نمی‌فهمم — من فقط لینک آهنگ می‌گیرم. لینکش رو بفرست، یا راهنما رو ببین."


# ---------------------------------------------------------------------------
# dynamic texts
# ---------------------------------------------------------------------------


def cancel_usage_text() -> str:
    return "⚠️ برای لغو، از صف دکمه‌ی «لغو کن» رو بزن — راحت‌تره."


def cancel_result_text(result) -> str:
    title = escape_capped(getattr(result, "title", ""), raw_limit=60, escaped_limit=180)
    name = f"«{title}»" if title else "کارت"
    if result.status == "not_found":
        return "❌ چنین کاری پیدا نکردم (یا مال تو نیست که لغوش کنی)."
    if result.status == "not_cancellable":
        return f"⚠️ {name} قبلاً تموم شده — چیزی برای لغو نیست."
    if result.status == "cancelled":
        return f"✅ {name} لغو شد."
    return (
        f"⚠️ {name}: مونده‌ها لغو شدن؛ اونی که در حال دانلوده رو هم "
        "سعی می‌کنم نگه دارم، ولی اگه نشد خودش تموم می‌شه و می‌رسه."
    )


def cancel_brief_text(result) -> str:
    if result.status == "not_found":
        return "پیدا نشد."
    if result.status == "not_cancellable":
        return "قبلاً تموم شده."
    if result.status == "cancelled":
        return "لغو شد."
    return "دارم لغوش می‌کنم…"


def limit_text(active: int, maximum: int) -> str:
    return (
        f"⏳ همین الان {fa_num(active)} تا کار فعال داری (سقفش {fa_num(maximum)} تاست). "
        "بذار یکیش تموم شه، بعد لینک رو دوباره بفرست."
    )


def global_limit_text(maximum: int) -> str:
    return f"⏳ صف دانلود سرور پره ({fa_num(maximum)} تا مورد توی صفه). یه کم بعد دوباره تلاش کن."


def status_word(status: JobStatus) -> str:
    return {
        JobStatus.QUEUED: "توی صف",
        JobStatus.RUNNING: "در حال انجام",
        JobStatus.COMPLETED: "تموم‌شده",
        JobStatus.FAILED: "نشد",
        JobStatus.CANCELLED: "لغوشده",
        JobStatus.INTERRUPTED: "ناتموم",
    }[status]


def _row_line(row: QueueRow, now: float | None = None) -> str:
    parent = row.parent
    title = escape_capped(parent.title, raw_limit=48, escaped_limit=110) or escape(
        f"لینک {kind_label(parent.request_type)}"
    )
    icon = {
        JobStatus.QUEUED: "⏳",
        JobStatus.RUNNING: "📥",
        JobStatus.COMPLETED: "✅",
        JobStatus.FAILED: "❌",
        JobStatus.CANCELLED: "⚠️",
        JobStatus.INTERRUPTED: "⚠️",
    }[parent.status]
    bits = [f"{icon} «{title}»", status_word(parent.status)]
    if row.counts.total:
        bits.append(counts_line(row.counts))
    bits.append(relative_time(parent.created_at, now))
    return " · ".join(bits)


def queue_text(rows: list[QueueRow], now: float | None = None) -> str:
    if not rows:
        return "⏳ <b>صف تو</b>\nصفت خالیه. یه لینک آهنگ بفرست تا شروع کنیم."
    lines = ["⏳ <b>صف تو</b>"] + [_row_line(r, now) for r in rows]
    lines.append("\nبرای لغو، دکمه‌ی «لغو کن» رو بزن.")
    return "\n".join(lines)


def history_text(rows: list[QueueRow], now: float | None = None) -> str:
    if not rows:
        return "🕘 <b>کارهای اخیرت</b>\nهنوز چیزی نگرفتی — کارهای تموم‌شده این‌جا میان."
    return "\n".join(["🕘 <b>کارهای اخیرت</b>"] + [_row_line(r, now) for r in rows])


_QUALITY_NOTES = {
    "HI_RES_LOSSLESS": "بالاترین کیفیت، فایل سنگین‌تر",
    "HI_RES": "کیفیت خیلی بالا",
    "LOSSLESS": "کیفیت اصلی، بدون افت",
    "HIGH": "کیفیت بالا، سبک‌تر",
    "LOW": "سبک‌ترین، برای نت ضعیف",
    "DOLBY_ATMOS": "صدای فضایی",
}


def settings_text(prefs: dict[str, str], qualities: tuple[str, ...] = ()) -> str:
    current = prefs.get("quality", "LOSSLESS")
    lines = [
        "⚙️ <b>کیفیت صدا</b>",
        f"الان: <b>{escape(quality_label(current))}</b>",
        "",
    ]
    for quality in qualities or tuple(QUALITY_LABELS):
        note = _QUALITY_NOTES.get(quality, "")
        lines.append(f"• {escape(quality_label(quality))}" + (f" — {note}" if note else ""))
    lines += ["", "برای عوض کردنش یه دکمه رو بزن؛ روی کارهای بعدی اعمال می‌شه."]
    return "\n".join(lines)


def upload_caption(
    item: ItemJob,
    quality: str = "",
    outcome: DownloadOutcome | None = None,
    parent: ParentJob | None = None,
    total_items: int = 0,
) -> str:
    """Caption: bold title, album/track/duration when known, FLAC · مگ."""
    title = escape_capped(item.title, raw_limit=120, escaped_limit=320) or "بدون اسم"
    performer = escape_capped(item.performer, raw_limit=80, escaped_limit=200)
    lines = [f"<b>{title}</b>" + (f" — {performer}" if performer else "")]
    meta: list[str] = []
    if parent is not None and total_items > 1:
        album = escape_capped(parent.title, raw_limit=80, escaped_limit=200)
        if album and clean_name(parent.title) != clean_name(item.title):
            meta.append(f"{kind_label(parent.request_type)} «{album}»")
        meta.append(f"ترک {fa_num(item.item_index + 1)} از {fa_num(total_items)}")
    duration = format_duration(item.duration_s)
    if duration:
        meta.append(duration)
    if meta:
        lines.append(" · ".join(meta))
    file_bits: list[str] = []
    if outcome is not None and outcome.file_format:
        fmt = re.sub(r"[^A-Za-z0-9]", "", outcome.file_format)[:10].upper()
        if fmt:
            file_bits.append(fmt)
    if outcome is not None and outcome.file_size:
        file_bits.append(format_mb(outcome.file_size))
    if file_bits:
        lines.append(" · ".join(file_bits))
    return truncate_html("\n".join(lines), 1024)


# ---------------------------------------------------------------------------
# keyboards
# ---------------------------------------------------------------------------


def nav_keyboard(
    owner_id: int | None = None, chat_id: int | None = None
) -> InlineKeyboardMarkup:
    """Page navigation, present on every page; edits in place."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="راهنما", callback_data=callback_data_for_nav("help", owner_id, chat_id)),
                InlineKeyboardButton(text="تنظیمات", callback_data=callback_data_for_nav("settings", owner_id, chat_id)),
            ],
            [
                InlineKeyboardButton(text="صف", callback_data=callback_data_for_nav("queue", owner_id, chat_id)),
                InlineKeyboardButton(text="سابقه", callback_data=callback_data_for_nav("history", owner_id, chat_id)),
            ],
        ]
    )


def _with_nav(
    rows: list[list[InlineKeyboardButton]],
    owner_id: int | None,
    chat_id: int | None,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=rows + nav_keyboard(owner_id, chat_id).inline_keyboard
    )


def start_keyboard(
    owner_id: int | None = None, chat_id: int | None = None
) -> InlineKeyboardMarkup:
    return nav_keyboard(owner_id, chat_id)


def help_action_keyboard(
    owner_id: int | None = None, chat_id: int | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="راهنما رو ببین", callback_data=callback_data_for_nav("help", owner_id, chat_id))]
        ]
    )


def queue_action_keyboard(
    owner_id: int | None = None, chat_id: int | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="صف رو ببین", callback_data=callback_data_for_nav("queue", owner_id, chat_id))]
        ]
    )


def card_keyboard(
    stage: str,
    parent_id: str,
    total: int = 0,
    *,
    category: str | None = None,
    owner_id: int | None = None,
    chat_id: int | None = None,
) -> InlineKeyboardMarkup | None:
    """Buttons on the status card itself (cancel while active, retry when
    terminally failed/interrupted - never on a duplicate message)."""
    if stage in ("queued", "resolving", "downloading") or (stage == "uploading" and total > 1):
        label = "بقیه رو لغو کن" if total > 1 else "لغو کن"
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=callback_data_for_parent(parent_id))]
            ]
        )
    if stage in ("failed", "interrupted"):
        if category in NON_RETRYABLE_CATEGORIES:
            if owner_id is not None and chat_id is not None:
                return help_action_keyboard(owner_id, chat_id)
            return None
        return retry_keyboard(parent_id)
    return None


def retry_keyboard(parent_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="دوباره تلاش کن", callback_data=callback_data_for_retry(parent_id))]
        ]
    )


def settings_keyboard(
    qualities: tuple[str, ...],
    current: str,
    owner_id: int | None = None,
    chat_id: int | None = None,
) -> InlineKeyboardMarkup:
    """One quality per row, Persian labels, ✓ on the current one, plus nav."""
    rows = [
        [
            InlineKeyboardButton(
                text=("✓ " if quality == current else "") + quality_label(quality),
                callback_data=callback_data_for_pref("quality", quality, owner_id, chat_id),
            )
        ]
        for quality in qualities
    ]
    return _with_nav(rows, owner_id, chat_id)


def queue_keyboard(
    rows: list[QueueRow],
    owner_id: int | None = None,
    chat_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Cancel buttons (queued *and* running), refresh always, plus nav."""
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        active = row.counts.queued + row.counts.running
        if active > 0 or (row.parent.status in (JobStatus.QUEUED, JobStatus.RUNNING) and row.counts.total == 0):
            title = _truncate_raw(clean_name(row.parent.title), 24) or f"لینک {kind_label(row.parent.request_type)}"
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"لغو کن: «{title}»",
                        callback_data=callback_data_for_parent(row.parent.id),
                    )
                ]
            )
    buttons.append(
        [InlineKeyboardButton(text="تازه‌سازی", callback_data=callback_data_for_refresh("queue", owner_id, chat_id))]
    )
    return _with_nav(buttons, owner_id, chat_id)


def history_keyboard(
    rows: list[QueueRow],
    owner_id: int | None = None,
    chat_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Retry buttons for failed/interrupted rows, refresh always, plus nav."""
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        if row.parent.status in (JobStatus.FAILED, JobStatus.INTERRUPTED):
            if row.parent.error_category in NON_RETRYABLE_CATEGORIES and row.counts.total == 0:
                continue
            title = _truncate_raw(clean_name(row.parent.title), 24) or f"لینک {kind_label(row.parent.request_type)}"
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"دوباره تلاش کن: «{title}»",
                        callback_data=callback_data_for_retry(row.parent.id),
                    )
                ]
            )
    buttons.append(
        [InlineKeyboardButton(text="تازه‌سازی", callback_data=callback_data_for_refresh("history", owner_id, chat_id))]
    )
    return _with_nav(buttons, owner_id, chat_id)


# ---------------------------------------------------------------------------
# safe upload filename (byte-capped)
# ---------------------------------------------------------------------------

_UNSAFE_FILENAME = re.compile(r'[\\/*?:"<>|\x00-\x1f\x7f]')
_FILENAME_BYTE_CAP = 180


def _truncate_bytes(text: str, byte_cap: int) -> str:
    encoded = text.encode("utf-8", "ignore")
    if len(encoded) <= byte_cap:
        return text
    return encoded[:byte_cap].decode("utf-8", "ignore").rstrip(" .")


def upload_filename(item: ItemJob, outcome: DownloadOutcome) -> str:
    title = clean_name(item.title, "بدون اسم")
    performer = clean_name(item.performer)
    stem = f"{title} - {performer}" if performer else title
    stem = _UNSAFE_FILENAME.sub("", stem).strip().strip(".") or "بدون اسم"
    stem = " ".join(stem.split())
    extension = ""
    raw_ext = ""
    if outcome.file_format:
        raw_ext = outcome.file_format
    elif outcome.file_path and "." in str(outcome.file_path).rsplit("/", 1)[-1]:
        raw_ext = str(outcome.file_path).rsplit(".", 1)[-1]
    raw_ext = re.sub(r"[^A-Za-z0-9]", "", raw_ext)[:10].lower()
    if raw_ext:
        extension = "." + raw_ext
    stem = _truncate_bytes(stem, _FILENAME_BYTE_CAP - len(extension.encode()))
    stem = stem.strip().strip(".") or "بدون اسم"
    return stem + extension
