"""Keep unrelated order history out of zone reads without reordering evidence."""

import asyncio
import sqlite3
from contextlib import closing
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from test_zone_ledger_integration import account, fill, zones

from cautious_crypto_bro.domain import Side
from cautious_crypto_bro.storage import LATEST_SCHEMA_SQL, IntentStore
from cautious_crypto_bro.zone_ledger import ZoneOrder

pytestmark = pytest.mark.integration


def test_interleaved_bindings_and_fills_keep_ledger_order(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "state.db"
        store, group, plans = await zones(path)
        orders = tuple(
            ZoneOrder(
                zone_id=plans[i % 2].intent_id,
                order_id=f"order-{i}",
                order_link_id=f"link-{i}",
                role="ENTRY",
                quantity=Decimal("100"),
            )
            for i in range(3)
        )
        for order in orders:
            await store.bind_zone_order(order)
        await store.record_zone_execution_batch(
            (
                fill(orders[2], "large", "100", Side.LONG),
                fill(orders[0], "small-1", "0.4", Side.LONG),
                fill(orders[0], "small-2", "0.4", Side.LONG),
            )
        )

        connect = sqlite3.connect
        with closing(connect(path)) as db:
            db.executescript("""
                WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<5000)
                INSERT INTO zone_groups SELECT i,'OTHER','LONG' FROM seq;
                INSERT INTO zone_allocations SELECT group_id,group_id,'{}','{}'
                    FROM zone_groups WHERE symbol='OTHER';
                INSERT INTO zone_orders SELECT zone_id,zone_id,zone_id,'{}'
                    FROM zone_allocations WHERE plan_json='{}';
                INSERT INTO zone_executions SELECT order_id,order_id,'{}'
                    FROM zone_orders WHERE payload_json='{}';
            """)

        def bounded(*args, **kwargs):
            db = connect(*args, **kwargs)
            # A scan of 5,000 unrelated orders exceeds this statement budget.
            db.set_progress_handler(lambda: 1, 10000)
            return db

        monkeypatch.setattr(sqlite3, "connect", bounded)
        for maintenance in (None, "ANALYZE", "VACUUM"):
            if maintenance:
                with closing(connect(path)) as db:
                    db.execute(maintenance)
                store = IntentStore(path)
                await store.initialize()
            assert await store.zone_bound_orders(group) == orders
            assert await store.zone_bound_orders(uuid4()) == ()
            # At precision 3, 100 + 0.4 + 0.4 gives 100, but grouping by
            # order would sum the two small fills first and give 101.
            with localcontext() as ctx:
                ctx.prec = 3
                result = await store.zone_group_snapshot(group, account("100"))
            assert result["quantity_reconciled"]
            assert result["remaining_quantity"] == Decimal("100")
            assert [r["entry_order_id"] for r in result["native_stop_coverage"]] == [
                o.order_id for o in orders
            ]

    asyncio.run(run())


@pytest.mark.parametrize("version", [16, 17])
def test_zone_index_installs_atomically_with_other_primary_indexes(tmp_path, version):
    async def run():
        path = tmp_path / "state.db"
        store = IntentStore(path)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(LATEST_SCHEMA_SQL)
            if version == 16:
                db.execute("DROP TABLE entry_reviews")
            db.execute(f"PRAGMA user_version={version}")
            db.execute("CREATE TABLE ix_executed_actions_status_created(id)")
            with pytest.raises(sqlite3.OperationalError, match="ix_executed_actions"):
                await store.initialize()
            assert (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='ix_zone_orders_zone'"
                ).fetchone()
                is None
            )
            assert db.execute("PRAGMA user_version").fetchone() == (version,)
            db.execute("DROP TABLE ix_executed_actions_status_created")
            await store.initialize()
            db.execute("DROP INDEX ix_zone_orders_zone")
            await store.initialize()
        with closing(sqlite3.connect(path)) as db:
            assert [
                r[2] for r in db.execute("PRAGMA index_info(ix_zone_orders_zone)")
            ] == ["zone_id"]
            db.execute("BEGIN IMMEDIATE")
            await store.initialize()

    asyncio.run(run())


def test_custom_order_and_execution_views_remain_usable(tmp_path):
    async def run():
        path = tmp_path / "state.db"
        store, group, plans = await zones(path)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                DROP INDEX ix_zone_orders_zone;
                ALTER TABLE zone_orders RENAME TO saved_orders;
                CREATE VIEW zone_orders AS SELECT * FROM saved_orders;
                CREATE TRIGGER bind INSTEAD OF INSERT ON zone_orders
                BEGIN
                    INSERT INTO saved_orders VALUES
                        (NEW.order_id,NEW.zone_id,NEW.order_link_id,NEW.payload_json);
                END;
                ALTER TABLE zone_executions RENAME TO saved_fills;
                CREATE VIEW zone_executions AS SELECT * FROM saved_fills;
            """)
            db.execute("BEGIN IMMEDIATE")
            await store.initialize()
        order = ZoneOrder(
            zone_id=plans[0].intent_id,
            order_id="a",
            order_link_id="link-a",
            role="ENTRY",
            quantity=Decimal("1"),
        )
        await store.bind_zone_order(order)
        assert await store.zone_bound_orders(group) == (order,)
        assert (await store.zone_group_snapshot(group))["remaining_quantity"] == 0

    asyncio.run(run())


def test_missing_zone_column_still_fails_on_read(tmp_path):
    async def run():
        path = tmp_path / "state.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(LATEST_SCHEMA_SQL)
            db.execute("ALTER TABLE zone_orders RENAME COLUMN zone_id TO old")
            db.execute("PRAGMA user_version=17")
        store = IntentStore(path)
        await store.initialize()
        with pytest.raises(sqlite3.OperationalError, match="zone_id"):
            await store.zone_bound_orders(uuid4())

    asyncio.run(run())
