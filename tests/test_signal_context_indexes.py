"""Bound the work of loading recent history without changing the model's inputs."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from cautious_crypto_bro.domain import (
    Entry,
    EntryType,
    PositionActionIntent,
    PositionActionType,
    Side,
    SourceMessage,
    TradingIntent,
)
from cautious_crypto_bro.storage import LATEST_SCHEMA_SQL, IntentStore

pytestmark = pytest.mark.integration


def seed_history(db, executed_pct):
    # Older rows and newer, ineligible rows must both be skipped before LIMIT.
    db.executescript("""
        WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<20000)
        INSERT INTO intents(intent_id,channel_id,message_id,payload_json,status,created_at,updated_at)
        SELECT i,1,i,'{}',CASE WHEN i<=10000 THEN 'EXECUTED' ELSE 'FAILED' END,
            CASE WHEN i<=10000 THEN '2020' ELSE '2030' END,'2020' FROM seq;
    """)
    db.execute(
        """
        INSERT INTO position_actions(action_id,channel_id,message_id,payload_json,status,
                                     approval_mode,created_at,updated_at)
        SELECT intent_id,channel_id,message_id,payload_json,
            CASE WHEN message_id%100 < ? THEN 'EXECUTED' ELSE
                CASE message_id%5 WHEN 0 THEN 'FAILED' WHEN 1 THEN 'SKIPPED'
                    WHEN 2 THEN 'UNCERTAIN' WHEN 3 THEN 'PENDING' ELSE 'EXECUTING' END
            END,
            CASE message_id%2 WHEN 0 THEN 'MANUAL' ELSE 'AUTO' END,
            CASE WHEN message_id%100 < ? THEN '2020' ELSE '2030' END, updated_at
        FROM intents
        """,
        (executed_pct, executed_pct),
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for i, status in enumerate(
        ["EXECUTED", "PENDING", "EXECUTING", "EXECUTED", "EXECUTED"], 1
    ):
        created = now - timedelta(seconds=1) if i == 1 else now
        source = SourceMessage(
            channel_id=2 if i == 4 else 1,
            channel_title="Synthetic",
            message_id=20000 + i,
            published_at=created,
            received_at=created,
            text="Test",
        )
        intent = TradingIntent(
            intent_id=UUID(int=100 - i),
            source=source,
            symbol="TESTUSDT",
            created_at=created,
            summary="Test",
            confidence=1,
            side=Side.LONG,
            entry=Entry(type=EntryType.MARKET),
            stop_loss=90,
        )
        action = PositionActionIntent(
            action_id=UUID(int=200 - i),
            source=source,
            symbol="TESTUSDT",
            created_at=created,
            summary="Test",
            confidence=1,
            action=PositionActionType.REDUCE if i == 3 else PositionActionType.CLOSE,
            close_pct=50 if i == 3 else None,
        )
        db.execute(
            "INSERT INTO intents(intent_id,channel_id,message_id,payload_json,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                str(intent.intent_id),
                source.channel_id,
                source.message_id,
                intent.model_dump_json(),
                status,
                created.isoformat(),
                created.isoformat(),
            ),
        )
        db.execute(
            "INSERT INTO position_actions(action_id,channel_id,message_id,payload_json,status,"
            "approval_mode,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                str(action.action_id),
                source.channel_id,
                source.message_id,
                action.model_dump_json(),
                "EXECUTED",
                "MANUAL" if i % 2 == 0 else "AUTO",
                created.isoformat(),
                created.isoformat(),
            ),
        )


@pytest.mark.parametrize("version, executed_pct", [(None, 90), (16, 2), (17, 90)])
def test_recent_context_skips_history_and_preserves_tied_limit(
    tmp_path, monkeypatch, version, executed_pct
):
    async def run():
        path = tmp_path / "state.db"
        store = IntentStore(path)
        if version is None:
            await store.initialize()
        with closing(sqlite3.connect(path)) as db, db:
            if version is not None:
                db.executescript(LATEST_SCHEMA_SQL)
                if version == 16:
                    db.execute("DROP TABLE entry_reviews")
                db.execute(f"PRAGMA user_version={version}")
            seed_history(db, executed_pct)
        if version is not None:
            await store.initialize()

        # A scan of 10,000 rows exceeds this per-statement VM budget on
        # any host. Exercise the real bindings, including an empty channel.
        connect = sqlite3.connect

        def bounded(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_progress_handler(lambda: 1, 10000)
            return db

        monkeypatch.setattr(sqlite3, "connect", bounded)
        recent = await store.get_recent_source_intents(1, limit=4)
        assert [(i.intent_id.int, i.status.value) for i in recent] == [
            (98, "PENDING"),
            (97, "EXECUTING"),
            (95, "EXECUTED"),
            (99, "EXECUTED"),
        ]
        assert await store.get_recent_source_intents(1, limit=2) == recent[:2]
        assert await store.get_recent_source_intents(3) == ()
        # All channels count. A reduction consumes the second slot before
        # filtering, and the fourth tied action must stay outside the limit.
        closes = await store.get_recent_executed_closes(limit=3)
        assert [(a.action_id.int, a.status.value) for a in closes] == [
            (198, "EXECUTED"),
            (196, "EXECUTED"),
        ]
        # With statistics, SQLite may favor the approval/status index. Ties
        # must still follow rowid across AUTO and MANUAL, within the budget.
        with closing(connect(path)) as db, db:
            db.execute("ANALYZE")
        assert await store.get_recent_source_intents(1, limit=4) == recent
        assert await store.get_recent_executed_closes(limit=3) == closes

    asyncio.run(run())


@pytest.mark.parametrize("version", [16, 17])
def test_recovery_and_context_indexes_install_atomically(tmp_path, version):
    expected = {
        "ix_undelivered_notices",
        "ix_source_recovery",
        "ix_pending_entry_reviews",
        "ix_recent_source_intents",
        "ix_executed_actions_status_created",
    }

    def installed(db):
        rows = db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        return expected.intersection(name for (name,) in rows)

    async def run():
        path = tmp_path / "state.db"
        store = IntentStore(path)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(LATEST_SCHEMA_SQL)
            if version == 16:
                db.execute("DROP TABLE entry_reviews")
            db.execute(f"PRAGMA user_version={version}")
            # Fail the last CREATE after the recovery indexes have been built.
            db.execute("CREATE TABLE ix_executed_actions_status_created(id)")
            with pytest.raises(
                sqlite3.OperationalError, match="ix_executed_actions_status_created"
            ):
                await store.initialize()
            assert not installed(db)
            assert db.execute("PRAGMA user_version").fetchone() == (version,)
            db.execute("DROP TABLE ix_executed_actions_status_created")
            await store.initialize()
            assert installed(db) == expected
            db.execute("DROP INDEX ix_pending_entry_reviews")
            db.execute("DROP INDEX ix_executed_actions_status_created")
            await store.initialize()
            assert installed(db) == expected
            # A fully installed store must reopen while another writer is active.
            db.execute("BEGIN IMMEDIATE")
            await store.initialize()

    asyncio.run(run())
