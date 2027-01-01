from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from decimal import Decimal

from .contract_symbols import BYBIT_CONTRACT_ALIASES
from .domain import (
    MIRROR_STRATEGY_VERSION,
    AccountPnlSummary,
    AccountSnapshotDelivery,
    AccountStateSummary,
    ApprovalMode,
    AutoApprovalMode,
    ExecutionPlan,
    IncomingPost,
    PlanningCandidate,
    PositionActionIntent,
    SignalContextSnapshot,
    SignalExtraction,
    SourceMessage,
    TradingIntent,
)
from .execution import ExecutionPlanner
from .isolated_demo_dispatch import IsolatedDemoDispatcher
from .isolated_lifecycle import bind_lifecycle_targets, find_lifecycle_targets
from .ports import (
    AccountGateway,
    ApprovalSender,
    ExecutionCoordinator,
    IntentExtractor,
    SignalContextProvider,
    SignalServiceStore,
)
from .signals.delivery import SignalDelivery
from .signals.planning import SignalPlanning
from .signals.queued_open import QueuedOpenExecution
from .signals.recovery import SignalRecovery
from .storage.isolated_intake import DemoIntentAssignment, IsolatedDemoIntake

logger = logging.getLogger(__name__)
ACCOUNT_PNL_SYNC_INTERVAL_SECONDS = 15 * 60
ACCOUNT_PNL_RECONCILE_INTERVAL = timedelta(days=7)
# Leave a day of margin at the documented two-year exchange retention boundary.
ACCOUNT_PNL_RETAINED_LOOKBACK = timedelta(days=729)


@dataclass(frozen=True, slots=True)
class _PlannedBatch:
    planned: tuple[
        tuple[
            TradingIntent,
            ExecutionPlan,
        ],
        ...,
    ]
    position_actions: tuple[PositionActionIntent, ...]
    planning_errors: tuple[str, ...]
    planning_rejections: tuple[str, ...]
    retry_candidates: tuple[PlanningCandidate, ...]
    account_state: AccountStateSummary | None
    account_state_error: str | None
    isolated_assignments: tuple[DemoIntentAssignment, ...]
    routing_rejections: tuple[str, ...]

    def __init__(
        self,
        *,
        planned: Sequence[tuple[TradingIntent, ExecutionPlan]],
        position_actions: Sequence[PositionActionIntent],
        planning_errors: Sequence[str],
        planning_rejections: Sequence[str],
        retry_candidates: Sequence[PlanningCandidate],
        account_state: AccountStateSummary | None,
        account_state_error: str | None,
        isolated_assignments: tuple[DemoIntentAssignment, ...] = (),
        routing_rejections: tuple[str, ...] = (),
    ) -> None:
        object.__setattr__(self, "planned", tuple(planned))
        object.__setattr__(self, "position_actions", tuple(position_actions))
        object.__setattr__(self, "planning_errors", tuple(planning_errors))
        object.__setattr__(self, "planning_rejections", tuple(planning_rejections))
        object.__setattr__(self, "retry_candidates", tuple(retry_candidates))
        object.__setattr__(self, "account_state", account_state)
        object.__setattr__(self, "account_state_error", account_state_error)
        object.__setattr__(self, "isolated_assignments", isolated_assignments)
        object.__setattr__(self, "routing_rejections", routing_rejections)


class SignalService:
    def __init__(
        self,
        *,
        store: SignalServiceStore,
        extractor: IntentExtractor,
        planner: ExecutionPlanner,
        executor: AccountGateway,
        approval_bot: ApprovalSender,
        coordinator: ExecutionCoordinator,
        context_provider: SignalContextProvider,
        auto_approval_mode: AutoApprovalMode = (AutoApprovalMode.DISABLED),
        source_processing_lease_seconds: int = 300,
        intent_max_age_seconds: int = 900,
        demo_long_risk_multiplier: Decimal = Decimal("1"),
        demo_long_exit_control_fraction: Decimal = Decimal("0"),
        demo_long_participation_skip_fraction: Decimal = Decimal("0"),
        demo_long_momentum_gate: bool = False,
        demo_exit_profile: str = "baseline",
        demo_mirror_enabled: bool = False,
        demo_portfolio_stop_risk_cap_usdt: Decimal | None = None,
        demo_entry_order_ttl_minutes: int = 0,
        isolated_intake: IsolatedDemoIntake | None = None,
    ) -> None:
        if source_processing_lease_seconds <= 0:
            raise ValueError("Source processing lease must be positive")
        self._planning = SignalPlanning(
            store=store,
            planner=planner,
            executor=executor,
            coordinator=coordinator,
            auto_approval_mode=auto_approval_mode,
            intent_max_age_seconds=intent_max_age_seconds,
            demo_long_risk_multiplier=demo_long_risk_multiplier,
            demo_long_exit_control_fraction=demo_long_exit_control_fraction,
            demo_long_participation_skip_fraction=demo_long_participation_skip_fraction,
            demo_long_momentum_gate=demo_long_momentum_gate,
            demo_exit_profile=demo_exit_profile,
            demo_mirror_enabled=demo_mirror_enabled,
            demo_portfolio_stop_risk_cap_usdt=demo_portfolio_stop_risk_cap_usdt,
            demo_entry_order_ttl_minutes=demo_entry_order_ttl_minutes,
        )
        self._store = store
        self._isolated_dispatcher: IsolatedDemoDispatcher | None = None
        self._isolated_lifecycle_enabled = False
        self._extractor = extractor
        self._executor = executor
        self.delivery = SignalDelivery(
            store=store,
            executor=executor,
            approval_bot=approval_bot,
            lifecycle_max_age_seconds=intent_max_age_seconds,
            isolated_intake=isolated_intake,
        )
        self._coordinator = coordinator
        self._context_provider = context_provider
        self._auto_approval_mode = auto_approval_mode
        self._source_processing_lease_seconds = source_processing_lease_seconds
        self.queued_opens = QueuedOpenExecution(
            store=store,
            planning=self._planning,
            context_provider=context_provider,
            coordinator=coordinator,
            delivery=self.delivery,
            auto_approval_mode=auto_approval_mode,
        )

        self.recovery = SignalRecovery(
            store=store,
            coordinator=coordinator,
            queued_opens=self.queued_opens,
            delivery=self.delivery,
            auto_approval_mode=auto_approval_mode,
        )

    async def run_delivery_recovery(self) -> None:
        await self.recovery.run_delivery_recovery()

    async def run_periodic_account_pnl_sync(self) -> None:
        next_reconciliation = datetime.min.replace(tzinfo=UTC)
        while True:
            try:
                now = datetime.now(UTC)
                reconcile_history = now >= next_reconciliation
                await self._sync_account_pnl(
                    reconcile_history=reconcile_history, include_summary=False
                )
                if reconcile_history:
                    next_reconciliation = now + ACCOUNT_PNL_RECONCILE_INTERVAL
            except Exception:
                logger.exception("Periodic account P&L sync failed")
            await asyncio.sleep(ACCOUNT_PNL_SYNC_INTERVAL_SECONDS)

    async def _sync_account_pnl(
        self,
        *,
        reconcile_history: bool = False,
        include_summary: bool = True,
    ) -> AccountPnlSummary | None:
        now = datetime.now(UTC)

        sync_state = await self._store.get_account_pnl_sync_state()

        if reconcile_history:
            sync_start = now - ACCOUNT_PNL_RETAINED_LOOKBACK
            history_start = (
                min(sync_state.history_start_at, sync_start)
                if sync_state is not None
                else sync_start
            )
        elif sync_state is None:
            history_start = now - timedelta(days=7)
            sync_start = history_start

        else:
            history_start = sync_state.history_start_at

            sync_start = min(
                sync_state.last_synced_at,
                now,
            ) - timedelta(days=1)

        records = await self._executor.closed_pnl_history(
            sync_start,
            now,
        )

        await self._store.upsert_closed_pnl(records)

        await self._store.mark_account_pnl_synced(
            history_start_at=history_start,
            last_synced_at=now,
        )

        if include_summary:
            return await self._store.get_account_pnl_summary()
        return None

    async def recover_auto_execution(self) -> None:
        await self.recovery.recover_auto_execution()

    async def on_message(
        self,
        post: IncomingPost,
    ) -> None:
        source = post.source

        claim_token = await self._claim_source_or_skip(source)
        if claim_token is None:
            return

        if post.rejection_reason is not None:
            if not await self._store.mark_source_completed(
                source, claim_token, reason=post.rejection_reason
            ):
                raise RuntimeError("Source rejection could not be recorded")
            logger.warning(
                "Rejected Telegram post %s/%s: %s",
                source.channel_id,
                source.message_id,
                post.rejection_reason,
            )
            return

        batch = await self._extract_and_plan(post, claim_token)
        if batch is None:
            return

        if (
            not batch.planned
            and not batch.position_actions
            and not batch.retry_candidates
        ):
            await self._complete_or_fail_source(
                source,
                claim_token,
                () if batch.routing_rejections else batch.planning_errors,
                batch.planning_rejections,
            )
            return

        if batch.planning_errors:
            logger.warning(
                "Signal batch kept %d OPEN "
                "candidate(s) and %d position "
                "action(s) for %s/%s; "
                "%d OPEN candidate(s) failed",
                len(batch.planned),
                len(batch.position_actions),
                source.channel_id,
                source.message_id,
                len(batch.planning_errors),
            )

        finalized = await self._persist_batch(
            source,
            claim_token,
            batch.planned,
            batch.position_actions,
            batch.retry_candidates,
            isolated_assignments=batch.isolated_assignments,
            routing_rejections=batch.routing_rejections,
        )
        if not finalized:
            return

        has_manual = any(
            intent.approval_mode is ApprovalMode.MANUAL for intent, _ in batch.planned
        ) or any(
            action.approval_mode is ApprovalMode.MANUAL
            for action in batch.position_actions
        )
        snapshot = await self.delivery.dispatch_snapshot(
            state=batch.account_state,
            state_error=batch.account_state_error,
            has_manual=has_manual,
        )
        await self.queued_opens.dispatch(
            batch.planned,
            snapshot=snapshot,
        )
        await self._dispatch_position_actions(
            batch.position_actions,
            snapshot=snapshot,
        )

    async def _claim_source_or_skip(
        self,
        source: SourceMessage,
    ) -> str | None:
        claim_token = await self._store.claim_source(
            source,
            lease_seconds=(self._source_processing_lease_seconds),
        )

        if claim_token is None:
            logger.debug(
                "Telegram message already completed or currently processing %s/%s",
                source.channel_id,
                source.message_id,
            )

        return claim_token

    async def _extract_and_plan(
        self,
        post: IncomingPost,
        claim_token: str,
    ) -> _PlannedBatch | None:
        source = post.source

        try:
            global_guidance, channel_guidance = await self._store.get_guidance(
                source.channel_id
            )
            context_snapshot = await self._context_provider.snapshot(source.channel_id)
            signals = await self._extractor.extract(
                post,
                global_guidance=global_guidance,
                channel_guidance=channel_guidance,
                position_context=context_snapshot.position_context,
            )

        except Exception as exc:
            await self._store.mark_source_failed(
                source,
                claim_token,
                f"{type(exc).__name__}: {exc}",
            )

            logger.exception(
                "Signal extraction failed for %s/%s",
                source.channel_id,
                source.message_id,
            )
            return None

        if not await self._record_source_decision(
            source, claim_token, signals, context_snapshot
        ):
            return None

        if signals.entry_reviews:
            try:
                retained = await self._store.save_entry_reviews(
                    source,
                    claim_token,
                    signals.entry_reviews,
                    signals.evaluation_fingerprint,
                )
            except Exception:
                await self._store.mark_source_failed(
                    source, claim_token, "Entry review persistence failed"
                )
                logger.exception("Entry review persistence failed")
                return None
            if not retained:
                return None
            await self.delivery.recover_entry_reviews()

        if not signals.actionable:
            await self._store.mark_source_completed(
                source,
                claim_token,
            )
            return None

        planning = await self._planning.plan_open_intents(
            signals,
            context_snapshot,
        )
        planned, planning_errors = planning.planned, planning.errors
        planning_rejections, retry_candidates = (
            planning.rejections,
            planning.retry_candidates,
        )
        position_actions = await self._planning.plan_position_actions(
            signals,
            account_state=(context_snapshot.account_state),
            position_context=context_snapshot.position_context,
        )

        if self._isolated_lifecycle_enabled:
            routed_actions = []
            for action in position_actions:
                routed_actions.extend(await self._bind_worker_action(action))
            position_actions = tuple(routed_actions)

        (
            planned,
            retry_candidates,
            assignments,
            routing_rejections,
        ) = await self._route_isolated_zones(signals, planned, retry_candidates)
        planning_rejections += routing_rejections

        if not await self._record_source_decision(
            source,
            claim_token,
            signals,
            context_snapshot,
            planning={
                "planned_intent_ids": [str(intent.intent_id) for intent, _ in planned],
                "position_action_ids": [
                    str(action.action_id) for action in position_actions
                ],
                "position_action_reviews": {
                    str(action.action_id): action.contract_review_reason
                    for action in position_actions
                    if action.contract_review_reason is not None
                },
                "errors": list(planning_errors + planning_rejections),
                "retryable_errors": list(planning_errors),
                "rejections": list(planning_rejections),
                "contract_resolutions": [
                    {
                        "intent_id": str(intent.intent_id),
                        "reported_symbol": original.symbol,
                        "contract_symbol": intent.symbol,
                    }
                    for intent, _ in planned
                    for original in signals.open_intents
                    if original.intent_id == intent.intent_id
                    and original.symbol != intent.symbol
                ],
            },
        ):
            return None

        return _PlannedBatch(
            planned=planned,
            position_actions=position_actions,
            planning_errors=planning_errors,
            planning_rejections=planning_rejections,
            retry_candidates=retry_candidates,
            account_state=context_snapshot.account_state,
            account_state_error=context_snapshot.account_state_error,
            isolated_assignments=assignments,
            routing_rejections=routing_rejections,
        )

    async def _route_isolated_zones(
        self,
        signals: SignalExtraction,
        planned: tuple[tuple[TradingIntent, ExecutionPlan], ...],
        retry_candidates: tuple[PlanningCandidate, ...],
    ) -> tuple[
        tuple[tuple[TradingIntent, ExecutionPlan], ...],
        tuple[PlanningCandidate, ...],
        tuple[DemoIntentAssignment, ...],
        tuple[str, ...],
    ]:
        if not self._isolated_lifecycle_enabled:
            return planned, retry_candidates, (), ()
        assignments: tuple[DemoIntentAssignment, ...] = ()
        counts = Counter(
            BYBIT_CONTRACT_ALIASES.get(intent.symbol, intent.symbol)
            for intent in signals.open_intents
        )
        isolated_ids = {
            intent.intent_id
            for intent in signals.open_intents
            if counts[BYBIT_CONTRACT_ALIASES.get(intent.symbol, intent.symbol)] > 1
        }
        eligible = tuple(
            (intent, plan)
            for intent, plan in planned
            if intent.intent_id in isolated_ids
            and intent.approval_mode is ApprovalMode.MANUAL
            and plan.strategy_version in {2, MIRROR_STRATEGY_VERSION}
        )
        if self._isolated_dispatcher is not None:
            selection = await self._isolated_dispatcher.select_workers(eligible)
            assignments = selection.assignments
        assigned_ids = {item.intent.intent_id for item in assignments}
        routing_rejections = tuple(
            f"{intent.symbol} {intent.intent_id}: isolated Demo zone unresolved"
            for intent in signals.open_intents
            if intent.intent_id in isolated_ids - assigned_ids
        )
        planned = tuple(
            (intent, plan)
            for intent, plan in planned
            if intent.intent_id not in isolated_ids or intent.intent_id in assigned_ids
        )
        retry_candidates = tuple(
            candidate
            for candidate in retry_candidates
            if candidate.intent.intent_id not in isolated_ids
        )
        return planned, retry_candidates, assignments, routing_rejections

    async def _record_source_decision(
        self,
        source: SourceMessage,
        claim_token: str,
        signals: SignalExtraction,
        context_snapshot: SignalContextSnapshot,
        *,
        planning: dict | None = None,
    ) -> bool:
        # Alternate extractors without original evidence remain explicitly unknown.
        if signals.raw_extraction is None:
            return True
        payload = {
            "version": 1,
            "phase": "PLANNED" if planning is not None else "NORMALIZED",
            "evaluation_fingerprint": signals.evaluation_fingerprint,
            "evaluation_model": signals.evaluation_model,
            "source": source.model_dump(mode="json"),
            "extraction": signals.raw_extraction.model_dump(mode="json"),
            "position_context": context_snapshot.position_context.model_dump(
                mode="json"
            ),
            "normalized": {
                "entry_reviews": [
                    item.model_dump(mode="json") for item in signals.entry_reviews
                ],
                "open_intents": [
                    item.model_dump(mode="json") for item in signals.open_intents
                ],
                "position_actions": [
                    item.model_dump(mode="json") for item in signals.position_actions
                ],
            },
            "planning": planning,
        }
        try:
            return await self._store.record_source_decision(
                source, claim_token, json.dumps(payload, ensure_ascii=False)
            )
        except Exception as exc:
            await self._store.mark_source_failed(
                source,
                claim_token,
                f"Decision persistence failed: {type(exc).__name__}",
            )
            logger.exception("Source decision persistence failed")
            return False

    async def _complete_or_fail_source(
        self,
        source: SourceMessage,
        claim_token: str,
        planning_errors: Sequence[str],
        planning_rejections: Sequence[str],
    ) -> None:
        if planning_errors:
            await self._store.mark_source_failed(
                source,
                claim_token,
                (
                    "No extracted OPEN "
                    "candidate could be planned: " + " | ".join(planning_errors)
                ),
            )
        elif planning_rejections:
            if not await self._store.mark_source_completed(
                source,
                claim_token,
                reason="Execution planning rejected: "
                + " | ".join(planning_rejections),
            ):
                raise RuntimeError("Source planning rejection could not be recorded")
        else:
            await self._store.mark_source_completed(
                source,
                claim_token,
            )

    def bind_isolated_lifecycle(
        self, dispatcher: IsolatedDemoDispatcher | None
    ) -> None:
        self._isolated_lifecycle_enabled = True
        self._isolated_dispatcher = dispatcher

    async def _bind_worker_action(
        self, action: PositionActionIntent
    ) -> tuple[PositionActionIntent, ...]:
        dispatcher = self._isolated_dispatcher
        targets = None
        if dispatcher is not None:
            try:
                targets = await dispatcher.lifecycle_targets(action)
                if targets:
                    targets += await find_lifecycle_targets(action, {0: self._store})
            except Exception as exc:
                targets = None
                logger.warning(
                    "Demo lifecycle ownership unavailable (%s)", type(exc).__name__
                )
        return bind_lifecycle_targets(action, targets)

    async def _persist_batch(
        self,
        source: SourceMessage,
        claim_token: str,
        planned: Sequence[
            tuple[
                TradingIntent,
                ExecutionPlan,
            ]
        ],
        position_actions: tuple[PositionActionIntent, ...],
        retry_candidates: Sequence[PlanningCandidate],
        *,
        isolated_assignments: Sequence[DemoIntentAssignment] = (),
        routing_rejections: Sequence[str] = (),
    ) -> bool:
        try:
            persist = self._store.create_signal_batch_and_complete_source
            if isolated_assignments or routing_rejections:
                finalized = await persist(
                    planned,
                    position_actions,
                    claim_token,
                    planning_candidates=retry_candidates,
                    isolated_assignments=isolated_assignments or None,
                    completion_reason=" | ".join(routing_rejections) or None,
                )
            else:
                finalized = await persist(
                    planned,
                    position_actions,
                    claim_token,
                    planning_candidates=retry_candidates,
                )

        except Exception as exc:
            await self._store.mark_source_failed(
                source,
                claim_token,
                f"{type(exc).__name__}: {exc}",
            )

            logger.exception(
                "Signal batch persistence failed for %s/%s",
                source.channel_id,
                source.message_id,
            )
            return False

        if not finalized:
            logger.warning(
                "Lost processing claim before signal batch persistence for %s/%s",
                source.channel_id,
                source.message_id,
            )
            return False

        return True

    async def _dispatch_position_actions(
        self,
        position_actions: tuple[PositionActionIntent, ...],
        *,
        snapshot: AccountSnapshotDelivery,
    ) -> None:
        manual_cards_sent = 0

        for action in position_actions:
            if action.approval_mode is ApprovalMode.SKIPPED:
                if action.routing_skip_reason is not None:
                    continue
                # Resolve durably instead of leaving an eternal PENDING row:
                # the trader's lifecycle instruction has no matching live
                # position, so it can never become executable later.
                skipped = await self._store.mark_position_action_skipped(
                    action.action_id,
                    None,
                )
                if skipped:
                    logger.info(
                        "Position action %s %s skipped durably; "
                        "no matching live position",
                        action.action.value,
                        action.symbol,
                    )
                continue

            if action.approval_mode is ApprovalMode.AUTO:
                outcome = await self._coordinator.execute_position_action(
                    action.action_id,
                    approval_mode=(ApprovalMode.AUTO),
                )

                try:
                    await self.delivery.auto_outcome(
                        action.action_id, "ACTION", outcome
                    )
                except Exception:
                    logger.exception(
                        "AUTO outcome delivery failed for action %s",
                        action.action_id,
                    )

                logger.info(
                    "AUTO position action %s finished %s",
                    action.action_id,
                    outcome.status.value,
                )
                continue

            try:
                sent = await self.delivery.manual(
                    action,
                    snapshot=(snapshot if manual_cards_sent == 0 else None),
                )

            except Exception:
                logger.exception(
                    "Approval delivery failed for persisted position action %s",
                    action.action_id,
                )
                continue

            manual_cards_sent += int(sent)
