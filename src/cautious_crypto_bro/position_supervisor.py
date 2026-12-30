from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from .bybit import exchange_failure_reason
from .bybit.entry_orders import mirror_entry_link_id
from .domain import (
    MIRROR_STRATEGY_VERSION,
    AccountPosition,
    AccountStateSummary,
    ExecutionPlan,
    PositionStrategy,
    Side,
    StoreError,
    StrategyStatus,
    StrategyV2Policy,
    TradeExecutionError,
)
from .execution_history import (
    ZONE_EXECUTION_RECORD_INTERVAL_S,
    record_zone_executions,
)
from .ports import AccountGateway, PositionSupervisorStore
from .position_management._helpers import _find_position
from .position_management.drift_detector import (
    manual_override_reason,
    pre_install_position_drift_reason,
)
from .position_management.entry_expiry import (
    expire_mirror_entry,
    expire_stale_entries,
    pending_entry_link_ids,
    planned_entry_link_ids,
)
from .position_management.exit_installer import (
    ExitInstaller,
    ExitReplacementPositionChanged,
)
from .position_management.fill_detector import FillDetector
from .position_management.trailing_stop_manager import TrailingStopManager
from .supervision_health import publish_success

logger = logging.getLogger(__name__)


class _AccountStateUnavailable(TradeExecutionError):
    """No trustworthy shared account snapshot is available for this pass."""


class PositionSupervisor:
    def __init__(
        self,
        *,
        store: PositionSupervisorStore,
        executor: AccountGateway,
        mutation_lock: asyncio.Lock,
        poll_interval_seconds: float = 2.0,
        progress_path: Path | None = None,
        failure_retry_seconds: float = 30,
        report_state: Callable[[str | None], Awaitable[None]] | None = None,
        legacy_entry_ttl_minutes: int = 0,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("Supervisor poll interval must be positive")
        if failure_retry_seconds <= 0:
            raise ValueError("Supervisor failure retry interval must be positive")
        if legacy_entry_ttl_minutes < 0:
            raise ValueError("Legacy entry TTL must not be negative")

        self._store = store
        self._executor = executor
        self._mutation_lock = mutation_lock
        self._poll_interval_seconds = poll_interval_seconds
        self._progress_path = progress_path
        self._failure_retry_seconds = failure_retry_seconds
        self._report_state = report_state
        self._legacy_entry_ttl_minutes = legacy_entry_ttl_minutes
        self._reported_uncertain: set[UUID] = set()
        self._zone_execution_due_at = 0.0
        self._trailing_stop_manager = TrailingStopManager(executor=executor)
        self._fill_detector = FillDetector(executor=executor)
        self._exit_installer = ExitInstaller(
            executor=executor,
            trailing_stop_manager=self._trailing_stop_manager,
            fill_detector=self._fill_detector,
            store=store,
        )

    async def run(self) -> None:
        retry = self._failure_retry_seconds
        while True:
            delay = self._poll_interval_seconds
            try:
                await self.reconcile_once()
                self._publish_progress()
                retry = self._failure_retry_seconds
                await self._notify_state(None)

            except asyncio.CancelledError:
                raise

            except _AccountStateUnavailable as exc:
                delay = retry
                retry = min(retry * 2, 300)
                logger.warning(
                    "Supervision account unavailable; retry in %s seconds", delay
                )
                await self._notify_state(exchange_failure_reason(exc))
            except Exception as exc:
                logger.exception("Position supervisor reconciliation failed")
                await self._notify_state(exchange_failure_reason(exc))

            await asyncio.sleep(delay)

    async def _notify_state(self, reason: str | None) -> None:
        if self._report_state is not None:
            try:
                await self._report_state(reason)
            except Exception as exc:
                logger.warning(
                    "Supervision notification failed: %s", type(exc).__name__
                )

    def _publish_progress(self) -> None:
        if self._progress_path is None:
            return
        try:
            publish_success(self._progress_path)
        except OSError:
            # Visibility failure must not interrupt exchange protection work.
            logger.exception("Failed to publish successful supervision progress")

    async def _record_zone_executions(self) -> None:
        """Replay bounded pages against exact ownership, including terminal groups."""
        now = asyncio.get_running_loop().time()
        if now < self._zone_execution_due_at:
            return
        self._zone_execution_due_at = now + ZONE_EXECUTION_RECORD_INTERVAL_S
        await record_zone_executions(self._store, self._executor)

    async def reconcile_once(self) -> None:
        # The durable strategy snapshot must be loaded while holding the
        # same lock used for exchange mutations and quarantine writes.
        first_error: Exception | None = None

        async with self._mutation_lock:
            records = await self._store.get_active_position_strategies()

            await self._record_zone_executions()

            if not records:
                self._reported_uncertain.clear()
                return

            uncertain_ids = {
                state.strategy_id
                for state, _ in records
                if state.status is StrategyStatus.UNCERTAIN
            }
            self._reported_uncertain.intersection_update(uncertain_ids)

            account: AccountStateSummary | None = None

            by_symbol = self._strategies_by_symbol(records)

            for symbol, strategies in by_symbol.items():
                account, error = await self._reconcile_symbol_locked(
                    symbol,
                    strategies,
                    account,
                )

                if error is not None and first_error is None:
                    first_error = error

        # Preserve fail-closed startup and direct callers without starving
        # healthy symbols in the recurring supervisor loop.
        if first_error is not None:
            raise first_error

    @staticmethod
    def _strategies_by_symbol(
        records: Sequence[tuple[PositionStrategy, ExecutionPlan]],
    ) -> dict[str, list[tuple[PositionStrategy, ExecutionPlan]]]:
        by_symbol: dict[str, list[tuple[PositionStrategy, ExecutionPlan]]] = {}
        for state, plan in records:
            by_symbol.setdefault(state.symbol, []).append((state, plan))
        return by_symbol

    async def _reconcile_symbol_locked(
        self,
        symbol: str,
        strategies: list[tuple[PositionStrategy, ExecutionPlan]],
        account: AccountStateSummary | None,
    ) -> tuple[AccountStateSummary | None, Exception | None]:
        if len(strategies) != 1:
            logger.error(
                "Multiple active V2 strategies map to %s; pausing automation",
                symbol,
            )

            await self._store.pause_conflicting_strategies(
                tuple(state.strategy_id for state, _ in strategies),
                f"Multiple active strategies own {symbol}; manual ownership review required",
            )

            return account, None

        state, plan = strategies[0]

        if state.status is StrategyStatus.UNCERTAIN:
            if state.strategy_id not in self._reported_uncertain:
                logger.warning(
                    "Strategy %s %s is UNCERTAIN; leaving exchange state untouched",
                    state.strategy_id,
                    state.symbol,
                )
                self._reported_uncertain.add(state.strategy_id)
            return account, None

        if account is None:
            try:
                account = await self._executor.account_state()
            except TradeExecutionError as exc:
                # Grug, Chesterton's Fence (faithful paraphrase): retain fast
                # healthy-symbol protection; back off only a missing shared snapshot.
                raise _AccountStateUnavailable(
                    "Exchange account state unavailable"
                ) from exc

        try:
            return await self._reconcile_plan(state, plan, account), None
        except ExitReplacementPositionChanged as exc:
            await self._manual_override(state, account, str(exc))
            return None, None
        except StoreError:
            # All strategies share durable storage; no further trading
            # is safe when its state cannot be read or committed.
            raise
        except sqlite3.Error as exc:
            # Writes can expose SQLite errors directly; they affect every symbol.
            raise StoreError(f"SQLite reconciliation operation failed: {exc}") from exc
        except Exception as exc:
            logger.exception(
                "Strategy %s %s reconciliation failed",
                state.strategy_id,
                symbol,
            )
            # A mutation may have succeeded before the error. Refresh
            # account state before reconciling another strategy.
            return None, exc

    async def _reconcile_plan(
        self, state: PositionStrategy, plan: ExecutionPlan, account: AccountStateSummary
    ) -> AccountStateSummary:
        if plan.strategy_version == MIRROR_STRATEGY_VERSION:
            return await self._reconcile_mirror(state, plan, account)
        return await self._reconcile(state, plan, account)

    async def _blocked_reconcile_outcome(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition | None,
        pending_entries: tuple[str, ...],
    ) -> AccountStateSummary | None:
        if state.status is StrategyStatus.CLOSING:
            return await self._handle_closing(state, account, position)

        if position is None:
            account, expiry_handled = await self._handle_expired_entries(
                state, plan, account
            )
            if expiry_handled:
                return account
            return await self._handle_missing_position(
                state,
                pending_entries,
                account,
            )

        drift = pre_install_position_drift_reason(state, plan, position)
        if drift is not None:
            return await self._manual_override(state, account, drift)

        return None

    async def _reconcile(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
    ) -> AccountStateSummary:
        position = self._position(state, account)
        pending_entries = self._pending_entries(state, account)

        blocked = await self._blocked_reconcile_outcome(
            state,
            plan,
            account,
            position,
            pending_entries,
        )

        if blocked is not None:
            return blocked

        assert position is not None

        if state.installing_exits:
            return await self._handle_installing_exits(
                state,
                plan,
                account,
                position,
            )

        override_reason = self._manual_override_reason(
            state,
            plan,
            account,
            position,
        )

        if override_reason is not None:
            return await self._manual_override(
                state,
                account,
                override_reason,
            )

        # Complete interrupted protection handoffs even when the exit
        # revision was persisted on a previous reconciliation.
        if self._exit_installer.partial_stops(state, plan, account):
            # Legacy plans have no fixed-exit snapshot. Preserve their existing
            # verified stop handoff before the later manual-review pause.
            if state.expected_exits is not None:
                exit_drift = await self._fill_detector.drift_reason(state, account)
                if exit_drift is not None:
                    return await self._confirm_exit_drift_or_close(
                        state, account, exit_drift
                    )
            account = await self._exit_installer.handoff_partial_stops(
                state,
                plan,
                position,
                account,
            )
            position = self._position(state, account)
            if position is None:
                return account

        exit_drift = await self._fill_detector.drift_reason(state, account)
        if exit_drift is not None:
            return await self._confirm_exit_drift_or_close(state, account, exit_drift)

        # Live positions must pass drift validation before expiry can cancel
        # entries or replace protection.
        account, expiry_handled = await self._handle_expired_entries(
            state, plan, account
        )
        position = self._position(state, account)
        if expiry_handled or position is None:
            return account

        return await self._reconcile_live_position(state, plan, account, position)

    async def _reconcile_mirror(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
    ) -> AccountStateSummary:
        link_id = mirror_entry_link_id(plan)
        order = await self._executor.strategy_order(plan.symbol, link_id)
        if (
            order is None
            or order.symbol != plan.symbol
            or order.order_link_id != link_id
            or order.side is not plan.side
            or order.reduce_only
            or order.quantity != plan.orders[0].quantity
            or order.executed_quantity > order.quantity
        ):
            return await self._manual_override(
                state, account, "Mirror entry ownership unverified"
            )

        account = await self._executor.account_state()
        positions = tuple(p for p in account.positions if p.symbol == plan.symbol)
        if not positions:
            if order.status in {
                "Filled",
                "Cancelled",
                "PartiallyFilledCanceled",
                "Rejected",
                "Deactivated",
            } and not any(
                entry.order_link_id == link_id for entry in account.open_orders
            ):
                await self._save(
                    state.model_copy(update={"status": StrategyStatus.CLOSED})
                )
            return await expire_mirror_entry(
                state,
                plan,
                account,
                order,
                executor=self._executor,
                legacy_entry_ttl_minutes=self._legacy_entry_ttl_minutes,
            )
        if len(positions) != 1:
            return await self._manual_override(
                state, account, "Mirror position ownership ambiguous"
            )
        position = positions[0]
        if position.side is not plan.side or position.size != order.executed_quantity:
            return await self._manual_override(
                state, account, "Mirror position does not match saved entry fill"
            )
        if (
            position.stop_loss != plan.stop_loss
            or position.take_profit != plan.take_profit
            or position.trailing_stop not in (None, Decimal(0))
        ):
            return await self._manual_override(
                state, account, "Mirror exchange protection differs from saved plan"
            )
        if (
            position.size * abs(position.avg_price - plan.stop_loss)
            > plan.policy.risk_budget_usdt
        ):
            return await self._manual_override(
                state, account, "Mirror fill exceeded the saved risk budget"
            )
        if (
            state.status is not StrategyStatus.OPEN_RISK
            or state.last_position_qty != position.size
        ):
            await self._save(
                state.model_copy(
                    update={
                        "status": StrategyStatus.OPEN_RISK,
                        "last_position_qty": position.size,
                        "last_avg_price": position.avg_price,
                        "protected_stop_loss": plan.stop_loss,
                    }
                )
            )
        return await expire_mirror_entry(
            state,
            plan,
            account,
            order,
            executor=self._executor,
            legacy_entry_ttl_minutes=self._legacy_entry_ttl_minutes,
        )

    async def _reconcile_live_position(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition,
    ) -> AccountStateSummary:
        live_r = self._live_r(
            position,
            plan.stop_loss,
        )

        strategy = plan.policy.strategy_v2

        if not state.entry_frozen:
            return await self._handle_entry_building(
                state,
                plan,
                account,
                position,
                live_r,
                strategy,
            )

        if state.rebalance_needed:
            return await self._handle_rebalance(
                state,
                plan,
                account,
                strategy,
            )

        return await self._handle_profit_management(
            state,
            plan,
            account,
            position,
            live_r,
            strategy,
        )

    async def _handle_closing(
        self,
        state: PositionStrategy,
        account: AccountStateSummary,
        position: AccountPosition | None,
    ) -> AccountStateSummary:
        if position is None:
            return await self._handle_missing_position(
                state, self._pending_entries(state, account), account
            )

        await self._save(
            state.model_copy(
                update={
                    "last_position_qty": (position.size),
                    "last_avg_price": (position.avg_price),
                }
            )
        )
        return account

    async def _handle_missing_position(
        self,
        state: PositionStrategy,
        pending_entries: tuple[str, ...],
        account: AccountStateSummary,
    ) -> AccountStateSummary:
        if (
            state.last_position_qty is not None
            or state.status is StrategyStatus.CLOSING
        ):
            if pending_entries:
                for order in account.open_orders:
                    if (
                        order.symbol == state.symbol
                        and order.kind == "ENTRY"
                        and order.order_link_id in pending_entries
                    ):
                        await self._executor.cancel_order(state.symbol, order.order_id)
            return await self._close_if_flat(state)
        return account

    async def _close_if_flat(self, state: PositionStrategy) -> AccountStateSummary:
        # Positions and orders come from separate requests. Even a snapshot
        # with no pending entries can miss a fill between those requests.
        account = await self._executor.account_state()
        if self._position(state, account) is None and not self._pending_entries(
            state, account
        ):
            await self._save(
                state.model_copy(
                    update={
                        "status": (StrategyStatus.CLOSED),
                    }
                )
            )
        return account

    async def _confirm_exit_drift_or_close(
        self,
        state: PositionStrategy,
        account: AccountStateSummary,
        exit_drift: str,
    ) -> AccountStateSummary:
        refreshed = await self._executor.account_state()
        if self._position(state, refreshed) is None:
            return await self._handle_missing_position(
                state, self._pending_entries(state, refreshed), refreshed
            )
        return await self._manual_override(state, account, exit_drift)

    async def _manual_override(
        self,
        state: PositionStrategy,
        account: AccountStateSummary,
        reason: str,
    ) -> AccountStateSummary:
        if reason != "position side mismatch" and reason != "invalid stop loss":
            logger.warning(
                "Strategy %s %s -> MANUAL_OVERRIDE: %s",
                state.strategy_id,
                state.symbol,
                reason,
            )

        await self._save(
            state.model_copy(
                update={
                    "status": (StrategyStatus.MANUAL_OVERRIDE),
                    "pause_reason": reason,
                    "pause_notified": False,
                }
            )
        )
        return account

    async def _handle_installing_exits(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition,
    ) -> AccountStateSummary:
        exit_drift = await self._fill_detector.drift_reason(state, account)
        if exit_drift is not None:
            return await self._manual_override(state, account, exit_drift)
        # Resume the same revision and sizing snapshot; completed orders retain
        # their unique IDs in exchange history and must never be resubmitted.
        snapshot = replace(
            position,
            size=state.last_position_qty or position.size,
            avg_price=state.last_avg_price or position.avg_price,
        )
        (
            account,
            stop,
            trail,
            expected_exits,
        ) = await self._exit_installer.install_structure(
            state,
            plan,
            snapshot,
            account,
            enable_trailing=state.trailing_active,
        )
        await self._save(
            state.model_copy(
                update={
                    "installing_exits": False,
                    "protected_stop_loss": stop,
                    "trailing_distance": trail,
                    "expected_exits": expected_exits,
                    "status": (
                        StrategyStatus.PROFIT_PROTECTED
                        if state.trailing_active
                        else StrategyStatus.OPEN_RISK
                    ),
                }
            )
        )
        return account

    async def _handle_entry_building(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition,
        live_r: Decimal,
        strategy: StrategyV2Policy,
    ) -> AccountStateSummary:
        # JSON mode preserves decimal scale, just like the SQLite text columns.
        original = state.model_dump(mode="json")
        previous_position_qty = state.last_position_qty

        state, fixed_exit_filled = await self._fill_detector.detect(
            state,
            account,
            position,
        )

        if fixed_exit_filled:
            return await self._reconcile_after_fixed_exit(state, plan, account)

        position_grew = (
            previous_position_qty is not None and position.size > previous_position_qty
        )

        structure_missing = state.exit_revision == 0

        base_quantity = max(
            (state.base_position_qty or Decimal("0")),
            position.size,
        )

        state = state.model_copy(
            update={
                "status": (StrategyStatus.OPEN_RISK),
                "base_position_qty": (base_quantity),
                "last_position_qty": (position.size),
                "last_avg_price": (position.avg_price),
            }
        )

        should_freeze = (
            fixed_exit_filled
            or (live_r >= strategy.trailing_activation_r)
            or state.rebalance_needed
        )

        if should_freeze:
            return await self._freeze_entries(state, plan, account, strategy)

        reinstall_structure = structure_missing or position_grew
        if not reinstall_structure and state.model_dump(mode="json") == original:
            return account

        return await self._continue_accumulation(
            state,
            plan,
            position,
            account,
            reinstall_structure=reinstall_structure,
        )

    async def _reconcile_after_fixed_exit(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
    ) -> AccountStateSummary:
        await self._executor.cancel_pending_entries(state.symbol)
        account = await self._executor.account_state()
        updated_position = self._position(state, account)
        if updated_position is None:
            return await self._close_if_flat(state)
        state = state.model_copy(
            update={
                "entry_frozen": True,
                "last_position_qty": updated_position.size,
                "last_avg_price": updated_position.avg_price,
            }
        )
        await self._save(state)
        return await self._reconcile(state, plan, account)

    async def _continue_accumulation(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        position: AccountPosition,
        account: AccountStateSummary,
        *,
        reinstall_structure: bool,
    ) -> AccountStateSummary:
        if reinstall_structure:
            state = state.model_copy(
                update={
                    "exit_revision": (state.exit_revision + 1),
                }
            )

            state, account = await self._install_structure(
                state,
                plan,
                position,
                account,
                enable_trailing=False,
            )

        await self._save(state)
        return account

    async def _freeze_entries(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        strategy: StrategyV2Policy,
        *,
        cancel_pending: bool = True,
    ) -> AccountStateSummary:
        if cancel_pending:
            await self._executor.cancel_pending_entries(state.symbol)
        # Snapshots read positions before orders. After confirming no entries,
        # read positions again to include fills during that confirmation.
        for _ in range(2):
            account = await self._executor.account_state()
            if self._pending_entries(state, account):
                raise TradeExecutionError(
                    "Bybit entry cancellation is not confirmed; refusing to freeze quantity"
                )
        updated_position = self._position(state, account)

        if updated_position is None:
            return await self._close_if_flat(state)

        live_r = self._live_r(
            updated_position,
            plan.stop_loss,
        )

        state = state.model_copy(
            update={
                "entry_frozen": True,
                "base_position_qty": (updated_position.size),
                "last_position_qty": (updated_position.size),
                "last_avg_price": (updated_position.avg_price),
                "exit_revision": (state.exit_revision + 1),
                "rebalance_needed": False,
            }
        )

        trailing_enabled = live_r >= strategy.trailing_activation_r

        state, account = await self._install_structure(
            state,
            plan,
            updated_position,
            account,
            enable_trailing=trailing_enabled,
        )

        state = state.model_copy(
            update={
                "status": (
                    StrategyStatus.PROFIT_PROTECTED
                    if trailing_enabled
                    else StrategyStatus.OPEN_RISK
                ),
                "trailing_active": trailing_enabled,
            }
        )

        await self._save(state)
        return account

    async def _install_structure(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        position: AccountPosition,
        account: AccountStateSummary,
        *,
        enable_trailing: bool,
    ) -> tuple[PositionStrategy, AccountStateSummary]:
        (
            account,
            installed_stop,
            installed_trail,
            expected_exits,
        ) = await self._exit_installer.install_structure(
            state,
            plan,
            position,
            account,
            enable_trailing=enable_trailing,
        )

        return (
            state.model_copy(
                update={
                    "protected_stop_loss": (installed_stop),
                    "trailing_distance": (installed_trail),
                    "expected_exits": expected_exits,
                }
            ),
            account,
        )

    async def _handle_rebalance(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        strategy: StrategyV2Policy,
    ) -> AccountStateSummary:
        account = await self._executor.account_state()
        position = self._position(state, account)

        if position is None:
            return await self._close_if_flat(state)

        live_r = self._live_r(
            position,
            plan.stop_loss,
        )

        state = state.model_copy(
            update={
                "base_position_qty": (position.size),
                "last_position_qty": (position.size),
                "last_avg_price": (position.avg_price),
                "exit_revision": (state.exit_revision + 1),
                "rebalance_needed": False,
            }
        )

        trailing = state.trailing_active or (live_r >= strategy.trailing_activation_r)

        (
            account,
            installed_stop,
            installed_trail,
            expected_exits,
        ) = await self._exit_installer.install_structure(
            state,
            plan,
            position,
            account,
            enable_trailing=trailing,
        )

        state = state.model_copy(
            update={
                "trailing_active": trailing,
                "protected_stop_loss": (installed_stop),
                "trailing_distance": (installed_trail),
                "expected_exits": expected_exits,
                "status": (
                    StrategyStatus.PROFIT_PROTECTED
                    if trailing
                    else StrategyStatus.OPEN_RISK
                ),
            }
        )

        await self._save(state)
        return account

    async def _handle_profit_management(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition,
        live_r: Decimal,
        strategy: StrategyV2Policy,
    ) -> AccountStateSummary:
        original = state.model_dump(mode="json")
        current_position = position

        state, _ = await self._fill_detector.detect(
            state,
            account,
            current_position,
        )

        if not state.trailing_active and (live_r >= strategy.trailing_activation_r):
            await self._executor.cancel_pending_entries(state.symbol)
            context = await self._executor.market_context(state.symbol)

            trailing_distance = self._trailing_stop_manager.trailing_distance(
                plan,
                current_position,
                context,
            )

            protected_stop = self._trailing_stop_manager.protected_stop(
                plan,
                current_position,
                context,
                previous=(state.protected_stop_loss),
            )

            await self._executor.set_position_protection(
                state.symbol,
                protected_stop,
                trailing_distance=(trailing_distance),
            )

            account = await self._executor.account_state()
            verified_position = self._position(state, account)

            if verified_position is None:
                return await self._close_if_flat(state)

            self._trailing_stop_manager.verify_protection(
                verified_position,
                protected_stop,
                trailing_distance,
            )

            current_position = verified_position

            state = state.model_copy(
                update={
                    "trailing_active": True,
                    "protected_stop_loss": (protected_stop),
                    "trailing_distance": (trailing_distance),
                    "status": (StrategyStatus.PROFIT_PROTECTED),
                }
            )

        state = state.model_copy(
            update={
                "last_position_qty": (current_position.size),
                "last_avg_price": (current_position.avg_price),
            }
        )

        if state.model_dump(mode="json") != original:
            await self._save(state)
        return account

    def _manual_override_reason(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition,
    ) -> str | None:
        return manual_override_reason(
            state,
            plan,
            account,
            position,
            exit_installer=self._exit_installer,
        )

    _position = staticmethod(_find_position)
    _pending_entries = staticmethod(pending_entry_link_ids)
    _planned_entry_link_ids = staticmethod(planned_entry_link_ids)

    async def _handle_expired_entries(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
    ) -> tuple[AccountStateSummary, bool]:
        position = self._position(state, account)
        account, expired = await self._expire_stale_entries(
            state,
            plan,
            account,
            position,
        )
        if not expired:
            return account, False

        position = self._position(state, account)
        pending_entries = self._pending_entries(state, account)
        if position is None and not pending_entries:
            return await self._close_if_flat(state), True
        if position is not None and not state.entry_frozen:
            account = await self._freeze_entries(
                state,
                plan,
                account,
                plan.policy.strategy_v2,
                cancel_pending=False,
            )
            return account, True
        return account, False

    async def _expire_stale_entries(
        self,
        state: PositionStrategy,
        plan: ExecutionPlan,
        account: AccountStateSummary,
        position: AccountPosition | None,
    ) -> tuple[AccountStateSummary, bool]:
        return await expire_stale_entries(
            state,
            plan,
            account,
            position,
            executor=self._executor,
            legacy_entry_ttl_minutes=self._legacy_entry_ttl_minutes,
        )

    @staticmethod
    def _live_r(
        position: AccountPosition,
        stop_loss: Decimal,
    ) -> Decimal:
        distance = abs(position.avg_price - stop_loss)

        if position.side is Side.LONG:
            favorable = position.mark_price - position.avg_price
        else:
            favorable = position.avg_price - position.mark_price

        return favorable / distance

    async def _save(
        self,
        state: PositionStrategy,
    ) -> None:
        await self._store.save_position_strategy(
            state.model_copy(
                update={
                    "updated_at": (datetime.now(UTC)),
                }
            )
        )
