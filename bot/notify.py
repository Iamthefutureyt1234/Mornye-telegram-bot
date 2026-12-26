"""Exactly-once terminal notification per parent job.

Rules (critic round 2, B3/B7):

- The status card is edited to its terminal state first; the retry button
  lives on the card itself, never on a duplicate message.
- Because edits are silent, failed / interrupted / album-terminal parents
  may additionally get ONE fresh summary message, always with text distinct
  from the card.  Single-track success (the file itself notifies) and
  single-track cancellation get none.
- Exactly once across restarts: the summary is claimed through the
  persisted ``terminal_notified`` flag before sending (at-most-once; a
  crash can lose it, never duplicate it).  A definite non-delivery after
  bounded 429 retries releases the claim so a later trigger/startup can
  still send the owed summary.
- If the card had to be *sent* fresh (no card message existed), that fresh
  card is the notification and no summary follows.  If the card is dead /
  deferred / failed, the summary carries the reason and the retry button
  as the only remaining surface.
- Startup fixup renders interrupted cards and sends any still-owed
  terminal summaries; running it twice sends one notice total.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from bot import ui
from bot.delivery import DeliveryError
from bot.models import JobStatus, QueueRow
from bot.repo import Repository

logger = logging.getLogger(__name__)

MAX_SUMMARY_ATTEMPTS = 4


class TerminalNotifier:
    def __init__(
        self,
        repo: Repository,
        delivery,
        cards,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._repo = repo
        self._delivery = delivery
        self._cards = cards
        self._sleep = sleep

    async def notify_parent(self, parent_id: str, category: str | None = None) -> bool:
        """Render the terminal card and send the one owed summary, if any.

        Returns True when a fresh summary was sent.  Safe to call repeatedly
        and after restarts: the persisted claim makes it exactly-once.
        """
        parent = await self._repo.get_parent(parent_id)
        if parent is None or parent.status not in JobStatus.terminal():
            return False
        counts = await self._repo.item_counts(parent_id)
        card_result = await self._cards.request_render(parent_id, terminal=True)

        summary_owed = not (
            counts.total <= 1
            and parent.status in (JobStatus.COMPLETED, JobStatus.CANCELLED)
        )
        if not summary_owed or card_result == "sent":
            # Seal the claim so startup never re-notifies this parent.  A
            # freshly sent card already notified the user by itself.
            await self._repo.claim_terminal_notification(parent_id)
            return False

        if not await self._repo.claim_terminal_notification(parent_id):
            return False  # already notified (this run or a previous one)

        fresh = await self._repo.get_parent(parent_id) or parent
        card_ok = card_result in ("edited", "deduped")
        failed_titles = await self._repo.failed_item_titles(parent_id)
        text = ui.terminal_summary_text(
            QueueRow(parent=fresh, counts=counts),
            category=category or fresh.error_category,
            card_ok=card_ok,
            failed_titles=failed_titles,
        )
        markup = None
        if not card_ok:
            # The card could not carry the retry button; the summary is the
            # only surface left, so it carries it instead.
            retryable = fresh.status in (JobStatus.FAILED, JobStatus.INTERRUPTED) and (
                category or fresh.error_category
            ) not in ui.NON_RETRYABLE_CATEGORIES
            if retryable:
                markup = ui.retry_keyboard(parent_id)
            elif (category or fresh.error_category) in ui.NON_RETRYABLE_CATEGORIES:
                markup = ui.help_action_keyboard(fresh.user_id, fresh.chat_id)
        outcome = await self._send_with_retries(fresh.chat_id, text, markup)
        if outcome == "flood_exhausted":
            # Definite non-delivery: release the claim so a later trigger or
            # startup can still send the owed summary exactly once.
            await self._repo.release_terminal_notification(parent_id)
        return outcome == "sent"

    async def _send_with_retries(self, chat_id: int, text: str, markup) -> str:
        """Bounded summary send: honor retry_after (cap 120s per wait),
        back off on transient errors, drop safely on permanent ones.
        Returns sent | flood_exhausted | dropped."""
        for attempt in range(1, MAX_SUMMARY_ATTEMPTS + 1):
            try:
                await self._delivery.send_text(chat_id, text, reply_markup=markup)
                return "sent"
            except DeliveryError as exc:
                if exc.kind == "flood" or exc.retry_after:
                    if attempt >= MAX_SUMMARY_ATTEMPTS:
                        # Definite non-delivery: release the claim so the
                        # owed summary can still go out on a later trigger.
                        logger.warning("terminal summary flood-exhausted for chat %s", chat_id)
                        return "flood_exhausted"
                    await self._sleep(min(float(exc.retry_after or 5.0), 120.0))
                    continue
                if exc.kind == "transient" and attempt < MAX_SUMMARY_ATTEMPTS:
                    await self._sleep(min(2.0**attempt, 30.0))
                    continue
                logger.warning(
                    "terminal summary undeliverable to chat %s: %s", chat_id, exc.detail
                )
                return "dropped"
            except Exception:
                logger.exception("terminal summary crashed for chat %s", chat_id)
                return "dropped"
        return "dropped"


async def startup_terminal_fixup(repo: Repository, delivery, cards, *, sleep=asyncio.sleep) -> int:
    """Startup: fix interrupted cards, send still-owed summaries once.

    Returns how many fresh summaries were sent.  Safe across repeated
    restarts: persisted claims make the second run a no-op notice-wise.
    """
    notifier = TerminalNotifier(repo, delivery, cards, sleep=sleep)
    sent = 0
    try:
        for parent in await repo.interrupted_parents():
            cards.set_phase(parent.id, "interrupted", category="interrupted")
            card_result = await cards.request_render(parent.id, terminal=True)
            if card_result == "sent":
                # No card existed, so this fresh card IS the notification
                # (same rule as notify_parent).  Seal the claim before the
                # summary loop below, or it would send a second fresh
                # message for the same interruption.
                await repo.claim_terminal_notification(parent.id)
        for parent in await repo.unnotified_terminal_parents():
            if await notifier.notify_parent(parent.id, category=parent.error_category):
                sent += 1
    except Exception:
        logger.exception("startup terminal fixup failed")
    return sent
