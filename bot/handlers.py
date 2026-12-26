"""aiogram routers: commands, link submission and callback handling.

Everything Telegram-specific stays here.  Handlers:

- only call the :class:`~bot.service.JobService` (never the repository,
  adapter or worker directly);
- never run a download inline - submission is acknowledged immediately and
  the background worker does the work;
- repeat authorization and ownership checks inside callback handlers,
  because callback payloads are untrusted input.
"""

from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import CallbackQuery, Message

from bot.config import AppConfig
from bot.service import CancelOutcome, JobService, SubmitResult
from bot.ui import (
    START_TEXT,
    card_keyboard,
    cancel_brief_text,
    start_keyboard,
    ack_text,
    cancel_result_text,
    cancel_usage_text,
    global_limit_text,
    help_text,
    history_text,
    limit_text,
    multiple_links_text,
    no_link_text,
    parse_callback_data,
    queue_keyboard,
    queue_text,
    settings_keyboard,
    settings_text,
    unsupported_link_text,
)

logger = logging.getLogger(__name__)


class AddressedToBotFilter(BaseFilter):
    """Private chats always pass; in groups only commands and replies to the
    bot's own messages pass (privacy-mode friendly, no unsolicited replies)."""

    async def __call__(self, message: Message, bot: Bot) -> bool:
        if message.chat is None:
            return False
        if message.chat.type == "private":
            return True
        reply = message.reply_to_message
        return bool(reply and reply.from_user and reply.from_user.id == bot.id)


def build_dispatcher(cfg: AppConfig, service: JobService, cards=None) -> Dispatcher:
    """Assemble the dispatcher with access control and all routers."""
    from bot.middleware import AccessMiddleware

    dp = Dispatcher()
    dp.update.outer_middleware(AccessMiddleware(cfg))
    dp.include_router(_commands_router(service))
    dp.include_router(_links_router(service, cards))
    dp.include_router(_callbacks_router(cfg, service, cards))
    return dp


# ---------------------------------------------------------------------------
# /start /help /settings /queue /history /cancel
# ---------------------------------------------------------------------------


def _commands_router(service: JobService) -> Router:
    router = Router(name="commands")

    @router.message(Command("start"))
    async def cmd_start(message: Message, user_id: int) -> None:
        await message.answer(START_TEXT, parse_mode="HTML", reply_markup=start_keyboard())

    @router.message(Command("help"))
    async def cmd_help(message: Message, user_id: int) -> None:
        await message.answer(help_text(service.link_labels(), service.metadata_ready()), parse_mode="HTML")

    @router.message(Command("settings"))
    async def cmd_settings(message: Message, user_id: int) -> None:
        prefs, qualities = await service.settings(user_id)
        await message.answer(
            settings_text(prefs), parse_mode="HTML",
            reply_markup=settings_keyboard(qualities, prefs.get("quality", "LOSSLESS")),
        )

    @router.message(Command("queue"))
    async def cmd_queue(message: Message, user_id: int) -> None:
        rows = await service.queue_rows(user_id)
        await message.answer(queue_text(rows), parse_mode="HTML", reply_markup=queue_keyboard(rows))

    @router.message(Command("history"))
    async def cmd_history(message: Message, user_id: int) -> None:
        rows = await service.history_rows(user_id)
        await message.answer(history_text(rows), parse_mode="HTML")

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, command: CommandObject, user_id: int) -> None:
        job_id = (command.args or "").strip()
        if not job_id:
            await message.answer(cancel_usage_text(), parse_mode="HTML")
            return
        result = await service.cancel(user_id, job_id)
        await message.answer(cancel_result_text(result), parse_mode="HTML")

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
                _submit_reply(result), parse_mode="HTML",
                reply_markup=card_keyboard("queued", result.job_id),
            )
            await service.attach_card(result.job_id, sent.message_id)
            service.wake_worker()
        else:
            await message.answer(_submit_reply(result), parse_mode="HTML")

    return router


def _submit_reply(result: SubmitResult) -> str:
    if result.ok:
        return ack_text(result.job_id or "", result.kind)
    if result.reason == "multiple":
        return multiple_links_text()
    if result.reason == "unsupported":
        return unsupported_link_text()
    if result.reason == "limit_user":
        return limit_text(result.active, result.limit)
    if result.reason == "limit_global":
        return global_limit_text(result.limit)
    return no_link_text()


# ---------------------------------------------------------------------------
# callback buttons (untrusted payloads)
# ---------------------------------------------------------------------------


def _callbacks_router(cfg: AppConfig, service: JobService, cards=None) -> Router:
    router = Router(name="callbacks")

    @router.callback_query()
    async def on_any_callback(
        callback: CallbackQuery, user_id: int, is_owner: bool
    ) -> None:
        # Defense in depth: repeat the authorization check even though the
        # outer middleware already rejected unauthorized updates.
        if not cfg.is_allowed(user_id):
            await _safe_answer(callback, "دسترسی نداری.")
            return

        action = parse_callback_data(callback.data)
        if action is None:
            logger.warning("malformed callback payload from user %s", user_id)
            await _safe_answer(callback, "این درخواست رو نمی‌فهمم.")
            return

        if action.action == "refresh":
            rows = await service.queue_rows(user_id)
            await _edit_or_answer(
                callback, queue_text(rows), reply_markup=queue_keyboard(rows)
            )
            return

        if action.action == "cancel_parent":
            if not action.arg:
                await _safe_answer(callback, "این درخواست رو نمی‌فهمم.")
                return
            result: CancelOutcome = await service.cancel(user_id, action.arg)
            await _safe_answer(callback, cancel_brief_text(result))
            if cards is not None:
                await cards.request_render(action.arg, terminal=result.status == "cancelled")
            rows = await service.queue_rows(user_id)
            # Only refresh in place when the tapped message is the queue view
            # (it has a refresh button); a status card must not become queue.
            markup = callback.message.reply_markup if callback.message else None
            datas = [b.callback_data for row in (markup.inline_keyboard if markup else []) for b in row]
            if "refresh" in datas:
                await _edit_or_answer(callback, queue_text(rows), reply_markup=queue_keyboard(rows))
            return

        if action.action == "nav":
            if action.arg == "help":
                await _safe_answer(callback, "")
                if callback.message:
                    await callback.message.answer(
                        help_text(service.link_labels(), service.metadata_ready()), parse_mode="HTML")
            else:
                prefs, qualities = await service.settings(user_id)
                await _safe_answer(callback, "")
                if callback.message:
                    await callback.message.answer(
                        settings_text(prefs), parse_mode="HTML",
                        reply_markup=settings_keyboard(qualities, prefs.get("quality", "LOSSLESS")))
            return

        if action.action == "retry_parent":
            if not action.arg:
                await _safe_answer(callback, "این درخواست رو نمی‌فهمم.")
                return
            outcome = await service.retry(user_id, action.arg)
            if outcome == "retried":
                await _safe_answer(callback, "دوباره رفت توی صف ✓")
                # The tapped terminal message becomes the new live card.
                if callback.message:
                    await service.attach_card(action.arg, callback.message.message_id)
                if cards is not None:
                    cards.phases.pop(action.arg, None)
                    cards._dead.discard(action.arg)
                    cards._last.pop(action.arg, None)
                    await cards.request_render(action.arg, terminal=True)
            elif outcome == "not_found":
                await _safe_answer(callback, "پیدا نشد.")
            elif outcome in ("limit_user", "limit_global"):
                await _safe_answer(callback, "صف پره، یه کم بعد دوباره بزن.")
            else:
                await _safe_answer(callback, "این کار دیگه قابل تلاش دوباره نیست.")
            return

        if action.action == "pref":
            if action.arg != "quality" or not action.value:
                await _safe_answer(callback, "این تنظیم در دسترس نیست.")
                return
            ok = await service.set_quality(user_id, action.value)
            if not ok:
                # Untrusted value: only verified Mornye tiers are stored.
                await _safe_answer(callback, "این گزینه این‌جا پشتیبانی نمی‌شه.")
                return
            await _safe_answer(callback, f"کیفیت شد {action.value} ✓")
            prefs, qualities = await service.settings(user_id)
            await _edit_or_answer(
                callback,
                settings_text(prefs),
                reply_markup=settings_keyboard(qualities, prefs.get("quality", "LOSSLESS")),
            )
            return

        await _safe_answer(callback, "این درخواست رو نمی‌فهمم.")  # pragma: no cover

    return router



async def _safe_answer(callback: CallbackQuery, text: str) -> None:
    try:
        await callback.answer(text[:200])
    except Exception:
        logger.debug("callback answer failed", exc_info=True)


async def _edit_or_answer(
    callback: CallbackQuery, text: str, reply_markup=None
) -> None:
    message = callback.message
    try:
        if message is not None and getattr(message, "edit_text", None) is not None:
            await message.edit_text(text[:4096], parse_mode="HTML", reply_markup=reply_markup)
            return
    except Exception:
        logger.debug("edit_text failed", exc_info=True)
    await _safe_answer(callback, "تازه شد ✓")
