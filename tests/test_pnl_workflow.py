"""Accounting stays independent of trading; only external transports are fake."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from test_remaining_concerns import executor_for, source
from test_workflow_integration import ExchangeTransport, ModelTransport, workflow

from cautious_crypto_bro.domain import (
    AutoApprovalMode,
    ImageAttachment,
    IncomingPost,
    TradeExecutionError,
)
from cautious_crypto_bro.llm_provider import LLMResponse
from cautious_crypto_bro.storage import IntentStore

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "bad_pnl", ["missing", None, "", " ", "invalid-private-value", "NaN", "Infinity"]
)
def test_incomplete_history_preserves_ledger_and_sync_watermark(tmp_path, bad_pnl):
    class HistoryExchange(ExchangeTransport):
        rows = []

        def handle(self, request):
            if request.url.path == "/v5/position/closed-pnl":
                return httpx.Response(
                    200,
                    json={
                        "retCode": 0,
                        "result": {"list": self.rows, "nextPageCursor": ""},
                    },
                )
            return super().handle(request)

    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        exchange = HistoryExchange()
        row = {
            "symbol": "BTCUSDT",
            "orderId": "close-one",
            "side": "Sell",
            "closedPnl": "12.5",
            "closedSize": "1",
            "updatedTime": str(int(datetime.now(UTC).timestamp() * 1000)),
        }
        exchange.rows = [row]
        with executor_for(exchange) as executor:
            service, bot, _ = workflow(store, executor, model())
            try:
                original = await service._sync_account_pnl()
                watermark = await store.get_account_pnl_sync_state()
                # A valid new row must not leak into storage before a bad row fails.
                broken = dict(row)
                if bad_pnl == "missing":
                    del broken["closedPnl"]
                else:
                    broken["closedPnl"] = bad_pnl
                exchange.rows = [dict(row, orderId="close-two"), broken]
                with pytest.raises(TradeExecutionError) as error:
                    await service._sync_account_pnl()
                assert "invalid-private-value" not in str(error.value)
                restarted = IntentStore(database)
                assert await restarted.get_account_pnl_summary() == original
                assert await restarted.get_account_pnl_sync_state() == watermark
                exchange.rows = [dict(row, closedPnl="0")]
                recovered = await service._sync_account_pnl()
                assert recovered.realized_pnl == 0
                assert recovered.record_count == 1
            finally:
                await bot.close()

    asyncio.run(run())


class AccountingExchange(ExchangeTransport):
    def __init__(self):
        super().__init__()
        self.history_calls = 0
        self.history_started = Event()
        self.history_release = Event()
        self.history_release.set()

    def handle(self, request):
        if request.url.path == "/v5/position/closed-pnl":
            self.history_calls += 1
            self.history_started.set()
            assert self.history_release.wait(20), "Test history gate was never released"
        return super().handle(request)


def signal(kind):
    if kind == "close":
        return IncomingPost(source=source("Close BTCUSDT now"))
    return IncomingPost(
        source=source("Enter BTCUSDT LONG at market, stop 90"),
        images=(ImageAttachment("image/png", b"synthetic chart"),),
    )


def model():
    provider = ModelTransport()
    provider.fail_image_once = False
    return provider


@pytest.mark.parametrize("kind", ["open", "close", "manual", "skipped", "retry"])
def test_signal_and_result_preview_do_not_fetch_accounting_history(tmp_path, kind):
    async def run():
        exchange = AccountingExchange()
        orders_present_at_read = []

        class ObservedStore(IntentStore):
            async def get_account_pnl_summary(self):
                orders_present_at_read.append(bool(exchange.orders))
                return await super().get_account_pnl_summary()

        store = ObservedStore(tmp_path / "state.db")
        await store.initialize()
        if kind == "close":
            exchange.size, exchange.stop = Decimal("1"), Decimal("90")
        with executor_for(exchange) as executor:
            mode = (
                AutoApprovalMode.DISABLED if kind == "manual" else AutoApprovalMode.ALL
            )
            service, bot, _ = workflow(store, executor, model(), mode=mode)
            sender = AsyncMock()
            try:
                with patch.object(bot._bot, "send_message", new=sender):
                    if kind == "retry":
                        with patch.object(
                            executor, "market_context", side_effect=ConnectionError
                        ):
                            await service.on_message(signal("open"))
                        assert not orders_present_at_read and not exchange.orders
                        await service.queued_opens.recover()
                    else:
                        await service.on_message(
                            signal("close" if kind == "skipped" else kind)
                        )
                assert exchange.history_calls == 0, (
                    f"{kind} performed {exchange.history_calls} history requests on the signal path"
                )
                if kind == "skipped":
                    assert not orders_present_at_read and not exchange.orders
                    sender.assert_not_awaited()
                    return
                assert orders_present_at_read == [kind != "manual"]
                assert sender.await_count >= 2
                if kind == "manual":
                    assert exchange.size == 0 and not exchange.orders
                    assert await store.pending_manual_deliveries() == ()
                else:
                    assert any(
                        "AUTO-EXECUTED" in c.kwargs["text"]
                        for c in sender.call_args_list
                    )
                    assert exchange.size == 0 if kind == "close" else exchange.size > 0
            finally:
                await bot.close()

    asyncio.run(run())


def test_mixed_batch_keeps_manual_snapshot_from_before_auto_execution(tmp_path):
    class MixedModel(ModelTransport):
        async def complete(self, request):
            response = await super().complete(request)
            payload = json.loads(response.content)
            payload["position_actions"] = [
                {
                    "symbol": "ETHUSDT",
                    "action": "CANCEL_ENTRIES",
                    "summary": "Cancel ETHUSDT limit entries",
                    "confidence": 1,
                }
            ]
            return LLMResponse(json.dumps(payload))

    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        now = datetime.now(UTC)
        await store.mark_account_pnl_synced(history_start_at=now, last_synced_at=now)
        # A ledger correction arrives between dispatch and the AUTO outcome.
        with closing(sqlite3.connect(database)) as db:
            db.execute("""
                CREATE TRIGGER correction AFTER UPDATE OF status ON intents
                WHEN NEW.status = 'EXECUTED' BEGIN
                    INSERT INTO account_closed_pnl(
                        record_id,order_id,symbol,position_side,closed_pnl,closed_size,closed_at
                    ) VALUES('1','1','BTCUSDT','LONG','22','1',CURRENT_TIMESTAMP);
                END
            """)
        provider = MixedModel()
        provider.fail_image_once = False
        post = IncomingPost(
            source=source(
                "Enter BTCUSDT LONG at market. Cancel ETHUSDT limit entries."
            ),
            images=signal("open").images,
        )
        with executor_for(AccountingExchange()) as executor:
            service, bot, _ = workflow(
                store, executor, provider, mode=AutoApprovalMode.OPEN_ONLY
            )
            try:
                with patch.object(bot._bot, "send_message", new=AsyncMock()) as send:
                    await service.on_message(post)
                after, outcome, before, card = [
                    c.kwargs["text"] for c in send.call_args_list
                ]
                assert "1 realized record(s)" in after and "AUTO-EXECUTED" in outcome
                assert "0 realized record(s)" in before and "ETHUSDT" in card
            finally:
                await bot.close()

    asyncio.run(run())


@pytest.mark.parametrize("recovery", [False, True])
def test_cancellation_after_persistence_precedes_auto_execution(tmp_path, recovery):
    async def run():
        store = IntentStore(tmp_path / "state.db")
        await store.initialize()
        exchange = AccountingExchange()
        with executor_for(exchange) as executor:
            service, bot, _ = workflow(store, executor, model())
            try:
                if recovery:
                    with patch.object(
                        executor, "market_context", side_effect=ConnectionError
                    ):
                        await service.on_message(signal("open"))
                    operation = service.queued_opens.recover()
                    method = "transfer_planning_candidate"
                else:
                    operation = service.on_message(signal("open"))
                    method = "create_signal_batch_and_complete_source"
                persist = getattr(store, method)

                async def persist_then_cancel(*args, **kwargs):
                    result = await persist(*args, **kwargs)
                    asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                    return result

                with (
                    patch.object(store, method, persist_then_cancel),
                    patch.object(bot._bot, "send_message", new=AsyncMock()),
                    pytest.raises(asyncio.CancelledError),
                ):
                    await asyncio.create_task(operation)
                assert not exchange.orders
                assert len(await store.get_pending_auto_intent_ids()) == 1
            finally:
                await bot.close()

    asyncio.run(run())


def test_blocked_background_history_does_not_block_auto_close(tmp_path):
    async def run():
        store = IntentStore(tmp_path / "state.db")
        await store.initialize()
        exchange = AccountingExchange()
        exchange.size, exchange.stop = Decimal("1"), Decimal("90")
        exchange.history_release.clear()
        with executor_for(exchange) as executor:
            service, bot, _ = workflow(
                store, executor, model(), mode=AutoApprovalMode.ALL
            )
            with patch.object(bot._bot, "send_message", new=AsyncMock()):
                background = asyncio.create_task(
                    service.run_periodic_account_pnl_sync()
                )
                message = None
                try:
                    assert await asyncio.to_thread(exchange.history_started.wait, 5)
                    message = asyncio.create_task(service.on_message(signal("close")))
                    done, _ = await asyncio.wait({message}, timeout=5)
                    assert message in done, "AUTO close waited for accounting history"
                    await message
                    assert exchange.size == 0
                    assert not background.done()
                    assert exchange.history_calls == 1
                    exchange.history_release.set()
                    async with asyncio.timeout(5):
                        while await store.get_account_pnl_sync_state() is None:
                            await asyncio.sleep(0.01)
                    assert await store.get_account_pnl_summary() is not None
                    assert exchange.history_calls >= 1
                finally:
                    exchange.history_release.set()
                    if message is not None:
                        await asyncio.gather(message, return_exceptions=True)
                    background.cancel()
                    await asyncio.gather(background, return_exceptions=True)
                    await bot.close()

    asyncio.run(run())


def test_historical_reconciliation_backfills_older_rows_and_updates_preview(tmp_path):
    class RetainedHistoryExchange(ExchangeTransport):
        def handle(self, request):
            if request.url.path != "/v5/position/closed-pnl":
                return super().handle(request)
            start = int(request.url.params["startTime"])
            end = int(request.url.params["endTime"])
            rows = [row for row in self.rows if start <= int(row["updatedTime"]) <= end]
            return httpx.Response(
                200, json={"retCode": 0, "result": {"list": rows, "nextPageCursor": ""}}
            )

    async def run():
        store = IntentStore(tmp_path / "state.db")
        await store.initialize()
        exchange = RetainedHistoryExchange()
        now = datetime.now(UTC)
        exchange.rows = [
            {
                "symbol": "BTCUSDT",
                "orderId": str(age),
                "side": "Sell",
                "closedPnl": pnl,
                "closedSize": "1",
                "updatedTime": str(int((now - timedelta(days=age)).timestamp() * 1000)),
            }
            for age, pnl in ((2, "12"), (60, "-25"))
        ]
        with executor_for(exchange) as executor:
            service, bot, _ = workflow(
                store, executor, model(), mode=AutoApprovalMode.DISABLED
            )
            try:
                recent = await service._sync_account_pnl()
                assert (recent.record_count, recent.realized_pnl) == (1, Decimal("12"))
                for _ in range(2):
                    reconciled = await service._sync_account_pnl(reconcile_history=True)
                    assert (reconciled.record_count, reconciled.realized_pnl) == (
                        2,
                        Decimal("-13"),
                    )
                with patch.object(bot._bot, "send_message", new=AsyncMock()) as send:
                    await service.on_message(signal("manual"))
                assert any(
                    "Stored Closed P&amp;L since" in call.kwargs["text"]
                    and "-13.00 USDT" in call.kwargs["text"]
                    for call in send.call_args_list
                )
            finally:
                await bot.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", [AutoApprovalMode.DISABLED, AutoApprovalMode.ALL])
def test_previews_show_stored_sync_time_and_survive_accounting_storage_failure(
    tmp_path, mode
):
    async def run():
        database = tmp_path / "state.db"
        store = IntentStore(database)
        await store.initialize()
        synced = datetime.now(UTC) - timedelta(days=2)
        await store.mark_account_pnl_synced(
            history_start_at=synced - timedelta(days=7), last_synced_at=synced
        )
        exchange = AccountingExchange()
        with executor_for(exchange) as executor:
            service, bot, _ = workflow(store, executor, model(), mode=mode)
            sender = AsyncMock()
            try:
                with patch.object(bot._bot, "send_message", new=sender):
                    await service.on_message(signal("manual"))
                    assert (
                        synced.strftime("%Y-%m-%d %H:%M:%S UTC")
                        in sender.call_args_list[0].kwargs["text"]
                    )
                    with sqlite3.connect(database) as db:
                        db.execute("DROP TABLE account_closed_pnl")
                    sender.reset_mock()
                    second = IncomingPost(
                        source=source("Close BTCUSDT now", message_id=2)
                    )
                    exchange.size, exchange.stop = Decimal("1"), Decimal("90")
                    await service.on_message(second)
                assert sender.await_count >= 2
                assert "unavailable" in sender.call_args_list[0].kwargs["text"]
                assert exchange.history_calls == 0
                if mode is AutoApprovalMode.ALL:
                    assert exchange.size == 0
            finally:
                await bot.close()

    asyncio.run(run())
