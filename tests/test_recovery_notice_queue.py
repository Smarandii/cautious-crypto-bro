"""Recovery warning reservations must survive restarts and commit atomically."""

import asyncio
import sqlite3
from contextlib import closing
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_remaining_concerns import (
    Exchange,
    executor_for,
    make_intent,
    prepare,
    source,
    state_for,
)
from test_workflow_integration import ModelTransport, workflow

from cautious_crypto_bro.domain import (
    ApprovalMode,
    IntentStatus,
    PositionActionIntent,
    PositionActionType,
    Side,
    StrategyStatus,
)
from cautious_crypto_bro.storage import IntentStore

app = import_module("cautious_crypto_bro.main")
pytestmark = pytest.mark.integration


async def executing_records(database, exchange, executor):
    store, intent, plan, _, _ = await prepare(database, exchange, executor)
    await store.claim_for_execution(
        intent.intent_id, 1, expected_approval_mode=ApprovalMode.MANUAL
    )
    await store.ensure_position_strategy(plan)
    action = await executing_action(store, 2)
    return store, intent, action


def make_action(message_id):
    return PositionActionIntent(
        source=source(message_id=message_id),
        symbol="BTCUSDT",
        action=PositionActionType.CLOSE,
        expected_side=Side.LONG,
        summary="Lifecycle action",
        confidence=1,
    )


async def executing_action(store, message_id):
    action = make_action(message_id)
    claim = await store.claim_source(action.source, lease_seconds=300)
    await store.create_signal_batch_and_complete_source((), (action,), claim)
    await store.claim_position_action_for_execution(
        action.action_id, 1, expected_approval_mode=ApprovalMode.MANUAL
    )
    return action


def test_trigger_records_interruption_once_and_clean_restart_writes_nothing(tmp_path):
    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        action = await executing_action(store, 2)
        with closing(sqlite3.connect(database)) as db:
            db.executescript(
                """
                CREATE TABLE audit(status TEXT);
                CREATE TRIGGER record_change AFTER UPDATE ON position_actions
                BEGIN INSERT INTO audit VALUES (NEW.status); END;
                """
            )
            assert await store.quarantine_interrupted_executions() == (
                (),
                (action.action_id,),
            )
            assert db.execute("SELECT status FROM audit").fetchall() == [("UNCERTAIN",)]
            version = db.execute("PRAGMA data_version").fetchone()
            assert await store.quarantine_interrupted_executions() == ((), ())
            assert db.execute("PRAGMA data_version").fetchone() == version

    asyncio.run(run())


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE manual_deliveries",
        "DROP TABLE interrupted_execution_notices",
        "ALTER TABLE intents RENAME COLUMN intent_id TO missing_id",
        "ALTER TABLE position_actions RENAME COLUMN payload_json TO missing_payload",
        "ALTER TABLE manual_deliveries RENAME TO saved; "
        "CREATE VIEW manual_deliveries AS SELECT * FROM saved",
        "ALTER TABLE interrupted_execution_notices RENAME TO saved; "
        "CREATE VIEW interrupted_execution_notices AS SELECT * FROM saved",
        "ALTER TABLE intents RENAME COLUMN error TO old_error; "
        "ALTER TABLE intents ADD COLUMN error TEXT GENERATED ALWAYS AS (old_error)",
        "ALTER TABLE position_actions RENAME COLUMN error TO old_error; "
        "ALTER TABLE position_actions ADD COLUMN error TEXT GENERATED ALWAYS AS (old_error)",
    ],
)
def test_empty_quarantine_rejects_broken_recovery_schema(tmp_path, damage):
    database = tmp_path / "state.db"
    store = IntentStore(database)
    asyncio.run(store.initialize())
    with closing(sqlite3.connect(database)) as db:
        db.executescript(damage)
    with pytest.raises(
        sqlite3.OperationalError, match="no such|cannot modify|generated"
    ):
        asyncio.run(store.quarantine_interrupted_executions())


@pytest.mark.parametrize(
    "event",
    [
        "INSERT ON manual_deliveries",
        "INSERT ON interrupted_execution_notices",
        "UPDATE ON intents",
        "UPDATE ON position_actions",
    ],
)
def test_empty_quarantine_surfaces_stale_recovery_trigger(tmp_path, event):
    database = tmp_path / "state.db"
    store = IntentStore(database)
    asyncio.run(store.initialize())
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            f"CREATE TRIGGER broken AFTER {event} "
            "BEGIN INSERT INTO missing_audit_table VALUES (1); END"
        )
    with pytest.raises(sqlite3.OperationalError, match="missing_audit_table"):
        asyncio.run(store.quarantine_interrupted_executions())


@pytest.mark.parametrize("kind", ["OPEN", "ACTION"])
@pytest.mark.parametrize("mode", [*ApprovalMode, "LEGACY"])
def test_quarantine_sees_execution_committed_while_waiting_for_writer(
    tmp_path, monkeypatch, kind, mode
):
    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        if kind == "OPEN":
            record = make_intent()
            table, column, key = "intents", "intent_id", record.intent_id
            expected = ((key,), ())
        else:
            record = make_action(2)
            table, column, key = "position_actions", "action_id", record.action_id
            expected = ((), (key,))

        connect = sqlite3.connect
        loop = asyncio.get_running_loop()
        acquiring = asyncio.Event()

        def trace(sql):
            if sql.startswith("BEGIN"):
                loop.call_soon_threadsafe(acquiring.set)

        def monitored_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(trace)
            return db

        with closing(connect(database)) as writer:
            writer.execute(
                f"INSERT INTO {table} ({column}, channel_id, message_id, payload_json, "
                "status, approval_mode, created_at, updated_at) VALUES "
                "(?, 1, 2, ?, 'EXECUTING', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                (str(key), record.model_dump_json(), mode),
            )
            monkeypatch.setattr(sqlite3, "connect", monitored_connect)
            task = asyncio.create_task(store.quarantine_interrupted_executions())
            try:
                await asyncio.wait_for(acquiring.wait(), timeout=3)
            finally:
                writer.commit()
            assert await task == expected
            assert await store.pending_recovery_notices() == expected
            assert writer.execute(f"SELECT status FROM {table}").fetchall() == [
                ("UNCERTAIN",)
            ]
            assert writer.execute("SELECT kind FROM manual_deliveries").fetchall() == (
                [(kind,)] if mode == "AUTO" else []
            )

    asyncio.run(run())


def test_malformed_executing_action_cannot_be_treated_as_clean_restart(tmp_path):
    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        await executing_action(store, 2)
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE position_actions SET payload_json='{'")
            db.commit()
            with pytest.raises(ValidationError):
                await store.quarantine_interrupted_executions()
            assert db.execute("SELECT status FROM position_actions").fetchone() == (
                "EXECUTING",
            )
            assert await store.pending_recovery_notices() == ((), ())

    asyncio.run(run())


def test_failed_warning_survives_restart_and_success_is_acknowledged(
    tmp_path, monkeypatch
):
    async def run():
        database = tmp_path / "state.db"
        exchange = Exchange()
        with executor_for(exchange) as executor:
            store, intent, action = await executing_records(
                database, exchange, executor
            )
            ids = ((intent.intent_id,), (action.action_id,))
            assert await store.quarantine_interrupted_executions() == ids
            _, bot, _ = workflow(store, executor, ModelTransport())
            attempted = asyncio.Event()
            notices = []

            async def failed_send(*args, **kwargs):
                attempted.set()
                raise OSError("Synthetic Telegram outage")

            monkeypatch.setattr(bot._bot, "send_message", failed_send)
            task = asyncio.create_task(
                app._deliver_recovery_warning(
                    SimpleNamespace(store=store, bot=bot),
                    retry_seconds=3600,
                )
            )
            try:
                await asyncio.wait_for(attempted.wait(), 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            reopened = IntentStore(database)
            assert await reopened.quarantine_interrupted_executions() == ((), ())
            assert await reopened.pending_recovery_notices() == ids

            async def sent(*args, **kwargs):
                notices.append(kwargs["text"])

            monkeypatch.setattr(bot._bot, "send_message", sent)
            try:
                await app._deliver_recovery_warning(
                    SimpleNamespace(store=reopened, bot=bot)
                )
                assert len(notices) == 1
                assert "OPEN intents: <b>1</b>" in notices[0]
                assert "Position actions: <b>1</b>" in notices[0]
                assert await IntentStore(database).pending_recovery_notices() == (
                    (),
                    (),
                )
                await app._deliver_recovery_warning(
                    SimpleNamespace(store=IntentStore(database), bot=bot)
                )
                assert len(notices) == 1
                assert (
                    await reopened.get_intent(intent.intent_id)
                ).status is IntentStatus.UNCERTAIN
                assert (await state_for(reopened)).status is StrategyStatus.UNCERTAIN
            finally:
                await bot.close()

    asyncio.run(run())


def test_notice_reservation_failure_rolls_back_quarantine(tmp_path):
    async def run():
        database = tmp_path / "state.db"
        exchange = Exchange()
        with executor_for(exchange) as executor:
            store, intent, action = await executing_records(
                database, exchange, executor
            )
            with sqlite3.connect(database) as db:
                db.execute(
                    "CREATE TRIGGER reject_notice BEFORE INSERT ON interrupted_execution_notices "
                    "BEGIN SELECT RAISE(ABORT, 'synthetic notice write failure'); END"
                )
            with pytest.raises(sqlite3.IntegrityError, match="synthetic notice"):
                await store.quarantine_interrupted_executions()
            reopened = IntentStore(database)
            assert (
                await reopened.get_intent(intent.intent_id)
            ).status is IntentStatus.EXECUTING
            assert (
                await reopened.get_position_action(action.action_id)
            ).status is IntentStatus.EXECUTING
            assert (await state_for(reopened)).status is StrategyStatus.ENTERING
            assert await reopened.pending_recovery_notices() == ((), ())

    asyncio.run(run())


def test_failed_acknowledgement_retains_the_entire_batch(tmp_path, monkeypatch):
    async def run():
        database = tmp_path / "state.db"
        exchange = Exchange()
        with executor_for(exchange) as executor:
            store, intent, action = await executing_records(
                database, exchange, executor
            )
            ids = ((intent.intent_id,), (action.action_id,))
            await store.quarantine_interrupted_executions()
            with sqlite3.connect(database) as db:
                db.execute(
                    "CREATE TRIGGER reject_ack BEFORE DELETE ON interrupted_execution_notices "
                    "WHEN OLD.kind='ACTION' BEGIN "
                    "SELECT RAISE(ABORT, 'synthetic acknowledgement failure'); END"
                )
            with pytest.raises(
                sqlite3.IntegrityError, match="synthetic acknowledgement"
            ):
                await store.acknowledge_recovery_notices(*ids)
            assert await IntentStore(database).pending_recovery_notices() == ids
            _, bot, _ = workflow(store, executor, ModelTransport())
            notices = []

            async def sent(*args, **kwargs):
                notices.append(kwargs["text"])
                if len(notices) == 2:
                    with sqlite3.connect(database) as db:
                        db.execute("DROP TRIGGER reject_ack")

            monkeypatch.setattr(bot._bot, "send_message", sent)
            try:
                async with asyncio.timeout(3):
                    await app._deliver_recovery_warning(
                        SimpleNamespace(store=store, bot=bot), retry_seconds=0.01
                    )
                assert (
                    len(notices) == 2
                )  # At least once after an acknowledgement failure.
                assert await store.pending_recovery_notices() == ((), ())
            finally:
                await bot.close()

    asyncio.run(run())


def test_acknowledgement_does_not_remove_a_later_reservation(tmp_path):
    async def run():
        database = tmp_path / "state.db"
        exchange = Exchange()
        with executor_for(exchange) as executor:
            store, intent, action = await executing_records(
                database, exchange, executor
            )
            captured = await store.quarantine_interrupted_executions()
            later = await executing_action(store, 3)
            assert await store.quarantine_interrupted_executions() == (
                (),
                (later.action_id,),
            )
            await store.acknowledge_recovery_notices(*captured)
            assert await IntentStore(database).pending_recovery_notices() == (
                (),
                (later.action_id,),
            )
            await store.acknowledge_recovery_notices((uuid4(),), (uuid4(),))
            assert await store.pending_recovery_notices() == ((), (later.action_id,))

    asyncio.run(run())
