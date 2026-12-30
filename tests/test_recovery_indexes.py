"""Recovery work should scale with outstanding items, even after an upgrade."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from cautious_crypto_bro.domain import EntryReview, SourceMessage
from cautious_crypto_bro.storage import LATEST_SCHEMA_SQL, IntentStore

pytestmark = pytest.mark.integration


def review(message_id):
    now = datetime.now(UTC)
    return EntryReview(
        source=SourceMessage(
            channel_id=1,
            channel_title="Synthetic",
            message_id=message_id,
            published_at=now,
            received_at=now,
            text="Synthetic",
        ),
        symbol="TESTUSDT",
        evidence_text="Synthetic",
        ownership_unknown=True,
    )


@pytest.mark.parametrize("version", [None, 16, 17])
def test_recovery_skips_completed_history_on_fresh_and_existing_stores(
    tmp_path, monkeypatch, version
):
    async def run():
        path = tmp_path / "state.db"
        store = IntentStore(path)
        if version is None:
            await store.initialize()
        with closing(sqlite3.connect(path)) as db, db:
            if version is not None:
                # Schema 16 rollback preserves the review table and its data.
                db.executescript(LATEST_SCHEMA_SQL)
                db.execute(f"PRAGMA user_version={version}")
            db.executemany(
                "INSERT INTO source_messages(channel_id,message_id,payload_json) "
                "VALUES (1,?,'{}')",
                ((i,) for i in range(10000)),
            )
            db.execute(
                "INSERT INTO entry_reviews(channel_id,message_id,symbol,payload_json,delivered_at) "
                "SELECT 1,message_id,'TESTUSDT','{}',CURRENT_TIMESTAMP FROM source_messages"
            )
            db.executemany(
                "UPDATE source_messages SET status=?,updated_at=datetime('now',?) "
                "WHERE channel_id=1 AND message_id=?",
                [
                    ("FAILED", "-2 days", 2),
                    ("UNAVAILABLE", "-1 day", 1),
                    ("PROCESSING", "-300 seconds", 4),
                    ("PROCESSING", "0 seconds", 5),
                    ("UNAVAILABLE", "0 seconds", 6),
                    ("FAILED", "-2 days", 3),
                ],
            )
            db.execute(
                "INSERT INTO source_messages(channel_id,message_id,payload_json,status) "
                "VALUES (2,7,'{}','FAILED')"
            )
            db.executemany(
                "UPDATE entry_reviews SET delivered_at=NULL, payload_json=?,"
                "retry_after=datetime('now',?),created_at='2025-01-01' "
                "WHERE channel_id=1 AND message_id=?",
                [
                    (
                        review(i).model_dump_json(),
                        "+1 hour" if i == 1 else "0 seconds",
                        i,
                    )
                    for i in range(102, 0, -1)
                ],
            )

        if version is not None:
            await store.initialize()
            await store.initialize()

        # Each operation gets a fresh connection. A scan of 10,000 terminal
        # records exceeds this VM budget, independent of host timing.
        connect = sqlite3.connect

        def bounded_connection(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_progress_handler(lambda: 1, 15000)
            return db

        monkeypatch.setattr(sqlite3, "connect", bounded_connection)
        assert await store.get_retryable_source_message_ids(
            1, lease_seconds=300, limit=3
        ) == (2, 3, 1)
        assert await store.reset_stale_processing_sources(300) == 1
        assert await store.source_failed(1, 4)
        assert await store.get_retryable_source_message_ids(1, lease_seconds=300) == (
            2,
            3,
            1,
            4,
        )
        pending = await store.pending_entry_reviews()
        assert [item.source.message_id for item in pending] == list(range(2, 102))

    asyncio.run(run())


def test_partial_recovery_index_setup_waits_for_a_writer_only_when_needed(
    tmp_path, monkeypatch
):
    async def run():
        path = tmp_path / "state.db"
        store = IntentStore(path)
        await store.initialize()
        connect = sqlite3.connect
        with closing(connect(path)) as writer:
            writer.execute("DROP INDEX ix_pending_entry_reviews")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO source_messages(channel_id,message_id,payload_json) "
                "VALUES (1,1,'{}')"
            )
            # Hold the writer across the start of setup. A read transaction
            # upgraded to a write can fail immediately despite busy_timeout.
            loop = asyncio.get_running_loop()

            def trace(statement):
                if statement.startswith("BEGIN"):
                    loop.call_soon_threadsafe(loop.call_later, 0.1, writer.commit)

            def traced_connect(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_trace_callback(trace)
                return db

            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", traced_connect)
                await store.initialize()

            assert await store.source_completed(1, 1)
            writer.execute("BEGIN IMMEDIATE")
            await store.initialize()

    asyncio.run(run())
