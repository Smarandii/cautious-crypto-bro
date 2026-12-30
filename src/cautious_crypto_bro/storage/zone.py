from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from uuid import UUID

import aiosqlite

from ..domain import (
    AccountOrder,
    AccountStateSummary,
    ExecutionPlan,
    Side,
    SourceMessage,
    StoreError,
    TradingIntent,
)
from ..zone_ledger import ZoneExecution, ZoneOrder
from ._connection import _Store, sqlite_connection

_GROUP_ORDERS = (
    "SELECT o.payload_json FROM zone_orders o "
    "JOIN zone_allocations z USING(zone_id) WHERE z.group_id=?"
)
_GROUP_EXECUTIONS = (
    "SELECT e.payload_json FROM zone_executions e JOIN zone_orders o USING(order_id) "
    "JOIN zone_allocations z USING(zone_id) WHERE z.group_id=?"
)


async def _group_payloads(
    db: aiosqlite.Connection, group_id: UUID, sql: str, rowid: str
) -> list[str]:
    # An indexed join groups rows by zone or order. Preserve ledger order
    # for the public bindings, native stop coverage and Decimal summation.
    params = (str(group_id),)
    try:
        cursor = await db.execute(f"{sql} ORDER BY {rowid}", params)
    except aiosqlite.OperationalError as exc:
        # A custom view or WITHOUT ROWID table only supports the original read.
        if str(exc) != f"no such column: {rowid}":
            raise
        cursor = await db.execute(sql, params)
    return [row[0] for row in await cursor.fetchall()]


def _order_matches_binding(order: AccountOrder, binding: ZoneOrder, side: Side) -> bool:
    opening = binding.role == "ENTRY"
    expected_side = (
        side if opening else (Side.SHORT if side is Side.LONG else Side.LONG)
    )
    closing_order = order.reduce_only or order.close_on_trigger or order.is_protective
    if binding.parent_order_link_id:
        expected_kind = "SL" if binding.role == "STOP" else "TP"
        if (
            order.parent_order_link_id != binding.parent_order_link_id
            or order.kind != expected_kind
            or order.trigger_price is None
            or order.trigger_price <= 0
        ):
            return False
    return (
        order.order_link_id == binding.order_link_id
        and order.parent_order_link_id == binding.parent_order_link_id
        and order.side is expected_side
        and order.quantity == binding.quantity
        and Decimal("0") <= order.remaining_quantity <= order.quantity
        and closing_order != opening
    )


def _zone_balances(
    zones: list[tuple[str, str]],
    orders: list[ZoneOrder],
    executions: list[ZoneExecution],
) -> tuple[list[dict], list[str]]:
    balances = []
    issues = []
    for zone_id, plan_json in zones:
        plan = ExecutionPlan.model_validate_json(plan_json)
        owned = {
            order.order_id: order for order in orders if str(order.zone_id) == zone_id
        }
        fills = [fill for fill in executions if fill.order_id in owned]
        entered = sum(
            (fill.quantity for fill in fills if owned[fill.order_id].role == "ENTRY"),
            Decimal("0"),
        )
        closed = sum(
            (fill.quantity for fill in fills if owned[fill.order_id].role != "ENTRY"),
            Decimal("0"),
        )
        if closed > entered:
            issues.append("ZONE_OVERCLOSED")
        for order in owned.values():
            if (
                sum(
                    (
                        fill.quantity
                        for fill in fills
                        if fill.order_id == order.order_id
                    ),
                    Decimal("0"),
                )
                > order.quantity
            ):
                issues.append("ORDER_OVERFILLED")
        balances.append(
            {
                "zone_id": zone_id,
                "risk_budget_usdt": plan.policy.risk_budget_usdt,
                "entered_quantity": entered,
                "closed_quantity": closed,
                "remaining_quantity": entered - closed,
            }
        )
    return balances, issues


def _child_stop_coverage(
    child: ZoneOrder,
    observed: list[AccountOrder],
    remaining: Decimal,
    side: Side,
    stop_loss: Decimal,
) -> tuple[Decimal, set[str]]:
    matches = [order for order in observed if order.order_id == child.order_id]
    if not matches:
        return Decimal("0"), set()
    if len(matches) != 1:
        return Decimal("0"), {"DUPLICATE_NATIVE_ORDER"}
    order = matches[0]
    issues = set()
    if remaining == 0 and order.remaining_quantity > 0:
        issues.add("STALE_NATIVE_CHILD")
    if child.role == "EXIT" and order.remaining_quantity > remaining:
        issues.add("NATIVE_EXIT_OVERSIZED")
    if child.role != "STOP":
        return Decimal("0"), issues
    if (
        not _order_matches_binding(order, child, side)
        or order.status != "Untriggered"
        or order.order_type != "Market"
        or not (order.reduce_only or order.close_on_trigger)
        or order.trigger_price != stop_loss
        or order.executed_quantity != 0
    ):
        issues.add("NATIVE_STOP_INVALID")
        return Decimal("0"), issues
    return order.remaining_quantity, issues


def _parent_stop_snapshot(
    parent: ZoneOrder,
    remaining: Decimal,
    orders: list[ZoneOrder],
    observed: list[AccountOrder],
    side: Side,
    stop_loss: Decimal,
    ambiguous: bool,
) -> dict:
    issues = set()
    covered = Decimal("0")
    if ambiguous:
        issues.add("UNALLOCATED_PARENT_REDUCTION")
    if remaining < 0:
        issues.add("PARENT_OVERCLOSED")
    children = [
        child
        for child in orders
        if child.zone_id == parent.zone_id
        and child.parent_order_link_id == parent.order_link_id
    ]
    for child in children:
        quantity, child_issues = _child_stop_coverage(
            child, observed, remaining, side, stop_loss
        )
        covered += quantity
        issues.update(child_issues)
    if covered < remaining:
        issues.add("NATIVE_STOP_UNDERCOVERED")
    elif covered > remaining:
        issues.add("NATIVE_STOP_OVERCOVERED")
    return {
        "zone_id": str(parent.zone_id),
        "entry_order_id": parent.order_id,
        "remaining_quantity": None if ambiguous else remaining,
        "covered_quantity": covered,
        "issues": tuple(sorted(issues)),
    }


def _native_stop_snapshot(
    zones: list[tuple[str, str]],
    orders: list[ZoneOrder],
    executions: list[ZoneExecution],
    account: AccountStateSummary | None,
    symbol: str,
    side: Side,
    quantity_issues: list[str],
) -> dict:
    """Observe frozen-stop coverage; never authorize exchange mutations."""
    if account is None:
        return {
            "native_stop_coverage_verified": None,
            "native_stop_issues": (),
            "native_stop_coverage": [],
        }
    plans = {zone: ExecutionPlan.model_validate_json(plan) for zone, plan in zones}
    known = {order.order_id: order for order in orders}
    entries = {order.order_link_id: order for order in orders if order.role == "ENTRY"}
    entered = {order.order_id: Decimal("0") for order in entries.values()}
    closed = dict(entered)
    ambiguous_zones = set()
    for execution in executions:
        binding = known[execution.order_id]
        if binding.role == "ENTRY":
            entered[binding.order_id] += execution.quantity
        else:
            parent = entries.get(binding.parent_order_link_id)
            # Zen of Python: "In the face of ambiguity, refuse the temptation
            # to guess." A net reduction cannot select an entry allocation.
            if parent is None or parent.zone_id != binding.zone_id:
                ambiguous_zones.add(binding.zone_id)
            else:
                closed[parent.order_id] += execution.quantity
    issues = {"QUANTITY_NOT_RECONCILED"} if quantity_issues else set()
    if any(
        p.symbol == symbol and (p.stop_loss or p.trailing_stop or p.take_profit)
        for p in account.positions
    ):
        issues.add("UNSCOPED_POSITION_PROTECTION")
    observed = [order for order in account.open_orders if order.symbol == symbol]
    if any(
        order.order_id in known
        and known[order.order_id].role != "ENTRY"
        and not known[order.order_id].parent_order_link_id
        for order in observed
    ):
        issues.add("UNSCOPED_CLOSING_ORDER")
    rows = []
    active = False
    for parent in entries.values():
        remaining = entered[parent.order_id] - closed[parent.order_id]
        active = active or remaining > 0
        row = _parent_stop_snapshot(
            parent,
            remaining,
            orders,
            observed,
            side,
            plans[str(parent.zone_id)].stop_loss,
            parent.zone_id in ambiguous_zones,
        )
        issues.update(row["issues"])
        rows.append(row)
    if not active:
        issues.add("NO_LIVE_ALLOCATION")
    return {
        "native_stop_coverage_verified": not issues,
        "native_stop_issues": tuple(sorted(issues)),
        "native_stop_coverage": rows,
    }


async def _is_new_zone_execution(
    db: aiosqlite.Connection, execution: ZoneExecution
) -> bool:
    cursor = await db.execute(
        "SELECT o.payload_json,g.side FROM zone_orders o "
        "JOIN zone_allocations z USING(zone_id) JOIN zone_groups g USING(group_id) "
        "WHERE o.order_id=?",
        (execution.order_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise StoreError("Execution has no confirmed zone order owner")
    order = ZoneOrder.model_validate_json(row[0])
    opening = order.role == "ENTRY"
    expected_side = (
        Side(row[1]) if opening else (Side.SHORT if row[1] == "LONG" else Side.LONG)
    )
    expected_closed = Decimal("0") if opening else execution.quantity
    if (
        execution.side is not expected_side
        or execution.closed_quantity != expected_closed
    ):
        raise StoreError(
            "Execution direction/closed quantity conflicts with its order role"
        )
    cursor = await db.execute(
        "SELECT payload_json FROM zone_executions WHERE execution_id=?",
        (execution.execution_id,),
    )
    old = await cursor.fetchone()
    if old is None:
        return True
    if ZoneExecution.model_validate_json(old[0]) != execution:
        raise StoreError("Exchange execution identity conflicts with retained evidence")
    return False


class ZoneLedgerRepositoryImpl(_Store):
    async def register_zone(self, group_id: UUID, intent_id: UUID) -> None:
        """Freeze a saved plan and lineage; do not enroll it in live supervision."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT p.payload_json,i.payload_json FROM execution_plans p "
                "JOIN intents i USING(intent_id) WHERE p.intent_id=?",
                (str(intent_id),),
            )
            row = await cursor.fetchone()
            if row is None:
                raise StoreError("Zone requires a saved intent and plan")
            plan = ExecutionPlan.model_validate_json(row[0])
            intent = TradingIntent.model_validate_json(row[1])
            if plan.intent_id != intent_id or intent.intent_id != intent_id:
                raise StoreError("Zone plan identity does not match its intent")
            if plan.symbol != intent.symbol or plan.side is not intent.side:
                raise StoreError("Zone plan geometry does not match its intent")
            if plan.strategy_version != 2 or plan.policy.risk_budget_usdt <= 0:
                raise StoreError("Zone requires a positive frozen Strategy V2 budget")
            await db.execute(
                "INSERT OR IGNORE INTO zone_groups(group_id,symbol,side) VALUES (?,?,?)",
                (str(group_id), plan.symbol, plan.side.value),
            )
            cursor = await db.execute(
                "SELECT symbol,side FROM zone_groups WHERE group_id=?", (str(group_id),)
            )
            group_row = await cursor.fetchone()
            if group_row is None or tuple(group_row) != (plan.symbol, plan.side.value):
                raise StoreError("Zone group symbol/side conflict")
            values = (
                str(group_id),
                plan.model_dump_json(),
                intent.source.model_dump_json(),
            )
            cursor = await db.execute(
                "SELECT group_id,plan_json,source_json FROM zone_allocations WHERE zone_id=?",
                (str(intent_id),),
            )
            old = await cursor.fetchone()
            if old is not None:
                if (
                    old[0] != str(group_id)
                    or ExecutionPlan.model_validate_json(old[1]) != plan
                    or SourceMessage.model_validate_json(old[2]) != intent.source
                ):
                    raise StoreError("Frozen zone allocation cannot be replaced")
            else:
                await db.execute(
                    "INSERT INTO zone_allocations(zone_id,group_id,plan_json,source_json) VALUES (?,?,?,?)",
                    (str(intent_id), *values),
                )
            await db.commit()

    async def bind_zone_order(self, order: ZoneOrder) -> None:
        """Bind a confirmed order identity once; prefixes never infer ownership."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT 1 FROM zone_allocations WHERE zone_id=?", (str(order.zone_id),)
            )
            if await cursor.fetchone() is None:
                raise StoreError("Order has no registered zone")
            if order.parent_order_link_id:
                cursor = await db.execute(
                    "SELECT payload_json FROM zone_orders WHERE order_link_id=?",
                    (order.parent_order_link_id,),
                )
                row = await cursor.fetchone()
                parent = ZoneOrder.model_validate_json(row[0]) if row else None
                if (
                    parent is None
                    or parent.zone_id != order.zone_id
                    or parent.role != "ENTRY"
                    or order.quantity > parent.quantity
                ):
                    raise StoreError(
                        "Native child requires a same-zone confirmed ENTRY parent"
                    )
            cursor = await db.execute(
                "SELECT payload_json FROM zone_orders WHERE order_id=? OR order_link_id=?",
                (order.order_id, order.order_link_id or None),
            )
            rows = list(await cursor.fetchall())
            if rows:
                if len(rows) != 1 or ZoneOrder.model_validate_json(rows[0][0]) != order:
                    raise StoreError(
                        "Exchange order identity already belongs to another allocation"
                    )
            else:
                await db.execute(
                    "INSERT INTO zone_orders(order_id,zone_id,order_link_id,payload_json) VALUES (?,?,?,?)",
                    (
                        order.order_id,
                        str(order.zone_id),
                        order.order_link_id or None,
                        order.model_dump_json(),
                    ),
                )
            await db.commit()

    async def record_zone_execution(self, execution: ZoneExecution) -> None:
        await self.record_zone_execution_batch((execution,))

    async def record_zone_execution_batch(
        self, executions: Sequence[ZoneExecution]
    ) -> None:
        """Reuse the connection but keep every verified fill independently durable."""
        if not executions:
            return
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            for execution in executions:
                # A retry after interruption may omit already observed fills.
                await db.execute("BEGIN IMMEDIATE")
                if await _is_new_zone_execution(db, execution):
                    await db.execute(
                        "INSERT INTO zone_executions(execution_id,order_id,payload_json) VALUES (?,?,?)",
                        (
                            execution.execution_id,
                            execution.order_id,
                            execution.model_dump_json(),
                        ),
                    )
                await db.commit()

    async def zone_bound_orders(self, group_id: UUID) -> tuple[ZoneOrder, ...]:
        """Confirmed order identities bound to a group's zones."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA query_only=ON")
            await db.execute("BEGIN")
            payloads = await _group_payloads(db, group_id, _GROUP_ORDERS, "o.rowid")
            return tuple(ZoneOrder.model_validate_json(payload) for payload in payloads)

    async def zone_order_symbols(self) -> dict[str, tuple[UUID, ...]]:
        """Group ids per symbol, only for groups with confirmed bindings."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA query_only=ON")
            await db.execute("BEGIN")
            cursor = await db.execute(
                "SELECT g.symbol, g.group_id FROM zone_groups g WHERE EXISTS ("
                "SELECT 1 FROM zone_orders o "
                "JOIN zone_allocations z USING(zone_id) "
                "WHERE z.group_id = g.group_id)"
            )
            rows = await cursor.fetchall()
        groups: dict[str, list[UUID]] = {}
        for symbol, group_id in rows:
            groups.setdefault(str(symbol), []).append(UUID(str(group_id)))
        return {symbol: tuple(ids) for symbol, ids in groups.items()}

    async def zone_execution_watermark(self, group_id: UUID) -> int | None:
        """Latest recorded execution millisecond for a group, if any."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA query_only=ON")
            await db.execute("BEGIN")
            cursor = await db.execute(
                "SELECT MAX(CAST(json_extract(e.payload_json,'$.executed_at_ms') "
                "AS INTEGER)) FROM zone_executions e "
                "JOIN zone_orders o USING(order_id) "
                "JOIN zone_allocations z USING(zone_id) WHERE z.group_id=?",
                (str(group_id),),
            )
            row = await cursor.fetchone()
        return None if row is None or row[0] is None else int(row[0])

    async def zone_group_snapshot(
        self, group_id: UUID, account: AccountStateSummary | None = None
    ) -> dict:
        """Quantity evidence only. No protection or mutation readiness is implied."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("PRAGMA query_only=ON")
            await db.execute("BEGIN")
            cursor = await db.execute(
                "SELECT symbol,side FROM zone_groups WHERE group_id=?", (str(group_id),)
            )
            group = await cursor.fetchone()
            if group is None:
                raise StoreError("Unknown zone group")
            symbol, side = group
            cursor = await db.execute(
                "SELECT zone_id,plan_json FROM zone_allocations WHERE group_id=? ORDER BY zone_id",
                (str(group_id),),
            )
            zones = [(row[0], row[1]) for row in await cursor.fetchall()]
            payloads = await _group_payloads(db, group_id, _GROUP_ORDERS, "o.rowid")
            orders = [ZoneOrder.model_validate_json(payload) for payload in payloads]
            payloads = await _group_payloads(db, group_id, _GROUP_EXECUTIONS, "e.rowid")
            executions = [
                ZoneExecution.model_validate_json(payload) for payload in payloads
            ]
        balances, issues = _zone_balances(zones, orders, executions)
        total_quantity = sum(
            (zone["remaining_quantity"] for zone in balances), Decimal("0")
        )
        if account is not None:
            positions = [
                position for position in account.positions if position.symbol == symbol
            ]
            if len(positions) > 1 or any(
                position.side.value != side for position in positions
            ):
                issues.append("POSITION_SIDE_OR_COUNT_MISMATCH")
            live_quantity = sum((position.size for position in positions), Decimal("0"))
            if live_quantity != total_quantity:
                issues.append("POSITION_QUANTITY_MISMATCH")
            known = {order.order_id: order for order in orders}
            for order in account.open_orders:
                if order.symbol != symbol:
                    continue
                binding = known.get(order.order_id)
                if binding is None:
                    issues.append("UNATTRIBUTED_OPEN_ORDER")
                elif not _order_matches_binding(order, binding, Side(side)):
                    issues.append("ORDER_BINDING_MISMATCH")
                elif order.executed_quantity != sum(
                    (
                        fill.quantity
                        for fill in executions
                        if fill.order_id == order.order_id
                    ),
                    Decimal("0"),
                ):
                    issues.append("ORDER_EXECUTION_MISMATCH")
        return {
            "group_id": str(group_id),
            "symbol": symbol,
            "side": side,
            "zones": balances,
            "total_risk_budget_usdt": sum(
                (zone["risk_budget_usdt"] for zone in balances), Decimal("0")
            ),
            "remaining_quantity": total_quantity,
            "issues": tuple(sorted(set(issues))),
            "quantity_reconciled": not issues if account is not None else None,
            **_native_stop_snapshot(
                zones, orders, executions, account, symbol, Side(side), issues
            ),
            "protection_verified": False,
            "trading_enabled": False,
        }
