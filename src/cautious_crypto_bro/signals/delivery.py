"""Durable manual approvals and AUTO notices share one delivery lifecycle."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol
from uuid import UUID

from ..domain import (
    AccountPnlSummary,
    AccountSnapshotDelivery,
    AccountStateSummary,
    ExecutionPlan,
    IntentExecutionOutcome,
    IntentStatus,
    PositionActionExecutionOutcome,
    PositionActionIntent,
    TradingIntent,
)
from ..ports import (
    ApprovalSender,
    AutoOutcomeRepository,
    EntryReviewRepository,
    ManualDeliveryRepository,
)
from ..storage.isolated_intake import IsolatedDemoIntake

logger = logging.getLogger(__name__)


class DeliveryStore(
    ManualDeliveryRepository, AutoOutcomeRepository, EntryReviewRepository, Protocol
):
    async def prepare_manual_action_delivery(
        self, action_id: UUID, *, max_age_seconds: int
    ) -> PositionActionIntent | None: ...

    async def get_intent(self, intent_id: UUID) -> TradingIntent | None: ...

    async def get_execution_plan(self, intent_id: UUID) -> ExecutionPlan | None: ...

    async def get_position_action(
        self, action_id: UUID
    ) -> PositionActionIntent | None: ...

    async def get_account_pnl_summary(self) -> AccountPnlSummary | None: ...


class DeliveryExchange(Protocol):
    async def account_state(self) -> AccountStateSummary: ...


class SignalDelivery:
    def __init__(
        self,
        *,
        store: DeliveryStore,
        executor: DeliveryExchange,
        approval_bot: ApprovalSender,
        lifecycle_max_age_seconds: int = 900,
        isolated_intake: IsolatedDemoIntake | None = None,
    ) -> None:
        if lifecycle_max_age_seconds <= 0:
            raise ValueError("Lifecycle age limit must be positive")
        self._store = store
        self._executor = executor
        self._approval_bot = approval_bot
        self._lifecycle_max_age_seconds = lifecycle_max_age_seconds
        self._isolated_intake = isolated_intake

    async def dispatch_snapshot(
        self,
        *,
        state: AccountStateSummary | None,
        state_error: str | None,
        has_manual: bool,
    ) -> AccountSnapshotDelivery:
        # Manual cards share the pre-dispatch view, even after an AUTO sibling.
        # AUTO outcomes fetch their own fresh preview after execution.
        if has_manual:
            pnl, pnl_error = await self.stored_account_pnl()
        else:
            # Honor cancellation queued at persistence before execution is shielded.
            await asyncio.sleep(0)
            pnl = pnl_error = None
        return AccountSnapshotDelivery(
            state=state, state_error=state_error, pnl=pnl, pnl_error=pnl_error
        )

    async def manual(
        self,
        signal: TradingIntent | PositionActionIntent,
        plan: ExecutionPlan | None = None,
        **kwargs,
    ) -> bool:
        """Return whether an actionable approval card was sent, excluding notices."""
        record_id = (
            signal.intent_id if isinstance(signal, TradingIntent) else signal.action_id
        )
        token = await self._store.claim_manual_delivery(record_id)
        if token is None:
            return False
        card_sent = True
        try:
            if isinstance(signal, TradingIntent):
                if plan is None:
                    raise ValueError("Manual OPEN delivery requires its persisted plan")
                if (
                    self._isolated_intake is not None
                    and await self._isolated_intake.get_assignment(record_id)
                    is not None
                ):
                    await self._approval_bot.send_intent(signal, plan, isolated=True)
                else:
                    await self._approval_bot.send_intent(signal, plan, **kwargs)
            else:
                action = await self._store.prepare_manual_action_delivery(
                    signal.action_id, max_age_seconds=self._lifecycle_max_age_seconds
                )
                if action is None:
                    card_sent = False
                elif action.status is IntentStatus.SKIPPED:
                    if action.contract_review_reason is not None:
                        await self._approval_bot.send_unverified_position_action(action)
                    else:
                        await self._approval_bot.send_expired_position_action(action)
                    card_sent = False
                else:
                    await self._approval_bot.send_position_action(action, **kwargs)
        except Exception:
            await self._store.finish_manual_delivery(record_id, token, delivered=False)
            logger.exception(
                "Approval delivery failed for %s; retry scheduled", record_id
            )
            return False
        await self._store.finish_manual_delivery(record_id, token, delivered=True)
        return card_sent

    async def recover_manual(self) -> None:
        requeued, stale = await self._store.reconcile_manual_deliveries()
        if requeued or stale:
            logger.info(
                "Manual delivery reconciliation: %d requeued, %d stale failed",
                requeued,
                stale,
            )

        for record_id, kind in await self._store.pending_manual_deliveries():
            if kind == "OPEN":
                signal = await self._store.get_intent(record_id)
                plan = await self._store.get_execution_plan(record_id)
                if (
                    signal is not None
                    and plan is not None
                    and signal.status is IntentStatus.PENDING
                ):
                    await self.manual(signal, plan)
            else:
                action = await self._store.get_position_action(record_id)
                if action is not None and action.status in {
                    IntentStatus.PENDING,
                    IntentStatus.SKIPPED,
                }:
                    await self.manual(action)

    async def recover_entry_reviews(self) -> None:
        for review in await self._store.pending_entry_reviews():
            token = await self._store.claim_entry_review(review)
            if token is None:
                continue
            try:
                await self._approval_bot.send_entry_review(review)
            except Exception:
                await self._store.finish_entry_review(review, token, delivered=False)
                logger.exception("Entry review delivery failed; retry scheduled")
                continue
            await self._store.finish_entry_review(review, token, delivered=True)

    async def recover_auto_outcomes(self) -> None:
        for record_id, kind in await self._store.pending_auto_outcome_deliveries():
            try:
                await self.auto_outcome(record_id, kind)
            except Exception:
                logger.exception("AUTO outcome retry failed for %s", record_id)

    async def _send_auto_preview(self) -> None:
        # Refresh exposure after execution; accounting uses the periodic ledger.
        state = None
        state_error = None
        try:
            state = await self._executor.account_state()
        except Exception as exc:
            state_error = f"{type(exc).__name__}: {exc}"
        pnl, pnl_error = await self.stored_account_pnl()
        try:
            await self._approval_bot.send_account_snapshot(
                state, state_error=state_error, pnl=pnl, pnl_error=pnl_error
            )
        except Exception:
            logger.exception("AUTO account preview delivery failed")

    async def _send_auto_outcome(
        self,
        outcome: IntentExecutionOutcome | PositionActionExecutionOutcome,
    ) -> None:
        if not outcome.recovered:
            await self._send_auto_preview()
        if isinstance(outcome, IntentExecutionOutcome):
            await self._approval_bot.send_auto_intent_outcome(outcome)
        else:
            await self._approval_bot.send_auto_action_outcome(outcome)

    async def auto_outcome(
        self,
        record_id: UUID,
        kind: str,
        outcome: IntentExecutionOutcome | PositionActionExecutionOutcome | None = None,
    ) -> bool:
        if outcome is not None and outcome.status in {
            IntentStatus.PENDING,
            IntentStatus.EXECUTING,
        }:
            return False
        # Legacy table/method names also serve AUTO terminal notices, not just cards.
        token = await self._store.claim_manual_delivery(record_id)
        if token is None:
            return False
        try:
            if outcome is None:
                outcome = await self._store.get_recorded_auto_outcome(record_id, kind)
            if outcome is None:
                raise RuntimeError("Terminal AUTO outcome no longer available")
            await self._send_auto_outcome(outcome)
        except Exception:
            await self._store.finish_manual_delivery(record_id, token, delivered=False)
            raise
        await self._store.finish_manual_delivery(record_id, token, delivered=True)
        return True

    async def stored_account_pnl(
        self,
    ) -> tuple[AccountPnlSummary | None, str | None]:
        try:
            return await self._store.get_account_pnl_summary(), None

        except Exception as exc:
            logger.exception("Stored account P&L preview unavailable")
            return None, f"{type(exc).__name__}: {exc}"
