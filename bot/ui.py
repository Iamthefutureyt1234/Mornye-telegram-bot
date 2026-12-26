"""User-facing text (casual Persian), keyboards and safe formatting.

Everything rendered to users is HTML-escaped here.  Raw provider/adapter
messages NEVER reach this module's output: failures are mapped from their
error category to a friendly Persian reason.  Callback payloads are
untrusted input, parsed defensively by :func:`parse_callback_data`.
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models import DownloadOutcome, ItemJob, JobStatus, QueueRow

_URL_RE = re.compile(r"(https?://[^\s<>\"]+|spotify:[A-Za-z0-9][^\s]*)")
_TRAILING_PUNCT = ".,!?;:'\")]}>"
_CALLBACK_RE = re.compile(r"^(?P<action>[a-z]+)(?::(?P<rest>.+))?$")
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_TEHRAN = ZoneInfo("Asia/Tehran")


def escape(text: str) -> str:
    return html.escape(str(text or ""), quote=True)


def fa_num(value: int | float) -> str:
    """Persian digits for user-facing counts/sizes (ids/quality stay Latin)."""
    if isinstance(value, float):
        text = f"{value:.1f}".replace(".", "٫")
    else:
        text = str(value)
    return text.translate(_FA_DIGITS)


def extract_urls(text: str) -> list[str]:
    found = _URL_RE.findall(text or "")
    cleaned = []
    for url in found:
        url = url.rstrip(_TRAILING_PUNCT)
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


def format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, _TEHRAN).strftime("%Y-%m-%d %H:%M").translate(_FA_DIGITS)


def format_mb(size: float) -> str:
    return f"{fa_num(size / (1024 * 1024))} مگابایت"


def kind_label(kind: str) -> str:
    return {"track": "آهنگ", "album": "آلبوم", "playlist": "پلی‌لیست"}.get(kind, "لینک")


# ---------------------------------------------------------------------------
# callback payloads (untrusted input)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallbackAction:
    action: str  # cancel_parent | refresh | pref | retry_parent | nav
    arg: str | None = None
    value: str | None = None


def callback_data_for_parent(parent_id: str) -> str:
    return f"cancelp:{parent_id}"


def callback_data_for_retry(parent_id: str) -> str:
    return f"retry:{parent_id}"


def callback_data_for_refresh() -> str:
    return "refresh"


def callback_data_for_pref(key: str, value: str) -> str:
    return f"pref:{key}:{value}"


def callback_data_for_nav(target: str) -> str:
    return f"nav:{target}"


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
        return CallbackAction("refresh") if not rest else None
    if action == "nav":
        return CallbackAction("nav", arg=rest) if rest in ("help", "settings") else None
    if action == "pref":
        parts = rest.split(":", 1)
        if len(parts) != 2:
            return None
        key, value = parts[0].strip(), parts[1].strip()
        if not re.fullmatch(r"[a-z_]{1,32}", key) or not re.fullmatch(r"[A-Z0-9_]{1,32}", value):
            return None
        return CallbackAction("pref", arg=key, value=value)
    return None


# ---------------------------------------------------------------------------
# friendly failure reasons (category -> Persian; never raw provider text)
# ---------------------------------------------------------------------------

_REASONS = {
    "unsupported_link": "این لینک رو نمی‌شناسم یا پشتیبانی نمی‌شه. لینک خود آهنگ یا آلبوم رو بفرست.",
    "no_match": "برای این لینک آهنگی پیدا نکردم. شاید حذف شده یا در دسترس نیست؛ یه لینک دیگه رو امتحان کن.",
    "provider_error": "سرویس دانلود موقتاً محدودم کرده یا جواب نداد. چند دقیقه صبر کن و دوباره بفرست؛ لینکت مشکلی نداره.",
    "download_error": "دانلود نشد. دوباره امتحان کن؛ اگه باز تکرار شد، کیفیت رو از /settings پایین‌تر بیار.",
    "telegram_delivery_error": "تلگرام فایل رو قبول نکرد؛ احتمالاً حجمش زیاده. کیفیت رو از /settings پایین‌تر بیار و دوباره بفرست.",
    "file_too_large": "حجم فایل از سقف ارسال تلگرام بیشتره. کیفیت رو از /settings پایین‌تر بیار و لینک رو دوباره بفرست.",
    "cancelled": "خودت لغوش کردی.",
    "interrupted": "وسط کار قطع شد (ربات ری‌استارت شده) و خودکار دوباره تلاش نکردم که فایل تکراری نیاد.",
    "persistence_error": "یه مشکل داخلی پیش اومد؛ تقصیر لینک تو نیست. دوباره امتحان کن.",
    "internal_error": "یه مشکل داخلی پیش اومد؛ تقصیر لینک تو نیست. دوباره امتحان کن.",
}


def friendly_reason(category: str | None) -> str:
    return _REASONS.get(category or "", "دانلود نشد. دوباره امتحان کن.")


# ---------------------------------------------------------------------------
# progress bar + status card
# ---------------------------------------------------------------------------

# stage: queued | resolving | downloading | uploading | done | failed |
#        cancelled | interrupted | cancelling
_STAGE_BAR = {
    "queued": "▱ ▱ ▱",
    "resolving": "◐ ▱ ▱",
    "downloading": "▰ ◐ ▱",
    "uploading": "▰ ▰ ◐",
    "cancelling": "▰ ◐ ▱",
    "done": "▰ ▰ ▰",
}


def progress_bar(stage: str, finished: int = 0, total: int = 0) -> str:
    """Honest bar: stage cells for one track, real counts for albums.

    Mornye reports no percentage, so none is invented.
    """
    if total > 1:
        filled = round(10 * min(finished, total) / total)
        return "▰" * filled + "▱" * (10 - filled)
    return _STAGE_BAR.get(stage, "▱ ▱ ▱")


def _truncate(text: str, limit: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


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
) -> str:
    """The one status card per parent job, edited in place."""
    name = _truncate(title) or (f"لینک {kind_label(kind)}" if kind in ("track","album","playlist") else "لینک آهنگ")
    if performer and total <= 1:
        name = f"{name} — {_truncate(performer, 40)}"
    headline = {
        "queued": "⏳ لینکت رسید، تو صفی",
        "resolving": "🔎 دارم لینک رو باز می‌کنم…",
        "downloading": "⬇️ دارم دانلودش می‌کنم…" if total <= 1 else "⬇️ دارم آلبوم رو می‌گیرم…",
        "uploading": "⬆️ دانلود شد، دارم می‌فرستمش…",
        "cancelling": "✕ دارم لغوش می‌کنم…",
        "done": "✅ تموم شد، بفرما",
        "failed": "❌ نشد بگیرمش",
        "cancelled": "✕ لغو شد",
        "interrupted": "⚠️ وسط کار قطع شد",
    }.get(stage, "⏳ تو صفی")
    lines = [f"<b>{headline}</b>", escape(name)]
    if total > 1 and stage in ("downloading", "uploading", "done", "failed"):
        lines.append(f"{fa_num(finished)} از {fa_num(total)} ترک تموم شده")
        if current_title and stage in ("downloading", "uploading"):
            lines.append(f"الان: {escape(_truncate(current_title))}")
    if stage in ("failed", "interrupted"):
        lines.append(escape(friendly_reason(category)))
    elif stage == "cancelling":
        lines.append("اگه نشد متوقفش کنم، فایلش میاد.")
    elif detail:
        lines.append(escape(detail))
    if stage not in ("failed", "cancelled", "interrupted"):
        lines.append(f"<code>‎{progress_bar(stage, finished, total)}</code>")
    return "\n".join(lines)


def card_keyboard(stage: str, parent_id: str, total: int = 0) -> InlineKeyboardMarkup | None:
    if stage in ("queued", "resolving", "downloading") or (stage == "uploading" and total > 1):
        label = "✕ لغو بقیه" if total > 1 else "✕ لغو"
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=callback_data_for_parent(parent_id))]]
        )
    return None


def retry_keyboard(parent_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="↻ تلاش دوباره", callback_data=callback_data_for_retry(parent_id))]]
    )


# ---------------------------------------------------------------------------
# static texts
# ---------------------------------------------------------------------------

DENIAL_TEXT = "⛔ این ربات خصوصیه و تو دسترسی نداری."

START_TEXT = (
    "🎧 <b>سلام! لینک آهنگ رو بفرست، فایلش رو تحویل بگیر.</b>\n"
    "تک‌آهنگ، آلبوم و پلی‌لیست قبول می‌کنم — آلبوم و پلی‌لیست رو ترک‌به‌ترک می‌فرستم.\n\n"
    "<blockquote expandable>این ربات خصوصیه و روی سرور شخصی اجرا می‌شه؛ فقط کسایی که مدیر "
    "اضافه‌شون کرده می‌تونن استفاده کنن. کارها و سابقه فقط روی همون سرور ذخیره می‌شن و "
    "فایل دانلودشده بعد از ارسال پاک می‌شه. ربات مستقله و به Mornye یا هیچ سرویس موزیکی "
    "وابسته نیست؛ رعایت قانون و قوانین سرویس‌ها با خودت و مدیر ربانه.</blockquote>"
)


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="📖 راهنما", callback_data=callback_data_for_nav("help")),
            InlineKeyboardButton(text="⚙️ تنظیمات", callback_data=callback_data_for_nav("settings")),
        ]]
    )


def help_text(link_labels: tuple[str, ...], metadata_ready: bool) -> str:
    labels = "، ".join(escape(label) for label in link_labels) or "فعلاً هیچی شناسایی نشده"
    lines = []
    if not metadata_ready:
        lines.append("⚠️ هنوز افزونه‌های Mornye روی سرور نصب نیست — لینک‌ها فعلاً باز نمی‌شن.\n")
    lines += [
        "<b>چطور کار می‌کنه</b>",
        "یه لینک بفرست، همین. یه کارت میاد که مرحله‌به‌مرحله نشون می‌ده کجای کاریم: "
        "باز کردن لینک، دانلود، ارسال. درصد نشون نمی‌دم چون منبع درصد نمی‌ده؛ الکی هم نمی‌سازم.",
        "هر پیام فقط <b>یه</b> لینک؛ آلبوم و پلی‌لیست ترک‌به‌ترک میان.",
        "",
        f"<b>لینک‌هایی که می‌شناسم:</b> {labels}",
        "",
        "<b>دستورها</b>",
        "/start — شروع و معرفی",
        "/queue — صف و کارهای در حال انجام",
        "/settings — کیفیت صدا",
        "/history — کارهای قبلی",
        "/cancel — لغو (دکمه روی خود کارت راحت‌تره)",
        "",
        "ربات خصوصیه و به Mornye یا هیچ سرویسی وابسته نیست؛ فقط برای چیزی ازش استفاده کن که اجازه‌ی گرفتنش رو داری.",
    ]
    return "\n".join(lines)


def unsupported_link_text() -> str:
    return "این لینک رو نمی‌شناسم. لیست لینک‌های پشتیبانی‌شده توی /help هست."


def multiple_links_text() -> str:
    return "هر پیام فقط <b>یه لینک</b> — توی پیامت چندتا پیدا کردم."


def no_link_text() -> str:
    return "من فقط لینک آهنگ می‌فهمم. یه لینک بفرست، یا /help رو بزن."


# ---------------------------------------------------------------------------
# dynamic texts
# ---------------------------------------------------------------------------


def ack_text(job_id: str, kind: str) -> str:
    return card_text("queued", kind=kind)


def expansion_queued_text(kind: str, title: str, count: int) -> str:
    return card_text("downloading", title=title, kind=kind, total=count)


def item_terminal_text(item: ItemJob, status: JobStatus) -> str:
    if status == JobStatus.CANCELLED:
        return f"✕ «{escape(item.title or 'بدون عنوان')}» لغو شد."
    return f"⚠️ «{escape(item.title or 'بدون عنوان')}» {friendly_reason('interrupted')}"


def cancel_usage_text() -> str:
    return "این‌جوری بزن: /cancel &lt;آیدی کار&gt; — آیدی رو توی /queue پیدا می‌کنی."


def cancel_result_text(result) -> str:
    job = escape(result.job_id)
    if result.status == "not_found":
        return "چنین کاری پیدا نکردم (یا مال تو نیست که لغوش کنی)."
    if result.status == "not_cancellable":
        return f"کار <code>{job}</code> قبلاً تموم شده — چیزی برای لغو نیست."
    if result.status == "cancelled":
        return f"کار <code>{job}</code> لغو شد."
    return (
        f"کار <code>{job}</code>: مونده‌ها لغو شدن؛ اونی که در حال دانلوده رو هم "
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
        f"همین الان {fa_num(active)} تا کار فعال داری (سقفش {fa_num(maximum)} تاست). "
        "بذار یکیش تموم شه، بعد لینک رو دوباره بفرست."
    )


def global_limit_text(maximum: int) -> str:
    return f"صف دانلود سرور پره ({fa_num(maximum)} تا مورد توی صفه). یه کم بعد دوباره امتحان کن."


def status_word(status: JobStatus) -> str:
    return {
        JobStatus.QUEUED: "توی صف",
        JobStatus.RUNNING: "در حال انجام",
        JobStatus.COMPLETED: "تموم‌شده",
        JobStatus.FAILED: "ناموفق",
        JobStatus.CANCELLED: "لغوشده",
        JobStatus.INTERRUPTED: "ناتموم",
    }[status]


def _row_line(row: QueueRow, with_date: bool = False) -> str:
    parent = row.parent
    title = escape(_truncate(parent.title)) or escape(parent.url.split("//", 1)[-1][:40])
    icon = {
        JobStatus.QUEUED: "⏳", JobStatus.RUNNING: "⬇️", JobStatus.COMPLETED: "✅",
        JobStatus.FAILED: "❌", JobStatus.CANCELLED: "✕", JobStatus.INTERRUPTED: "⚠️",
    }[parent.status]
    prefix = f"{format_ts(parent.created_at)} " if with_date else ""
    return (
        f"{icon} {prefix}«{title}» · {status_word(parent.status)} · {row.counts.as_line()} "
        f"<code>{escape(parent.id)}</code>"
    )


def queue_text(rows: list[QueueRow]) -> str:
    if not rows:
        return "صفت خالیه. یه لینک آهنگ بفرست تا شروع کنیم."
    lines = ["<b>صف تو</b>"] + [_row_line(r) for r in rows]
    lines.append("\nبرای لغو، دکمه‌ها رو بزن یا /cancel &lt;آیدی کار&gt;.")
    return "\n".join(lines)


def history_text(rows: list[QueueRow]) -> str:
    if not rows:
        return "هنوز چیزی نگرفتی — کارهای تموم‌شده این‌جا میان."
    return "\n".join(["<b>کارهای اخیرت</b>"] + [_row_line(r, True) for r in rows])


def settings_text(prefs: dict[str, str]) -> str:
    current = prefs.get("quality", "LOSSLESS")
    return (
        "<b>کیفیت صدا</b>\n"
        f"الان: <b>{escape(current)}</b>\n\n"
        "برای عوض کردنش یه دکمه رو بزن؛ روی کارهای بعدی اعمال می‌شه. "
        "LOSSLESS کیفیت اصلی و بدون افته، HI_RES از اون هم بالاتره و HIGH و LOW سبک‌ترن."
    )


def upload_caption(item: ItemJob, quality: str, outcome: DownloadOutcome | None = None) -> str:
    title = escape(item.title or "بدون عنوان")
    performer = escape(item.performer or "خواننده نامشخص")
    bits = [f"{title} — {performer}"]
    if outcome is not None and outcome.file_format:
        bits.append(escape(outcome.file_format.upper()))
    if outcome is not None and outcome.file_size:
        bits.append(format_mb(outcome.file_size))
    else:
        bits.append(f"[{escape(quality)}]")
    return " · ".join(bits)


def item_failed_text(item: ItemJob, category: str | None = None) -> str:
    return f"❌ نشد: «{escape(item.title or 'بدون عنوان')}» — {friendly_reason(category)}"


def delivery_failed_text(item: ItemJob, category: str | None = "telegram_delivery_error") -> str:
    return (
        f"«{escape(item.title or 'بدون عنوان')}» دانلود شد، ولی نتونستم توی تلگرام بفرستمش. "
        f"{friendly_reason(category)}"
    )


def aggregate_done_text(row: QueueRow, failed_titles: list[str] | None = None) -> str:
    counts = row.counts
    title = escape(_truncate(row.parent.title)) or "درخواستت"
    parts = []
    if counts.completed:
        parts.append(f"{fa_num(counts.completed)} تا رسید")
    if counts.failed:
        parts.append(f"{fa_num(counts.failed)} تا نشد")
    if counts.cancelled:
        parts.append(f"{fa_num(counts.cancelled)} تا لغو شد")
    if counts.interrupted:
        parts.append(f"{fa_num(counts.interrupted)} تا ناتموم موند")
    icon = "✅" if not (counts.failed or counts.interrupted) else "⚠️"
    lines = [f"{icon} «{title}» تموم شد: " + "، ".join(parts or ["چیزی نرسید"])]
    if failed_titles:
        shown = "، ".join(escape(_truncate(t, 40)) for t in failed_titles[:5])
        extra = len(failed_titles) - 5
        lines.append("نشد: " + shown + (f" و {fa_num(extra)} تای دیگه" if extra > 0 else ""))
    return "\n".join(lines)


def interrupted_notice_text() -> str:
    return (
        "⚠️ دفعه‌ی قبل ربات وسط کار خاموش شده و بعضی کارهات ناتموم موندن؛ "
        "خودکار دوباره تلاش نکردم که فایل تکراری نیاد."
    )


# ---------------------------------------------------------------------------
# keyboards
# ---------------------------------------------------------------------------


def settings_keyboard(qualities: tuple[str, ...], current: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=("✓ " if quality == current else "") + quality,
            callback_data=callback_data_for_pref("quality", quality),
        )
        for quality in qualities
    ]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def queue_keyboard(rows: list[QueueRow]) -> InlineKeyboardMarkup | None:
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        if row.counts.queued > 0 or (row.parent.status == JobStatus.QUEUED and row.counts.total == 0):
            title = _truncate(row.parent.title, 24) or kind_label(row.parent.request_type)
            buttons.append([
                InlineKeyboardButton(
                    text=f"✕ لغو «{title}»",
                    callback_data=callback_data_for_parent(row.parent.id),
                )
            ])
    if not buttons:
        return None
    buttons.append([InlineKeyboardButton(text="↻ تازه‌سازی", callback_data=callback_data_for_refresh())])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------------------------------------------------------------------------
# safe upload filename
# ---------------------------------------------------------------------------

_UNSAFE_FILENAME = re.compile(r'[\\/*?:"<>|\x00-\x1f]')


def upload_filename(item: ItemJob, outcome: DownloadOutcome) -> str:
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
