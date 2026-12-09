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


def build_dispatcher(cfg: AppConfig, service: JobService) -> Dispatcher:
    """Assemble the dispatcher with access control and all routers."""
    from bot.middleware import AccessMiddleware

    dp = Dispatcher()
    dp.update.outer_middleware(AccessMiddleware(cfg))
    dp.include_router(_commands_router(service))
    dp.include_router(_links_router(service))
    dp.include_router(_callbacks_router(cfg, service))
    return dp


# ---------------------------------------------------------------------------
# /start /help /settings /queue /history /cancel
# ---------------------------------------------------------------------------


def _commands_router(service: JobService) -> Router:
    router = Router(name="commands")

    @router.message(Command("start"))
    async def cmd_start(message: Message, user_id: int) -> None:
        await message.answer(START_TEXT)

    @router.message(Command("help"))
    async def cmd_help(message: Message, user_id: int) -> None:
        await message.answer(
            help_text(service.link_labels(), service.metadata_ready())
        )

    @router.message(Command("settings"))
    async def cmd_settings(message: Message, user_id: int) -> None:
        prefs, qualities = await service.settings(user_id)
        await message.answer(
            settings_text(prefs),
            reply_markup=settings_keyboard(qualities, prefs.get("quality", "LOSSLESS")),
        )

    @router.message(Command("queue"))
    async def cmd_queue(message: Message, user_id: int) -> None:
        rows = await service.queue_rows(user_id)
        await message.answer(queue_text(rows), reply_markup=queue_keyboard(rows))

    @router.message(Command("history"))
    async def cmd_history(message: Message, user_id: int) -> None:
        rows = await service.history_rows(user_id)
        await message.answer(history_text(rows))

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, command: CommandObject, user_id: int) -> None:
        job_id = (command.args or "").strip()
        if not job_id:
            await message.answer(cancel_usage_text())
            return
        result = await service.cancel(user_id, job_id)
        await message.answer(cancel_result_text(result))

    return router


# ---------------------------------------------------------------------------
# plain link submission
# ---------------------------------------------------------------------------


def _links_router(service: JobService) -> Router:
    router = Router(name="links")

    @router.message(F.text & ~F.text.startswith("/"), AddressedToBotFilter())
    async def on_link_message(message: Message, user_id: int) -> None:
        result = await service.submit(user_id, message.chat.id, message.text or "")
        await message.answer(_submit_reply(result))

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


def _callbacks_router(cfg: AppConfig, service: JobService) -> Router:
    router = Router(name="callbacks")

    @router.callback_query()
    async def on_any_callback(
        callback: CallbackQuery, user_id: int, is_owner: bool
    ) -> None:
        # Defense in depth: repeat the authorization check even though the
        # outer middleware already rejected unauthorized updates.
        if not cfg.is_allowed(user_id):
            await _safe_answer(callback, "Access denied.")
            return

        action = parse_callback_data(callback.data)
        if action is None:
            logger.warning("malformed callback payload from user %s", user_id)
            await _safe_answer(callback, "Unrecognized request.")
            return

        if action.action == "refresh":
            rows = await service.queue_rows(user_id)
            await _edit_or_answer(
                callback, queue_text(rows), reply_markup=queue_keyboard(rows)
            )
            return

        if action.action == "cancel_parent":
            if not action.arg:
                await _safe_answer(callback, "Unrecognized request.")
                return
            result: CancelOutcome = await service.cancel(user_id, action.arg)
            await _safe_answer(callback, _brief(result))
            rows = await service.queue_rows(user_id)
            await _edit_or_answer(
                callback, queue_text(rows), reply_markup=queue_keyboard(rows)
            )
            return

        if action.action == "pref":
            if action.arg != "quality" or not action.value:
                await _safe_answer(callback, "That setting is not available.")
                return
            ok = await service.set_quality(user_id, action.value)
            if not ok:
                # Untrusted value: only verified Mornye tiers are stored.
                await _safe_answer(callback, "That option is not supported here.")
                return
            await _safe_answer(callback, f"Quality set to {action.value}.")
            prefs, qualities = await service.settings(user_id)
            await _edit_or_answer(
                callback,
                settings_text(prefs),
                reply_markup=settings_keyboard(qualities, prefs.get("quality", "LOSSLESS")),
            )
            return

        await _safe_answer(callback, "Unrecognized request.")  # pragma: no cover

    return router


def _brief(result: CancelOutcome) -> str:
    if result.status == "not_found":
        return "Job not found (or not yours)."
    if result.status == "not_cancellable":
        return "Already finished."
    if result.status == "cancelled":
        return f"Cancelled {result.cancelled_queued} pending item(s)."
    return "Pending cancelled; running item stopped best-effort."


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
            await message.edit_text(text[:4096], reply_markup=reply_markup)
            return
    except Exception:
        logger.debug("edit_text failed", exc_info=True)
    await _safe_answer(callback, "Updated.")
