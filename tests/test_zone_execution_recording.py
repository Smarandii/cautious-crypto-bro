"""Zone-execution recording from observed fills (#123's ledger substrate)."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import aiosqlite
import pytest
from fakes import FakeAccountGateway
from test_zone_ledger_integration import zones

from cautious_crypto_bro.domain import Side
from cautious_crypto_bro.position_supervisor import PositionSupervisor
from cautious_crypto_bro.storage import IntentStore
from cautious_crypto_bro.zone_ledger import ZoneExecution, ZoneOrder

pytestmark = pytest.mark.integration


class RecordingGateway(FakeAccountGateway):
    def __init__(self, rows):
        super().__init__()
        self.execution_rows["BTCUSDT"] = rows


def _row(
    exec_id,
    order_id,
    side,
    qty,
    closed,
    price,
    exec_time,
    exec_type="Trade",
):
    return {
        "execId": exec_id,
        "execType": exec_type,
        "orderId": order_id,
        "orderLinkId": f"link-{order_id}",
        "symbol": "BTCUSDT",
        "side": side,
        "execQty": str(qty),
        "closedSize": str(closed),
        "execPrice": str(price),
        "execFee": "0.01",
        "execTime": str(exec_time),
    }


def _supervisor(store, gateway):
    return PositionSupervisor(
        store=store,
        executor=gateway,
        mutation_lock=asyncio.Lock(),
    )


async def _bind_entries(store, group_id, plans):
    for plan in plans:
        for order in plan.orders:
            await store.bind_zone_order(
                ZoneOrder(
                    zone_id=plan.intent_id,
                    order_id=f"id-{plan.intent_id.hex[:6]}-{order.name.lower()}",
                    order_link_id=f"ccb-v2-{plan.intent_id.hex[:20]}-{order.name.lower()}",
                    role="ENTRY",
                    quantity=order.quantity,
                )
            )


async def _recorded_rows(store, group_id):
    with closing(sqlite3.connect(store._database_path)) as db:
        rows = db.execute(
            "SELECT e.payload_json FROM zone_executions e "
            "JOIN zone_orders o USING(order_id) "
            "JOIN zone_allocations z USING(zone_id) WHERE z.group_id=?",
            (str(group_id),),
        ).fetchall()
    return [ZoneExecution.model_validate_json(row[0]) for row in rows]


def _make_replay_due(store):
    # Advance only the disposable fixture's durable scheduling metadata.
    # Restart itself must not bypass the new rate limit.
    with closing(sqlite3.connect(store._database_path)) as db:
        db.execute("UPDATE zone_history_queries SET last_attempt_ms=0")
        db.commit()


@pytest.mark.parametrize("new_binding", [False, True])
def test_late_and_equal_time_fills_survive_restart(tmp_path, new_binding):
    async def run():
        database = tmp_path / "late-executions.sqlite3"
        store, group_id, plans = await zones(database)
        first = plans[0].orders[0]
        await store.bind_zone_order(
            ZoneOrder(
                zone_id=plans[0].intent_id,
                order_id="owned-first",
                order_link_id="ccb-owned-first",
                role="ENTRY",
                quantity=first.quantity,
            )
        )
        timestamp = int(datetime.now(UTC).timestamp() * 1000) - 1000
        initial = _row("initial", "owned-first", "Buy", "0.1", "0", "100", timestamp)
        gateway = RecordingGateway([initial])
        await _supervisor(store, gateway).reconcile_once()
        late_order = "owned-first"
        if new_binding:
            late_order = "owned-later-binding"
            await store.bind_zone_order(
                ZoneOrder(
                    zone_id=plans[1].intent_id,
                    order_id=late_order,
                    order_link_id="ccb-owned-later",
                    role="ENTRY",
                    quantity=plans[1].orders[0].quantity,
                )
            )
        gateway.execution_rows["BTCUSDT"] = [
            initial,
            _row("late-equal", late_order, "Buy", "0.1", "0", "100", timestamp),
            _row("late-older", late_order, "Buy", "0.1", "0", "100", timestamp - 500),
            _row("newer", "owned-first", "Buy", "0.1", "0", "100", timestamp + 500),
        ]
        restarted = IntentStore(database)
        await restarted.initialize()
        _make_replay_due(restarted)
        await _supervisor(restarted, gateway).reconcile_once()
        rows = await _recorded_rows(restarted, group_id)
        assert {row.execution_id for row in rows} == {
            "initial",
            "late-equal",
            "late-older",
            "newer",
        }
        assert sum(row.quantity for row in rows) == D("0.4")
        assert sum(row.fee for row in rows) == D("0.04")
        _make_replay_due(restarted)
        await _supervisor(IntentStore(database), gateway).reconcile_once()
        assert len(await _recorded_rows(restarted, group_id)) == 4

    asyncio.run(run())


def test_archival_replay_keeps_terminal_strategies_eligible(tmp_path):
    async def run():
        database = tmp_path / "terminal-archive.sqlite3"
        store, group, plans = await zones(
            database, created_at=datetime.now(UTC) - timedelta(days=4)
        )
        await _bind_entries(store, group, plans)
        old_time = int(datetime.now(UTC).timestamp() * 1000) - 3 * 24 * 60 * 60 * 1000
        order_id = f"id-{plans[0].intent_id.hex[:6]}-e1"
        gateway = RecordingGateway([])
        with closing(sqlite3.connect(database)) as db:
            db.execute(
                "INSERT INTO position_strategies(strategy_id,symbol,side,status,created_at,updated_at) VALUES (?,'BTCUSDT','LONG','CLOSED',?,?)",
                (
                    str(plans[0].intent_id),
                    datetime.now(UTC).isoformat(),
                    datetime.now(UTC).isoformat(),
                ),
            )
            db.commit()
        await _supervisor(store, gateway).reconcile_once()
        assert await _recorded_rows(store, group) == []
        gateway.execution_rows["BTCUSDT"] = [
            _row("late-terminal", order_id, "Buy", "0.1", "0", "100", old_time)
        ]
        _make_replay_due(store)
        await _supervisor(IntentStore(database), gateway).reconcile_once()
        rows = await _recorded_rows(store, group)
        assert [r.execution_id for r in rows] == ["late-terminal"]
        assert rows[0].quantity == D("0.1") and rows[0].fee == D("0.01")

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("side", "Unknown"),
        ("execQty", "bad"),
        ("execFee", None),
        ("execId", ""),
        ("execType", None),
    ],
)
def test_malformed_owned_history_stays_incomplete_and_retryable(tmp_path, field, value):
    async def run():
        database = tmp_path / "malformed.sqlite3"
        store, group, plans = await zones(database)
        await _bind_entries(store, group, plans)
        order_id = f"id-{plans[0].intent_id.hex[:6]}-e1"
        row = _row(
            "owned-fill",
            order_id,
            "Buy",
            "0.1",
            "0",
            "100",
            int(datetime.now(UTC).timestamp() * 1000) - 1000,
        )
        gateway = RecordingGateway([{**row, field: value}])
        await _supervisor(store, gateway).reconcile_once()
        assert await _recorded_rows(store, group) == []
        with closing(sqlite3.connect(database)) as db:
            error, completed = db.execute(
                "SELECT last_error,completed_end_ms FROM zone_history_queries WHERE lane='recent'"
            ).fetchone()
            assert error and completed is None
        gateway.execution_rows["BTCUSDT"] = [row]
        _make_replay_due(store)
        await _supervisor(IntentStore(database), gateway).reconcile_once()
        assert [r.execution_id for r in await _recorded_rows(store, group)] == [
            "owned-fill"
        ]

    asyncio.run(run())


def test_observed_fills_bind_to_enrolled_zones_idempotently(tmp_path) -> None:
    async def run():
        database = tmp_path / "zones.sqlite3"
        store, group_id, plans = await zones(database)
        await _bind_entries(store, group_id, plans)
        first_order_id = f"id-{plans[0].intent_id.hex[:6]}-e1"
        second_order_id = f"id-{plans[1].intent_id.hex[:6]}-e1"
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        gateway = RecordingGateway(
            [
                _row("exec-1", first_order_id, "Buy", "1", "0", "100", now_ms - 1000),
                # A funding settlement is not an order execution.
                _row(
                    "exec-f",
                    first_order_id,
                    "Buy",
                    "0",
                    "0",
                    "100",
                    now_ms - 900,
                    exec_type="Funding",
                ),
                # An unknown order identity is never adopted.
                _row("exec-x", "foreign-order", "Buy", "5", "0", "100", now_ms - 800),
                _row("exec-2", second_order_id, "Buy", "2", "0", "100", now_ms - 500),
            ]
        )
        supervisor = _supervisor(store, gateway)

        await supervisor.reconcile_once()
        recorded = await _recorded_rows(store, group_id)
        assert sorted(row.execution_id for row in recorded) == [
            "exec-1",
            "exec-2",
        ]
        entry_row = next(r for r in recorded if r.execution_id == "exec-1")
        assert entry_row.side is Side.LONG
        assert entry_row.closed_quantity == D("0")
        assert entry_row.quantity == D("1")
        assert entry_row.executed_at_ms == now_ms - 1000

        # A second pass inside the same window is throttled away: no new
        # exchange read, no duplicate evidence.
        calls_after_first = len(gateway.execution_history_calls)
        await supervisor.reconcile_once()
        assert len(gateway.execution_history_calls) == calls_after_first
        assert sorted(
            r.execution_id for r in await _recorded_rows(store, group_id)
        ) == [
            "exec-1",
            "exec-2",
        ]

        # A due restarted process replays the recent window; observed maxima
        # never exclude equal-time or older late-visible executions.
        gateway.execution_rows["BTCUSDT"].append(
            _row("exec-3", second_order_id, "Buy", "2", "0", "100", now_ms - 100)
        )
        restarted = _supervisor(store, gateway)
        _make_replay_due(store)
        await restarted.reconcile_once()
        assert any(
            since <= now_ms - 1000
            for _, since in gateway.execution_history_calls[calls_after_first:]
        )
        final = await _recorded_rows(store, group_id)
        assert sorted(r.execution_id for r in final) == [
            "exec-1",
            "exec-2",
            "exec-3",
        ]

    asyncio.run(run())


def test_direction_conflict_halts_the_group_without_losing_evidence(tmp_path) -> None:
    async def run():
        database = tmp_path / "conflict.sqlite3"
        store, group_id, plans = await zones(database)
        await _bind_entries(store, group_id, plans)
        first_order_id = f"id-{plans[0].intent_id.hex[:6]}-e1"
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        gateway = RecordingGateway(
            [
                # Wrong direction for an ENTRY binding of a LONG group: the
                # durable conflict must halt the group's evidence ordering.
                _row("exec-bad", first_order_id, "Sell", "1", "1", "100", now_ms - 700),
                _row(
                    "exec-ok",
                    f"id-{plans[1].intent_id.hex[:6]}-e1",
                    "Buy",
                    "2",
                    "0",
                    "100",
                    now_ms - 600,
                ),
            ]
        )
        supervisor = _supervisor(store, gateway)

        await supervisor.reconcile_once()

        # The later good row stays unrecorded: the watermark cannot jump past
        # the conflicting evidence, so no evidence is silently dropped.
        recorded = await _recorded_rows(store, group_id)
        assert [row.execution_id for row in recorded] == []

        # A restarted process retries the same window and halts again:
        # the failure stays visible instead of disappearing.
        restarted = _supervisor(store, gateway)
        _make_replay_due(store)
        await restarted.reconcile_once()
        assert [row.execution_id for row in await _recorded_rows(store, group_id)] == []

        # Once the conflicting source row no longer appears in history, the
        # same catch-up records the good evidence without a gap.
        gateway.execution_rows["BTCUSDT"] = [
            row
            for row in gateway.execution_rows["BTCUSDT"]
            if row["execId"] != "exec-bad"
        ]
        third = _supervisor(store, gateway)
        _make_replay_due(store)
        await third.reconcile_once()
        final = await _recorded_rows(store, group_id)
        assert [row.execution_id for row in final] == ["exec-ok"]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["wrong-side", "conflicting-id", "retained-id"])
@pytest.mark.parametrize("full_retry", [False, True])
def test_execution_conflict_preserves_only_the_valid_prefix(
    tmp_path, failure, full_retry
):
    async def run():
        database = tmp_path / "conflict.sqlite3"
        store, group, plans = await zones(database)
        await _bind_entries(store, group, plans)
        order = f"id-{plans[0].intent_id.hex[:6]}-e1"
        timestamp = int(datetime.now(UTC).timestamp() * 1000) - 1000
        first = _row("a", order, "Buy", "0.1", "0", "100", timestamp)
        second = _row("b", order, "Buy", "0.2", "0", "100", timestamp)
        gateway = RecordingGateway([second])
        if failure == "retained-id":
            await _supervisor(store, gateway).reconcile_once()
            _make_replay_due(store)

        expected = [("a", D("0.1"))]
        if failure == "wrong-side":
            page = [first, {**second, "side": "Sell"}]
            reason = "direction"
        else:
            page = [first, second] if failure == "conflicting-id" else [first]
            page.append({**second, "execQty": "0.4"})
            reason = "identity conflicts"
            expected.append(("b", D("0.2")))

        gateway.execution_rows["BTCUSDT"] = page
        with closing(sqlite3.connect(database)) as db:
            progress = "SELECT completed_end_ms FROM zone_history_queries"
            previous = db.execute(progress).fetchone()
            await _supervisor(store, gateway).reconcile_once()
            assert db.execute(progress).fetchone() == (previous or (None,))
            cursor, error = db.execute(
                "SELECT cursor,last_error FROM zone_history_queries"
            ).fetchone()
            assert cursor == "" and reason in error

        restarted = IntentStore(database)
        rows = await _recorded_rows(restarted, group)
        assert sorted((r.execution_id, r.quantity) for r in rows) == expected

        # A later read may no longer include the first fill.
        gateway.execution_rows["BTCUSDT"] = [first, second] if full_retry else [second]
        _make_replay_due(restarted)
        await _supervisor(restarted, gateway).reconcile_once()
        rows = await _recorded_rows(restarted, group)
        assert sorted((r.execution_id, r.quantity) for r in rows) == [
            ("a", D("0.1")),
            ("b", D("0.2")),
        ]
        with closing(sqlite3.connect(database)) as db:
            completed, error = db.execute(
                "SELECT completed_end_ms,last_error FROM zone_history_queries"
            ).fetchone()
            assert completed is not None and error is None

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["storage", "cancel"])
@pytest.mark.parametrize("full_retry", [False, True])
def test_group_replay_keeps_committed_fills_on_interruption(
    tmp_path, monkeypatch, failure, full_retry
):
    async def run():
        database = tmp_path / "partial.sqlite3"
        store, group, plans = await zones(database)
        await _bind_entries(store, group, plans)
        order = f"id-{plans[0].intent_id.hex[:6]}-e1"
        timestamp = int(datetime.now(UTC).timestamp() * 1000) - 1000
        first = _row("a", order, "Buy", "0.1", "0", "100", timestamp)
        second = _row("b", order, "Buy", "0.2", "0", "100", timestamp)
        gateway = RecordingGateway([first, second])
        supervisor = _supervisor(store, gateway)

        execute = aiosqlite.Connection.execute

        async def interrupt_second_insert(db, sql, *args):
            result = await execute(db, sql, *args)
            if "INSERT INTO zone_executions" in sql and args[0][0] == "b":
                if failure == "cancel":
                    raise asyncio.CancelledError
                raise sqlite3.OperationalError("synthetic write failure")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(aiosqlite.Connection, "execute", interrupt_second_insert)
            if failure == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await supervisor.reconcile_once()
            else:
                await supervisor.reconcile_once()

        restarted = IntentStore(database)
        rows = await _recorded_rows(restarted, group)
        assert [(r.execution_id, r.quantity) for r in rows] == [("a", D("0.1"))]
        with closing(sqlite3.connect(database)) as db:
            cursor, error, completed = db.execute(
                "SELECT cursor,last_error,completed_end_ms FROM zone_history_queries WHERE lane='recent'"
            ).fetchone()
            assert cursor == "" and completed is None
            if failure == "storage":
                assert "synthetic write failure" in error
            else:
                assert error is None

        gateway.execution_rows["BTCUSDT"] = [first, second] if full_retry else [second]
        _make_replay_due(restarted)
        await _supervisor(restarted, gateway).reconcile_once()
        rows = await _recorded_rows(restarted, group)
        assert sorted((r.execution_id, r.quantity) for r in rows) == [
            ("a", D("0.1")),
            ("b", D("0.2")),
        ]
        with closing(sqlite3.connect(database)) as db:
            completed, error = db.execute(
                "SELECT completed_end_ms,last_error FROM zone_history_queries"
            ).fetchone()
            assert completed is not None and error is None

    asyncio.run(run())


def test_empty_ledger_makes_no_exchange_reads(tmp_path) -> None:
    async def run():
        database = tmp_path / "empty.sqlite3"
        store = IntentStore(database)
        await store.initialize()
        gateway = FakeAccountGateway()
        supervisor = _supervisor(store, gateway)

        await supervisor.reconcile_once()

        assert gateway.execution_history_calls == []

    asyncio.run(run())


def test_exit_binding_records_opposite_side_with_closed_quantity(tmp_path) -> None:
    async def run():
        database = tmp_path / "exit.sqlite3"
        store, group_id, plans = await zones(database)
        await _bind_entries(store, group_id, plans)
        entry_order_id = f"id-{plans[0].intent_id.hex[:6]}-e1"
        await store.bind_zone_order(
            ZoneOrder(
                zone_id=plans[0].intent_id,
                order_id="exit-order-1",
                order_link_id=f"ccb-v2-{plans[0].intent_id.hex[:20]}-t1r1",
                role="EXIT",
                quantity=plans[0].orders[0].quantity,
            )
        )
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        gateway = RecordingGateway(
            [
                _row(
                    "exec-e1",
                    entry_order_id,
                    "Buy",
                    "1",
                    "0",
                    "100",
                    now_ms - 2000,
                ),
                _row(
                    "exec-x1",
                    "exit-order-1",
                    "Sell",
                    "1",
                    "1",
                    "120",
                    now_ms - 1000,
                ),
            ]
        )
        supervisor = _supervisor(store, gateway)

        await supervisor.reconcile_once()

        recorded = {
            row.execution_id: row for row in await _recorded_rows(store, group_id)
        }
        assert recorded["exec-e1"].side is Side.LONG
        exit_row = recorded["exec-x1"]
        assert exit_row.side is Side.SHORT
        assert exit_row.closed_quantity == D("1")
        assert exit_row.quantity == D("1")

    asyncio.run(run())
