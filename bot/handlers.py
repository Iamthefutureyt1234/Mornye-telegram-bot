"""aiogram routers: commands, link submission and callback handling.

Everything Telegram-specific stays here.  Handlers:

- only call the :class:`~bot.service.JobService` (never the repository,
  adapter or worker directly);
- never run a download inline - submission is acknowledged immediately and
  the background worker does the work;
- repeat authorization and ownership checks inside callback handlers,
  because callback payloads are untrusted input.  Page callbacks are bound
  to (owner, chat); parent callbacks are verified against the job row
  (owner + chat, or the owner's private chat from queue/history).  A
  cross-chat / foreign tap gets a generic toast and no edit - shared group
  messages never leak another user's queue/settings/history;
- answer every callback exactly once, and debounce/dedupe callback edits
  per message (first edit immediate, bursts coalesced to the latest).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import CallbackQuery, Message

from bot import ui
from bot.config import AppConfig
from bot.service import CancelOutcome, JobService, SubmitResult

logger = logging.getLogger(__name__)

GENERIC_DENY_TOAST = "این دکمه برای تو نیست."


class AddressedToBotFilter(BaseFilter):
    """Private chats always pass; in groups only replies to the bot and
    commands explicitly addressed to it (``/cmd@botname``) pass."""

    async def __call__(self, message: Message, bot: Bot) -> bool:
        if message.chat is None:
            return False
        if message.chat.type == "private":
            return True
        reply = message.reply_to_message
        if reply and reply.from_user and reply.from_user.id == bot.id:
            return True
        text = (message.text or "").strip()
        if text.startswith("/") and "@" in text.split()[0]:
            addressed = text.split()[0].split("@", 1)[1].lower()
            try:
                me = await bot.me()
            except Exception:
                return False
            return bool(me.username) and addressed == me.username.lower()
        return False


class _FallbackFilter(BaseFilter):
    """Unknown commands and non-text messages (link text is handled earlier)."""

    async def __call__(self, message: Message) -> bool:
        if not message.text:
            return True
        return message.text.strip().startswith("/")


class _CallbackEditor:
    """Debounced/deduped edits for callback-driven pages, per message."""

    def __init__(
        self,
        *,
        interval: float = 0.7,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._state: dict[tuple[int, int], dict] = {}

    async def edit(self, message: Message | None, text: str, reply_markup=None) -> str:
        if message is None or getattr(message, "edit_text", None) is None:
            return "failed"
        key = (message.chat.id, message.message_id)
        digest = hashlib.sha256(
            (text + (reply_markup.model_dump_json() if reply_markup else "")).encode()
        ).hexdigest()
        state = self._state.setdefault(
            key, {"last_at": 0.0, "digest": "", "pending": None, "task": None}
        )
        if digest == state["digest"] or (
            state["pending"] is not None and state["pending"][0] == digest
        ):
            return "deduped"
        now = self._clock()
        if not state["last_at"] or now - state["last_at"] >= self._interval:
            return await self._do_edit(message, text, reply_markup, state, digest)
        # Burst: coalesce to the latest content after the interval.
        state["pending"] = (digest, text, reply_markup)
        if state["task"] is None or state["task"].done():
            delay = self._interval - (now - state["last_at"])

            async def later() -> None:
                try:
                    await self._sleep(max(0.0, delay))
                except asyncio.CancelledError:
                    return
                pending = state["pending"]
                state["pending"] = None
                state["task"] = None
                if pending is not None:
                    await self._do_edit(message, pending[1], pending[2], state, pending[0])

            state["task"] = asyncio.create_task(later())
        return "deferred"

    async def _do_edit(self, message, text, reply_markup, state, digest) -> str:
        try:
            await message.edit_text(
                ui.truncate_html(text, 4096), parse_mode="HTML", reply_markup=reply_markup
            )
        except Exception:
            logger.debug("callback edit failed", exc_info=True)
            return "failed"
        state["last_at"] = self._clock()
        state["digest"] = digest
        return "edited"


async def _page(service: JobService, target: str, user_id: int, chat_id: int):
    """Render one nav page (text, markup) bound to this owner+chat."""
    if target == "start":
        return ui.START_TEXT, ui.start_keyboard(user_id, chat_id)
    if target == "help":
        return (
            ui.help_text(service.link_labels(), service.metadata_ready()),
            ui.nav_keyboard(user_id, chat_id),
        )
    if target == "settings":
        prefs, qualities = await service.settings(user_id)
        return (
            ui.settings_text(prefs, qualities),
            ui.settings_keyboard(qualities, prefs.get("quality", "LOSSLESS"), user_id, chat_id),
        )
    if target == "history":
        rows = await service.history_rows(user_id)
        return ui.history_text(rows), ui.history_keyboard(rows, user_id, chat_id)
    rows = await service.queue_rows(user_id)
    return ui.queue_text(rows), ui.queue_keyboard(rows, user_id, chat_id)


def build_dispatcher(
    cfg: AppConfig,
    service: JobService,
    cards=None,
    notifier=None,
    *,
    callback_edit_interval: float = 0.7,
) -> Dispatcher:
    """Assemble the dispatcher with access control and all routers."""
    from bot.middleware import AccessMiddleware

    dp = Dispatcher()
    dp.update.outer_middleware(AccessMiddleware(cfg))
    editor = _CallbackEditor(interval=callback_edit_interval)
    dp.include_router(_commands_router(service, notifier))
    dp.include_router(_links_router(service, cards))
    dp.include_router(_fallback_router())
    dp.include_router(_callbacks_router(cfg, service, cards, notifier, editor))
    return dp


# ---------------------------------------------------------------------------
# /start /help /settings /queue /history /cancel
# ---------------------------------------------------------------------------


def _commands_router(service: JobService, notifier=None) -> Router:
    router = Router(name="commands")

    async def send_page(message: Message, target: str, user_id: int) -> None:
        text, markup = await _page(service, target, user_id, message.chat.id)
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    @router.message(Command("start"))
    async def cmd_start(message: Message, user_id: int) -> None:
        await send_page(message, "start", user_id)

    @router.message(Command("help"))
    async def cmd_help(message: Message, user_id: int) -> None:
        await send_page(message, "help", user_id)

    @router.message(Command("settings"))
    async def cmd_settings(message: Message, user_id: int) -> None:
        await send_page(message, "settings", user_id)

    @router.message(Command("queue"))
    async def cmd_queue(message: Message, user_id: int) -> None:
        await send_page(message, "queue", user_id)

    @router.message(Command("history"))
    async def cmd_history(message: Message, user_id: int) -> None:
        await send_page(message, "history", user_id)

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, command: CommandObject, user_id: int) -> None:
        job_id = (command.args or "").strip()
        markup = ui.queue_action_keyboard(user_id, message.chat.id)
        if not job_id:
            await message.answer(ui.cancel_usage_text(), parse_mode="HTML", reply_markup=markup)
            return
        result = await service.cancel(user_id, job_id)
        await message.answer(ui.cancel_result_text(result), parse_mode="HTML", reply_markup=markup)
        if notifier is not None:
            parent = await service.parent_info(job_id)
            if parent is not None:
                await notifier.notify_parent(job_id)

    return router


# ---------------------------------------------------------------------------
# plain link submission
# ---------------------------------------------------------------------------


def _links_router(service: JobService, cards=None) -> Router:
    router = Router(name="links")

    @router.message(F.text & ~F.text.startswith("/"), AddressedToBotFilter())
    async def on_link_message(message: Message, user_id: int) -> None:
        result = await service.submit(user_id, message.chat.id, message.text or "", defer_wake=True)
        if result.ok and result.job_id:
            sent = await message.answer(
                ui.card_text("queued", kind=result.kind),
                parse_mode="HTML",
                reply_markup=ui.card_keyboard("queued", result.job_id),
            )
            await service.attach_card(result.job_id, sent.message_id)
            service.wake_worker()
        else:
            text, markup = _submit_error(result, user_id, message.chat.id)
            await message.answer(text, parse_mode="HTML", reply_markup=markup)

    return router


def _submit_error(result: SubmitResult, user_id: int, chat_id: int):
    if result.reason == "multiple":
        return ui.multiple_links_text(), ui.help_action_keyboard(user_id, chat_id)
    if result.reason == "unsupported":
        return ui.unsupported_link_text(), ui.help_action_keyboard(user_id, chat_id)
    if result.reason == "limit_user":
        return ui.limit_text(result.active, result.limit), ui.queue_action_keyboard(user_id, chat_id)
    if result.reason == "limit_global":
        return ui.global_limit_text(result.limit), ui.queue_action_keyboard(user_id, chat_id)
    return ui.no_link_text(), ui.help_action_keyboard(user_id, chat_id)


# ---------------------------------------------------------------------------
# unknown commands / non-text (private, or addressed in groups)
# ---------------------------------------------------------------------------


def _fallback_router() -> Router:
    router = Router(name="fallback")

    @router.message(_FallbackFilter(), AddressedToBotFilter())
    async def on_unknown(message: Message, user_id: int) -> None:
        text = (
            ui.unknown_command_text()
            if (message.text or "").strip().startswith("/")
            else ui.non_text_text()
        )
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=ui.help_action_keyboard(user_id, message.chat.id),
        )

    return router


# ---------------------------------------------------------------------------
# callback buttons (untrusted payloads)
# ---------------------------------------------------------------------------


def _callbacks_router(cfg: AppConfig, service: JobService, cards, notifier, editor: _CallbackEditor) -> Router:
    router = Router(name="callbacks")

    @router.callback_query()
    async def on_any_callback(callback: CallbackQuery, user_id: int, is_owner: bool) -> None:
        answered = False

        async def answer(text: str) -> None:
            nonlocal answered
            if answered:
                return
            answered = True
            try:
                await callback.answer(text[:200])
            except Exception:
                logger.debug("callback answer failed", exc_info=True)

        if not cfg.is_allowed(user_id):
            await answer(ui.DENIAL_TEXT)
            return

        action = ui.parse_callback_data(callback.data)
        if action is None:
            logger.warning("malformed callback payload from user %s", user_id)
            await answer("این درخواست رو نمی‌فهمم.")
            return

        message = callback.message
        chat_id = message.chat.id if message is not None else None
        chat_type = message.chat.type if message is not None else None

        def binding_ok() -> bool:
            """Page callbacks: bound owner+chat, or legacy private-only."""
            if chat_id is None:
                return False
            if action.owner_id is not None or action.chat_id is not None:
                return action.owner_id == user_id and action.chat_id == chat_id
            return chat_type == "private" and chat_id == user_id

        async def parent_ok(parent_id: str) -> bool:
            """Parent callbacks: job owner, in the job's chat or own private."""
            parent = await service.parent_info(parent_id)
            if parent is None:
                await answer("پیدا نشد.")
                return False
            if parent.user_id != user_id or chat_id not in (parent.chat_id, user_id):
                await answer(GENERIC_DENY_TOAST)
                return False
            return True

        if action.action in ("refresh", "nav", "pref"):
            if not binding_ok():
                await answer(GENERIC_DENY_TOAST)
                return

        if action.action == "refresh":
            target = action.arg or "queue"
            text, markup = await _page(service, target, user_id, chat_id)
            await answer("تازه شد ✓")
            await editor.edit(message, text, markup)
            return

        if action.action == "nav":
            text, markup = await _page(service, action.arg or "help", user_id, chat_id)
            await answer("")
            await editor.edit(message, text, markup)
            return

        if action.action == "pref":
            if action.arg != "quality" or not action.value:
                await answer("این تنظیم در دسترس نیست.")
                return
            ok = await service.set_quality(user_id, action.value)
            if not ok:
                await answer("این گزینه این‌جا پشتیبانی نمی‌شه.")
                return
            await answer(f"کیفیت شد {ui.quality_label(action.value)} ✓")
            text, markup = await _page(service, "settings", user_id, chat_id)
            await editor.edit(message, text, markup)
            return

        if action.action == "cancel_parent":
            if not action.arg or not await parent_ok(action.arg):
                return
            result: CancelOutcome = await service.cancel(user_id, action.arg)
            await answer(ui.cancel_brief_text(result))
            if notifier is not None:
                parent = await service.parent_info(action.arg)
                if parent is not None and parent.status.value in (
                    "completed", "failed", "cancelled", "interrupted",
                ):
                    await notifier.notify_parent(action.arg)
                elif cards is not None:
                    await cards.request_render(
                        action.arg, terminal=result.status == "cancelled"
                    )
            elif cards is not None:
                await cards.request_render(action.arg, terminal=result.status == "cancelled")
            # Refresh in place only when the tapped message is the queue page;
            # a status card must not turn into the queue.
            if _is_page_message(message):
                text, markup = await _page(service, "queue", user_id, chat_id)
                await editor.edit(message, text, markup)
            return

        if action.action == "retry_parent":
            if not action.arg or not await parent_ok(action.arg):
                return
            parent = await service.parent_info(action.arg)
            outcome = await service.retry(user_id, action.arg)
            if outcome == "retried":
                await answer("دوباره رفت توی صف ✓")
                # Tapped terminal card (same chat, not a page) becomes the
                # live card again; from queue/history the page stays a page
                # and the original card in the job's chat is re-rendered.
                if message is not None and parent is not None and chat_id == parent.chat_id and not _is_page_message(message):
                    await service.attach_card(action.arg, message.message_id)
                if cards is not None:
                    cards.forget(action.arg)
                    await cards.request_render(action.arg, terminal=True)
                if _is_page_message(message):
                    text, markup = await _page(service, "history", user_id, chat_id)
                    await editor.edit(message, text, markup)
            elif outcome == "not_found":
                await answer("پیدا نشد.")
            elif outcome in ("limit_user", "limit_global"):
                await answer("صف پره، یه کم بعد دوباره بزن.")
            else:
                await answer("این کار دیگه قابل تلاش دوباره نیست.")
            return

        await answer("این درخواست رو نمی‌فهمم.")  # pragma: no cover

    return router


def _is_page_message(message: Message | None) -> bool:
    """True when the tapped message is a nav page (queue/history/settings…)
    rather than a status card, judged by its buttons."""
    markup = message.reply_markup if message is not None else None
    if markup is None:
        return False
    datas = [
        button.callback_data or ""
        for row in markup.inline_keyboard
        for button in row
    ]
    return any(
        data.startswith(("refresh", "nav:", "pref:")) for data in datas
    )
