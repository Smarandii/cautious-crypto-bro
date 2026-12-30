import asyncio
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, tzinfo
from decimal import Decimal, localcontext

import aiosqlite
import pytest

from cautious_crypto_bro.domain import ClosedPnlRecord, Side
from cautious_crypto_bro.storage import IntentStore

pytestmark = pytest.mark.integration

ORIGINAL = ClosedPnlRecord(
    record_id="one",
    order_id="first",
    symbol="BTCUSDT",
    position_side=Side.LONG,
    closed_pnl=Decimal("3"),
    closed_size=Decimal("1"),
    avg_entry_price=Decimal("42"),
    avg_exit_price=Decimal("45"),
    updated_at=datetime.fromisoformat("2026-02-01T10:00:00+00:00"),
)


@pytest.mark.parametrize("cancel_after", [None, 1, 4_097])
def test_import_uses_one_snapshot_and_transaction(tmp_path, monkeypatch, cancel_after):
    database = tmp_path / "ledger.db"
    store = IntentStore(database)
    correction = replace(
        ORIGINAL,
        order_id="last",
        symbol="ETHUSDT",
        position_side=Side.SHORT,
        closed_pnl=Decimal("-1.20e-18"),
        closed_size=Decimal("0.400"),
        avg_entry_price=None,
        avg_exit_price=Decimal("1.234567890123456789"),
        updated_at=datetime.fromisoformat("2026-02-01T17:10:01.123456+05:30"),
    )
    records = [ORIGINAL] * 4_096 + [correction]
    count = len(records)

    async def run():
        await store.initialize()
        loop = asyncio.get_running_loop()
        inserted = asyncio.Event()
        resume = threading.Event()
        execute = aiosqlite.Connection.executemany
        delivered = 0

        async def pause_after_write(connection, sql, parameters):
            def rows():
                nonlocal delivered
                for row in parameters:
                    delivered += 1
                    yield row
                    if delivered == (cancel_after or 1):
                        loop.call_soon_threadsafe(inserted.set)
                        if not resume.wait(5):
                            raise TimeoutError("SQLite worker was not released")

            cursor = await execute(connection, sql, rows())
            # The worker must not need the caller loop to supply another batch.
            if cancel_after is None:
                assert delivered == count
            return cursor

        monkeypatch.setattr(aiosqlite.Connection, "executemany", pause_after_write)
        with localcontext() as context:
            context.capitals = 0
            task = asyncio.create_task(store.upsert_closed_pnl(records))
            try:
                await asyncio.wait_for(inserted.wait(), timeout=5)
                records.clear()
                context.capitals = 1
                if cancel_after is not None:
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
            finally:
                resume.set()
            if cancel_after is not None:
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert delivered == cancel_after
            else:
                await task

    asyncio.run(run())
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("""
            SELECT record_id, order_id, symbol, position_side, closed_pnl, closed_size,
                   avg_entry_price, avg_exit_price, closed_at
            FROM account_closed_pnl
            """).fetchall()
    if cancel_after is not None:
        assert rows == []
    else:
        (row,) = rows
        assert row == (
            "one",
            "last",
            "ETHUSDT",
            "SHORT",
            "-1.20e-18",
            "0.400",
            None,
            "1.234567890123456789",
            "2026-02-01T17:10:01.123456+05:30",
        )


@pytest.mark.parametrize("conversion_error", [True, False])
def test_late_import_failure_rolls_back_inserts_and_updates(tmp_path, conversion_error):
    class BrokenOffset(tzinfo):
        def utcoffset(self, dt):
            raise ValueError("invalid offset")

    database = tmp_path / "ledger.db"
    store = IntentStore(database)
    update = replace(ORIGINAL, closed_pnl=Decimal("-5"))
    new = replace(ORIGINAL, record_id="two")
    last = replace(ORIGINAL, record_id="last")
    if conversion_error:
        last = replace(last, updated_at=last.updated_at.replace(tzinfo=BrokenOffset()))

    async def run():
        await store.initialize()
        await store.upsert_closed_pnl((ORIGINAL,))
        with closing(sqlite3.connect(database)) as db:
            db.execute("""
                CREATE TRIGGER reject_last BEFORE INSERT ON account_closed_pnl
                WHEN NEW.record_id = 'last'
                BEGIN SELECT RAISE(FAIL, 'rejected row'); END
                """)
        error = ValueError if conversion_error else sqlite3.IntegrityError
        with pytest.raises(error, match="invalid offset|rejected row"):
            await store.upsert_closed_pnl((update, new) * 2_048 + (last,))

    asyncio.run(run())
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("SELECT record_id, closed_pnl FROM account_closed_pnl")
        assert rows.fetchall() == [("one", "3")]
