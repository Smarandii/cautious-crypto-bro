"""Retention headroom must coexist with stable durable pagination."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime

import pytest

from cautious_crypto_bro.execution_history import HISTORY_RETENTION_MS
from cautious_crypto_bro.storage import IntentStore

pytestmark = pytest.mark.integration
DAY_MS = 24 * 60 * 60 * 1000


@pytest.mark.parametrize(
    "unusable",
    [
        "{",
        "{}",
        '{"created_at":null}',
        '{"created_at":"2026-10-14T12:00:00"}',
        '{"created_at":"1970-01-01T00:00:00Z"}',
        '{"created_at":"2026-10-29T12:00:00.001Z"}',
    ],
)
def test_history_needs_a_usable_clock_for_every_allocation(tmp_path, unusable):
    async def run():
        database = tmp_path / "clocks.sqlite3"
        store = IntentStore(database)
        await store.initialize()
        now = int(datetime(2026, 10, 29, 12, tzinfo=UTC).timestamp() * 1000)
        with closing(sqlite3.connect(database)) as db:
            db.execute(
                "INSERT INTO zone_groups VALUES "
                "('a','BTCUSDT','LONG'),('b','BTCUSDT','SHORT'),('c','ETHUSDT','LONG')"
            )
            # The later local time is earlier in UTC. One bad clock affects only ETH.
            db.executemany(
                "INSERT INTO zone_allocations VALUES (?,?,?,'{}')",
                [
                    ("1", "a", '{"created_at":"2026-10-15T11:00:00Z"}'),
                    ("2", "b", '{"created_at":"2026-10-15T12:00:00.123456+02:00"}'),
                    ("3", "c", '{"created_at":"2026-10-29T12:00:00Z"}'),
                    ("4", "c", unusable),
                    ("5", "c", '{"created_at":"2026-10-29T11:00:00Z"}'),
                ],
            )
            db.commit()
        queries = await store.prepare_zone_history_queries(("BTCUSDT", "ETHUSDT"), now)
        archive = {q.symbol: q for q in queries if q.lane == "archive"}
        expected = int(datetime(2026, 10, 14, 10, tzinfo=UTC).timestamp() * 1000) + 123
        assert archive["BTCUSDT"].start_ms == expected
        assert archive["ETHUSDT"].start_ms == archive["ETHUSDT"].limited_before_ms
        assert archive["ETHUSDT"].allocation_since_ms is None

    asyncio.run(run())


def test_cancelled_history_scan_stops_reading_and_retries(tmp_path, monkeypatch):
    async def run():
        database = tmp_path / "cancel.sqlite3"
        store = IntentStore(database)
        await store.initialize()
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO zone_groups VALUES ('a','BTCUSDT','LONG')")
            db.executemany(
                "INSERT INTO zone_allocations VALUES (?,'a','{}','{}')",
                ((str(i),) for i in range(2000)),
            )
            db.commit()

        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        release = threading.Event()
        connect = sqlite3.connect
        scans = 0

        def progress():
            nonlocal scans
            scans += 1
            if scans == 1:
                loop.call_soon_threadsafe(paused.set)
                return int(not release.wait(5))
            return 0

        def pause_scan(*args, **kwargs):
            db = connect(*args, **kwargs)
            # Pause well into the scan, after connection and schema setup.
            db.set_progress_handler(progress, 5000)
            return db

        now = int(datetime(2026, 10, 29, 12, tzinfo=UTC).timestamp() * 1000)
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", pause_scan)
            task = asyncio.create_task(
                store.prepare_zone_history_queries(("BTCUSDT",), now)
            )
            try:
                await asyncio.wait_for(paused.wait(), 5)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert scans == 1, "The cancelled worker kept scanning the remaining plans"
        retried = await IntentStore(database).prepare_zone_history_queries(
            ("BTCUSDT",), now
        )
        assert {q.lane for q in retried} == {"recent", "archive"}

    asyncio.run(run())


def test_retention_floor_has_request_headroom_near_midnight(tmp_path):
    async def run():
        store = IntentStore(tmp_path / "retention.sqlite3")
        await store.initialize()
        prepared_at = int(datetime(2026, 10, 29, 23, 59, tzinfo=UTC).timestamp() * 1000)
        queries = await store.prepare_zone_history_queries(("BTCUSDT",), prepared_at)
        archive = next(q for q in queries if q.lane == "archive")
        server_now = prepared_at + 2 * 60 * 1000
        assert archive.start_ms > server_now - HISTORY_RETENTION_MS
        assert archive.limited_before_ms == archive.start_ms

    asyncio.run(run())


def test_utc_boundary_restarts_old_window_without_fabricated_completion(tmp_path):
    async def run():
        database = tmp_path / "midnight.sqlite3"
        store = IntentStore(database)
        await store.initialize()
        now = int(datetime(2026, 10, 29, 12, tzinfo=UTC).timestamp() * 1000)
        query = next(
            q
            for q in await store.prepare_zone_history_queries(("BTCUSDT",), now)
            if q.lane == "archive"
        )
        await store.finish_zone_history_query(query, "page-2", now)
        same_day = next(
            q
            for q in await IntentStore(database).prepare_zone_history_queries(
                ("BTCUSDT",), now + 60_000
            )
            if q.lane == "archive"
        )
        assert same_day.cursor == "page-2" and same_day.start_ms == query.start_ms
        tomorrow = next(
            q
            for q in await IntentStore(database).prepare_zone_history_queries(
                ("BTCUSDT",), now + DAY_MS
            )
            if q.lane == "archive"
        )
        assert tomorrow.cursor == "" and tomorrow.start_ms == query.start_ms + DAY_MS
        assert tomorrow.limited_before_ms == tomorrow.start_ms
        with closing(sqlite3.connect(database)) as db:
            error, completed = db.execute(
                "SELECT last_error,completed_end_ms FROM zone_history_queries WHERE lane='archive'"
            ).fetchone()
            assert error and completed is None

    asyncio.run(run())
