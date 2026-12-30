from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from .storage.isolated_intake import DemoIntentAssignment

from .domain import (
    AccountOrder,
    AccountPnlSummary,
    AccountPnlSyncState,
    AccountSnapshotDelivery,
    AccountStateSummary,
    ApprovalMode,
    ClaimedPlanningCandidate,
    ClosedPnlRecord,
    EntryReview,
    ExecutionPlan,
    ExecutionPolicy,
    IncomingPost,
    InstrumentContext,
    IntentExecutionOutcome,
    MarketPrimaryExecutionResult,
    OperatorAttentionItem,
    PlanningCandidate,
    PositionActionExecutionOutcome,
    PositionActionExecutionResult,
    PositionActionIntent,
    PositionStrategy,
    Side,
    SignalContextSnapshot,
    SignalExtraction,
    SignalPositionContext,
    SourceMessage,
    StrategyStatus,
    SymbolExposure,
    TradingIntent,
)
from .execution_history import ExecutionHistoryPage, HistoryQuery
from .zone_ledger import ZoneExecution, ZoneOrder

# ---------------------------------------------------------------------------
# Infrastructure ports
# ---------------------------------------------------------------------------


class AccountGateway(Protocol):
    async def execution_history_page(
        self, symbol: str, start_ms: int, end_ms: int, cursor: str = ""
    ) -> ExecutionHistoryPage: ...
    async def market_context(self, symbol: str) -> InstrumentContext: ...

    async def one_minute_closes(
        self,
        symbol: str,
        *,
        limit: int = 120,
    ) -> list[tuple[int, Decimal]]:
        """Fully formed 1-minute candle closes as (start_ms, close)."""
        ...

    async def execution_history(
        self,
        symbol: str,
        since_ms: int,
    ) -> tuple[dict, ...]:
        """Raw private execution rows for a symbol since a millisecond."""
        ...

    async def account_state(self) -> AccountStateSummary: ...

    async def wallet_balance_usdt(self) -> Decimal: ...

    async def closed_pnl_history(
        self,
        start: datetime,
        end: datetime,
    ) -> tuple[ClosedPnlRecord, ...]: ...

    async def prepare_entry_plan(self, plan: ExecutionPlan) -> ExecutionPlan: ...

    async def prepare_market_primary(self, plan: ExecutionPlan) -> ExecutionPlan: ...

    async def prepare_remaining_entries(self, plan: ExecutionPlan) -> ExecutionPlan: ...

    async def execute(self, plan: ExecutionPlan) -> tuple[str, ...]: ...

    async def execute_market_primary(
        self,
        plan: ExecutionPlan,
    ) -> MarketPrimaryExecutionResult: ...

    async def execute_remaining_entries(
        self,
        plan: ExecutionPlan,
    ) -> tuple[str, ...]: ...

    async def execute_prepared_market_primary(
        self, plan: ExecutionPlan
    ) -> MarketPrimaryExecutionResult: ...

    async def execute_position_action(
        self,
        action: PositionActionIntent,
    ) -> PositionActionExecutionResult: ...

    async def cancel_pending_entries(self, symbol: str) -> int: ...

    async def cancel_order(self, symbol: str, order_id: str) -> None: ...

    async def set_position_protection(
        self,
        symbol: str,
        stop_loss: Decimal,
        *,
        trailing_distance: Decimal | None = None,
    ) -> None: ...

    async def place_reduce_only_exit(
        self,
        *,
        symbol: str,
        position_side: Side,
        quantity: Decimal,
        price: Decimal,
        order_link_id: str,
    ) -> str: ...

    async def strategy_order(
        self,
        symbol: str,
        link_id: str,
    ) -> AccountOrder | None: ...

    def close(self) -> None: ...


class ApprovalSender(Protocol):
    async def send_entry_review(self, review: EntryReview) -> None: ...
    async def send_unverified_position_action(
        self, action: PositionActionIntent
    ) -> None: ...

    async def send_expired_position_action(
        self, action: PositionActionIntent
    ) -> None: ...

    async def send_account_snapshot(
        self,
        state: AccountStateSummary | None,
        *,
        state_error: str | None,
        pnl: AccountPnlSummary | None,
        pnl_error: str | None,
    ) -> None: ...

    async def send_intent(
        self,
        intent: TradingIntent,
        plan: ExecutionPlan,
        *,
        exposure: SymbolExposure | None = None,
        exposure_error: str | None = None,
        snapshot: AccountSnapshotDelivery | None = None,
        isolated: bool = False,
    ) -> None: ...

    async def send_position_action(
        self,
        action: PositionActionIntent,
        *,
        snapshot: AccountSnapshotDelivery | None = None,
    ) -> None: ...

    async def send_auto_intent_outcome(
        self,
        outcome: IntentExecutionOutcome,
    ) -> None: ...

    async def send_auto_action_outcome(
        self,
        outcome: PositionActionExecutionOutcome,
    ) -> None: ...

    async def send_recovery_warning(
        self,
        *,
        uncertain_intents: int,
        uncertain_actions: int,
    ) -> None: ...


class ManualApprovalExecutor(Protocol):
    async def refresh_mirror_approval(
        self, intent_id: UUID
    ) -> IntentExecutionOutcome: ...

    async def execute_intent(
        self,
        intent_id: UUID,
        *,
        approval_mode: ApprovalMode,
        user_id: int | None = None,
    ) -> IntentExecutionOutcome: ...

    async def execute_position_action(
        self,
        action_id: UUID,
        *,
        approval_mode: ApprovalMode,
        user_id: int | None = None,
    ) -> PositionActionExecutionOutcome: ...


class IntentExtractor(Protocol):
    async def extract(
        self,
        post: IncomingPost,
        *,
        global_guidance: str | None = None,
        channel_guidance: str | None = None,
        position_context: SignalPositionContext | None = None,
    ) -> SignalExtraction: ...

    async def close(self) -> None: ...


class ExecutionCoordinator(Protocol):
    def auto_open_safety_reason(
        self,
        intent: TradingIntent,
        account_state: AccountStateSummary,
    ) -> str | None: ...

    async def execute_intent(
        self,
        intent_id: UUID,
        *,
        approval_mode: ApprovalMode,
        user_id: int | None = None,
    ) -> IntentExecutionOutcome: ...

    async def execute_position_action(
        self,
        action_id: UUID,
        *,
        approval_mode: ApprovalMode,
        user_id: int | None = None,
    ) -> PositionActionExecutionOutcome: ...


class SignalContextProvider(Protocol):
    async def snapshot(
        self,
        channel_id: int,
    ) -> SignalContextSnapshot: ...


class ProviderCooldownStore(Protocol):
    async def get_openrouter_provider_cooldowns(
        self,
    ) -> tuple[str, ...]: ...

    async def cooldown_openrouter_provider(
        self,
        provider: str,
        reason: str,
        duration_seconds: int,
    ) -> None: ...


class EvaluationCache(Protocol):
    async def get_evaluation(
        self,
        fingerprint: str,
    ) -> str | None: ...

    async def cache_evaluation(
        self,
        fingerprint: str,
        payload_json: str,
        duration_seconds: int,
    ) -> None: ...


# ---------------------------------------------------------------------------
# Repository role protocols
# ---------------------------------------------------------------------------


class SourceRepository(Protocol):
    async def record_source_decision(
        self,
        source: SourceMessage,
        claim_token: str,
        payload_json: str,
    ) -> bool: ...

    async def defer_unavailable_source_messages(
        self, channel_id: int, message_ids: tuple[int, ...], *, lease_seconds: int
    ) -> None: ...

    async def initialize(self) -> None: ...

    async def claim_source(
        self,
        source: SourceMessage,
        *,
        lease_seconds: int,
    ) -> str | None: ...

    async def mark_source_completed(
        self,
        source: SourceMessage,
        claim_token: str,
        *,
        reason: str | None = None,
    ) -> bool: ...

    async def mark_source_failed(
        self,
        source: SourceMessage,
        claim_token: str,
        error: str,
    ) -> bool: ...

    async def create_signal_batch_and_complete_source(
        self,
        items: Sequence[tuple[TradingIntent, ExecutionPlan]],
        position_actions: Sequence[PositionActionIntent],
        claim_token: str,
        *,
        planning_candidates: Sequence[PlanningCandidate] = (),
        isolated_assignments: Sequence[DemoIntentAssignment] | None = None,
        completion_reason: str | None = None,
    ) -> bool: ...

    async def reset_stale_processing_sources(
        self,
        lease_seconds: int,
    ) -> int: ...


class GuidanceRepository(Protocol):
    async def get_guidance(
        self,
        channel_id: int,
    ) -> tuple[str | None, str | None]: ...

    async def set_guidance(
        self,
        content: str,
        *,
        channel_id: int | None = None,
    ) -> None: ...


class ExecutionPolicyRepository(Protocol):
    async def get_execution_policy(self) -> ExecutionPolicy: ...

    async def set_execution_policy(self, policy: ExecutionPolicy) -> None: ...


class IntentRepository(Protocol):
    async def get_intent(self, intent_id: UUID) -> TradingIntent | None: ...

    async def get_execution_plan(
        self,
        intent_id: UUID,
    ) -> ExecutionPlan | None: ...

    async def update_execution_plan(self, plan: ExecutionPlan) -> None: ...

    async def claim_for_execution(
        self,
        intent_id: UUID,
        user_id: int | None,
        *,
        expected_approval_mode: ApprovalMode | None = None,
    ) -> bool: ...

    async def mark_skipped(
        self,
        intent_id: UUID,
        user_id: int,
    ) -> bool: ...

    async def mark_executed(
        self,
        intent_id: UUID,
        order_ids: tuple[str, ...],
    ) -> None: ...

    async def mark_failed(
        self,
        intent_id: UUID,
        error: str,
    ) -> None: ...

    async def record_entry_failure(
        self,
        intent_id: UUID,
        error: str,
        *,
        strategy_status: StrategyStatus | None,
    ) -> None: ...

    async def get_recent_source_intents(
        self,
        channel_id: int,
        *,
        limit: int = 50,
    ) -> tuple[TradingIntent, ...]: ...


class PositionActionRepository(Protocol):
    async def prepare_manual_action_delivery(
        self, action_id: UUID, *, max_age_seconds: int
    ) -> PositionActionIntent | None: ...

    async def get_position_action(
        self,
        action_id: UUID,
    ) -> PositionActionIntent | None: ...

    async def claim_position_action_for_execution(
        self,
        action_id: UUID,
        user_id: int | None,
        *,
        expected_approval_mode: ApprovalMode | None = None,
    ) -> bool: ...

    async def mark_position_action_skipped(
        self,
        action_id: UUID,
        user_id: int | None,
    ) -> bool: ...

    async def complete_position_action(
        self,
        action: PositionActionIntent,
        order_id: str,
    ) -> None: ...

    async def mark_position_action_failed(
        self,
        action_id: UUID,
        error: str,
    ) -> None: ...

    async def mark_position_action_uncertain(
        self,
        action_id: UUID,
        symbol: str,
        order_id: str | None,
        error: str,
    ) -> None: ...

    async def get_recent_executed_closes(
        self,
        *,
        limit: int = 100,
    ) -> tuple[PositionActionIntent, ...]: ...

    async def entry_cancellation_targets(
        self,
        action: PositionActionIntent,
    ) -> tuple[UUID, ...]: ...

    async def record_entry_cancellation(
        self,
        action: PositionActionIntent,
        targets: tuple[UUID, ...],
        *,
        complete: bool = False,
        flat: bool = False,
        error: str | None = None,
    ) -> None: ...


class PositionStrategyRepository(Protocol):
    async def ensure_position_strategy(self, plan: ExecutionPlan) -> None: ...

    async def get_active_position_strategies(
        self,
    ) -> tuple[tuple[PositionStrategy, ExecutionPlan], ...]: ...

    async def save_position_strategy(self, state: PositionStrategy) -> None: ...

    async def pause_conflicting_strategies(
        self, strategy_ids: tuple[UUID, ...], reason: str
    ) -> None: ...

    async def set_position_strategy_status(
        self,
        strategy_id: UUID,
        status: StrategyStatus,
    ) -> None: ...


class EntryReviewRepository(Protocol):
    async def save_entry_reviews(
        self,
        source: SourceMessage,
        claim_token: str,
        reviews: tuple[EntryReview, ...],
        fingerprint: str | None,
    ) -> bool: ...

    async def pending_entry_reviews(self) -> tuple[EntryReview, ...]: ...

    async def claim_entry_review(self, review: EntryReview) -> str | None: ...

    async def finish_entry_review(
        self, review: EntryReview, token: str, *, delivered: bool
    ) -> None: ...


class ManualDeliveryRepository(Protocol):
    async def pending_manual_deliveries(
        self,
    ) -> tuple[tuple[UUID, str], ...]: ...

    async def claim_manual_delivery(
        self,
        record_id: UUID,
    ) -> str | None: ...

    async def finish_manual_delivery(
        self,
        record_id: UUID,
        token: str,
        *,
        delivered: bool,
    ) -> None: ...

    async def reconcile_manual_deliveries(
        self,
        *,
        stale_after_seconds: float = 86400,
    ) -> tuple[int, int]: ...


class AutoOutcomeRepository(Protocol):
    async def ensure_auto_outcome_delivery(
        self, record_id: UUID, kind: str
    ) -> None: ...

    async def pending_auto_outcome_deliveries(self) -> tuple[tuple[UUID, str], ...]: ...

    async def get_recorded_auto_outcome(
        self, record_id: UUID, kind: str
    ) -> IntentExecutionOutcome | PositionActionExecutionOutcome | None: ...


class PnlRepository(Protocol):
    async def upsert_closed_pnl(
        self,
        records: Sequence[ClosedPnlRecord],
    ) -> None: ...

    async def get_account_pnl_sync_state(
        self,
    ) -> AccountPnlSyncState | None: ...

    async def mark_account_pnl_synced(
        self,
        *,
        history_start_at: datetime,
        last_synced_at: datetime,
    ) -> None: ...

    async def get_account_pnl_summary(self) -> AccountPnlSummary | None: ...


class RecoveryRepository(Protocol):
    async def pending_recovery_notices(
        self,
    ) -> tuple[tuple[UUID, ...], tuple[UUID, ...]]: ...

    async def acknowledge_recovery_notices(
        self, intent_ids: tuple[UUID, ...], action_ids: tuple[UUID, ...]
    ) -> None: ...

    async def quarantine_interrupted_executions(
        self,
    ) -> tuple[tuple[UUID, ...], tuple[UUID, ...]]: ...

    async def get_pending_auto_intent_ids(
        self,
        *,
        limit: int | None = None,
    ) -> tuple[UUID, ...]: ...

    async def get_pending_auto_action_ids(
        self,
        *,
        limit: int | None = None,
    ) -> tuple[UUID, ...]: ...


# ---------------------------------------------------------------------------
# Service-specific combined protocols
# ---------------------------------------------------------------------------


class PlanningCandidateRepository(Protocol):
    async def claim_planning_candidate(self) -> ClaimedPlanningCandidate | None: ...

    async def pending_transferred_auto_candidates(self) -> tuple[UUID, ...]: ...

    async def finish_planning_candidate(
        self, intent_id: UUID, claim_token: str, *, status: str, error: str
    ) -> bool: ...

    async def transfer_planning_candidate(
        self,
        claim: ClaimedPlanningCandidate,
        intent: TradingIntent,
        plan: ExecutionPlan,
    ) -> bool: ...


class SignalServiceStore(
    EntryReviewRepository,
    PlanningCandidateRepository,
    SourceRepository,
    GuidanceRepository,
    ExecutionPolicyRepository,
    IntentRepository,
    PositionActionRepository,
    PositionStrategyRepository,
    ManualDeliveryRepository,
    AutoOutcomeRepository,
    PnlRepository,
    RecoveryRepository,
    Protocol,
):
    """Everything SignalService needs from durable storage."""


class ZoneHistoryRepository(Protocol):
    async def prepare_zone_history_queries(
        self, symbols: Sequence[str], now_ms: int
    ) -> tuple[HistoryQuery, ...]: ...

    async def finish_zone_history_query(
        self,
        query: HistoryQuery,
        next_cursor: str,
        now_ms: int,
        *,
        error: str | None = None,
    ) -> None: ...


class ZoneLedgerRepository(Protocol):
    """Durable zone-allocation evidence the coordinator enrolls into."""

    async def register_zone(self, group_id: UUID, intent_id: UUID) -> None: ...

    async def bind_zone_order(self, order: ZoneOrder) -> None: ...

    async def record_zone_execution(self, execution: ZoneExecution) -> None: ...

    async def zone_bound_orders(self, group_id: UUID) -> tuple[ZoneOrder, ...]: ...

    async def zone_order_symbols(self) -> dict[str, tuple[UUID, ...]]: ...

    async def zone_execution_watermark(self, group_id: UUID) -> int | None: ...

    async def zone_group_snapshot(
        self,
        group_id: UUID,
        account: AccountStateSummary | None = None,
    ) -> dict: ...


class ExecutionCoordinatorStore(
    IntentRepository,
    PositionActionRepository,
    PositionStrategyRepository,
    ZoneLedgerRepository,
    Protocol,
):
    """Everything ExecutionCoordinator needs from durable storage."""

    async def mirror_refresh_eligible(self, intent_id: UUID) -> bool: ...

    async def save_mirror_refresh(
        self, parent_id: UUID, intent: TradingIntent, plan: ExecutionPlan
    ) -> bool: ...


class PositionSupervisorStore(
    PositionStrategyRepository,
    PositionActionRepository,
    IntentRepository,
    ZoneLedgerRepository,
    ZoneHistoryRepository,
    Protocol,
):
    """Everything PositionSupervisor needs from durable storage."""

    async def record_zone_execution_batch(
        self, executions: Sequence[ZoneExecution]
    ) -> None: ...


class StrategyAlertRepository(Protocol):
    async def get_pending_strategy_alerts(self) -> tuple[PositionStrategy, ...]: ...

    async def mark_strategy_alert_delivered(
        self, strategy_id: UUID, reason: str
    ) -> None: ...


class OperatorAttentionRepository(Protocol):
    async def get_operator_attention(
        self, *, limit: int, offset: int
    ) -> tuple[OperatorAttentionItem, ...]: ...


class ApprovalBotStore(
    IntentRepository,
    PositionActionRepository,
    StrategyAlertRepository,
    OperatorAttentionRepository,
    Protocol,
):
    """Everything ApprovalBot needs from durable storage."""


class SignalContextProviderStore(
    IntentRepository,
    PositionActionRepository,
    Protocol,
):
    """Everything SignalContextProvider needs from durable storage."""
