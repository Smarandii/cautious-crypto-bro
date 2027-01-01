from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from .bybit.entry_orders import mirror_entry_link_id
from .domain import (
    MIRROR_STRATEGY_VERSION,
    AccountPosition,
    AccountStateSummary,
    ExecutionPlan,
    ExecutionPolicy,
    PositionStrategy,
    Side,
)


class PortfolioRiskUnavailable(ValueError):
    """The current account risk cannot be bounded safely."""


def _verified_position_stop_loss(
    position: AccountPosition,
    account_state: AccountStateSummary,
    plans: tuple[ExecutionPlan, ...],
) -> Decimal | None:
    if position.stop_loss is not None:
        return position.stop_loss
    matching = tuple(
        plan
        for plan in plans
        if plan.symbol == position.symbol and plan.side is position.side
    )
    if len(matching) != 1:
        return None
    plan = matching[0]
    expected_side = Side.SHORT if position.side is Side.LONG else Side.LONG
    prefix = f"ccb-v2-{plan.intent_id.hex[:20]}-"
    expected_parents = {prefix + order.name.lower() for order in plan.entry_orders}
    covered = sum(
        (
            order.remaining_quantity
            for order in account_state.open_orders
            if (
                order.symbol == position.symbol
                and order.side is expected_side
                and order.stop_order_type == "PartialStopLoss"
                and order.trigger_price == plan.stop_loss
                and order.parent_order_link_id in expected_parents
                and bool(order.order_id)
                and order.remaining_quantity > 0
            )
        ),
        Decimal("0"),
    )
    return plan.stop_loss if covered == position.size else None


def open_stop_risk_usdt(
    account_state: AccountStateSummary,
    active_strategies: Iterable[tuple[PositionStrategy, ExecutionPlan]],
) -> Decimal:
    """Estimate current open risk from live stops and outstanding V2 entries."""
    plans = tuple(plan for _, plan in active_strategies)
    total = Decimal("0")

    for position in account_state.positions:
        stop_loss = _verified_position_stop_loss(position, account_state, plans)
        if stop_loss is None:
            raise PortfolioRiskUnavailable(
                f"{position.symbol} position has no exchange stop price"
            )
        if position.side is Side.LONG:
            loss_per_unit = max(
                Decimal("0"),
                position.avg_price - stop_loss,
            )
        else:
            loss_per_unit = max(
                Decimal("0"),
                stop_loss - position.avg_price,
            )
        total += position.size * loss_per_unit

    for order in account_state.open_orders:
        if (
            order.remaining_quantity <= 0
            or order.reduce_only
            or order.close_on_trigger
            or order.is_protective
        ):
            continue

        plan = next(
            (
                candidate
                for candidate in plans
                if _matches_entry_link(candidate, order.order_link_id)
            ),
            None,
        )
        if plan is None:
            raise PortfolioRiskUnavailable(
                f"{order.symbol} has an entry order without a known V2 or mirror stop plan"
            )

        if order.symbol != plan.symbol or order.side is not plan.side:
            raise PortfolioRiskUnavailable(
                f"{order.symbol} entry order does not match its plan"
            )

        entry_price = order.price or _planned_entry_price(plan, order.order_link_id)
        if entry_price is None:
            raise PortfolioRiskUnavailable(
                f"{order.symbol} entry order has no measurable price"
            )

        total += order.remaining_quantity * abs(entry_price - plan.stop_loss)

    return total


def _planned_entry_price(plan: ExecutionPlan, link_id: str) -> Decimal | None:
    entry_name = link_id.rsplit("-", 1)[-1].upper()
    for item in plan.entry_orders:
        if item.name.upper() == entry_name:
            return item.reference_price
    return None


def _matches_entry_link(plan: ExecutionPlan, link_id: str) -> bool:
    if plan.strategy_version == MIRROR_STRATEGY_VERSION:
        return link_id == mirror_entry_link_id(plan)
    return link_id.startswith(f"ccb-v2-{plan.intent_id.hex[:20]}-")


def policy_with_remaining_portfolio_risk(
    policy: ExecutionPolicy,
    remaining_risk_usdt: Decimal,
) -> ExecutionPolicy:
    """Limit one trade's risk budget without increasing its configured budget."""
    if remaining_risk_usdt <= 0:
        raise ValueError("No portfolio stop-risk capacity remains")

    current_budget = policy.risk_budget_usdt
    effective_budget = min(current_budget, remaining_risk_usdt)
    if effective_budget == current_budget:
        return policy

    if policy.trading_capital_usdt is None:
        raise ValueError("Execution policy has no frozen live-capital snapshot")

    effective_risk_pct = effective_budget * Decimal("100") / policy.trading_capital_usdt
    return policy.model_copy(update={"risk_per_trade_pct": effective_risk_pct})
