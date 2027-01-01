"""Forensic export coverage includes unfilled randomized assignments."""

import json
import sqlite3
import sys
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from cautious_crypto_bro.bybit.client import DEMO_BASE_URL, BybitClient
from cautious_crypto_bro.domain import TradeExecutionError
from cautious_crypto_bro.forensic_pnl import reconcile

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import export_forensic_replay as exporter  # noqa: E402
from export_forensic_replay import (  # noqa: E402
    MARKET_CANDLE_LOOKBACK_MS,
    _historical_rows,
    _market_candle_coverage,
)


def test_child_index_keeps_only_positions_for_known_entry_links():
    plans = [
        SimpleNamespace(evidence={"entry_orders": [{"order_link_id": link}]})
        for link in ("first", "second")
    ]
    history = [
        {"parentOrderLinkId": link}
        for link in ("foreign", "second", "first", "foreign", "second")
    ]

    assert exporter._child_positions(history, plans) == {"first": [2], "second": [1, 4]}


def test_mirror_refresh_is_not_a_second_source_comparison():
    original = json.dumps(
        {"mirror_source_side": "LONG", "standard_comparison_plan": {}}
    )
    with closing(sqlite3.connect(":memory:")) as database:
        database.row_factory = sqlite3.Row
        rows = list(
            database.execute(
                "SELECT 'parent' AS intent_id, ? AS payload_json, '{}' AS intent_payload_json, "
                "'2026-11-17T00:00:00+00:00' AS created_at, 'FAILED' AS status "
                "UNION ALL SELECT 'replacement', ?, '{\"mirror_refresh_parent_id\":\"parent\"}', "
                "'2026-11-17T00:00:00+00:00', 'EXECUTED'",
                (original, original),
            )
        )
    [comparison] = exporter._mirror_comparisons(
        rows, {"parent": original, "replacement": original}
    )
    assert comparison["intent_id"] == "parent"


def test_market_candle_coverage_includes_skip_only_symbols_and_signal_history() -> None:
    signal_time = datetime(2026, 10, 9, 12, tzinfo=UTC)
    signal_ms = int(signal_time.timestamp() * 1000)

    symbols, start_ms = _market_candle_coverage(
        {"BTCUSDT"},
        [signal_ms + 5 * 60_000],
        [
            {
                "symbol": "skipusdt",
                "created_at": signal_time.isoformat(),
                "arm": "skip",
            }
        ],
    )

    assert symbols == ["BTCUSDT", "SKIPUSDT"]
    assert start_ms == signal_ms - MARKET_CANDLE_LOOKBACK_MS


@pytest.mark.parametrize("cursors", [("a", "a"), ("a", "b", "a"), ("a", "")])
def test_history_export_rejects_pagination_cycles(cursors) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v5/market/time":
            return httpx.Response(200, json={"retCode": 0, "time": 1000})
        assert request.url.path == "/v5/position/closed-pnl"
        requests.append(request)
        index = len(requests) - 1
        assert request.url.params.get("cursor") == (
            cursors[index - 1] if index else None
        )
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {
                    "list": [{"orderId": f"close-{index}", "closedPnl": "17"}],
                    "nextPageCursor": cursors[index],
                },
            },
        )

    client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
    client._http_client.close()
    client._http_client = httpx.Client(
        base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
    )
    try:
        if cursors[-1]:
            with pytest.raises(TradeExecutionError, match="page cursor repeated"):
                _historical_rows(
                    client, "/v5/position/closed-pnl", {}, 0, 1000, limit=100
                )
        else:
            rows = _historical_rows(
                client, "/v5/position/closed-pnl", {}, 0, 1000, limit=100
            )
            assert [row["orderId"] for row in rows] == ["close-0", "close-1"]
    finally:
        client.close()
    assert len(requests) == len(cursors)


@pytest.mark.parametrize(
    "page",
    [{}, {"list": {}}, {"list": ["invalid-row"]}, {"list": [], "nextPageCursor": 0}],
)
def test_history_export_rejects_malformed_pages(page) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v5/market/time":
            return httpx.Response(200, json={"retCode": 0, "time": 1000})
        return httpx.Response(200, json={"retCode": 0, "result": page})

    client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
    client._http_client.close()
    client._http_client = httpx.Client(
        base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
    )
    try:
        with pytest.raises(TradeExecutionError, match="invalid page"):
            _historical_rows(client, "/v5/position/closed-pnl", {}, 0, 1000, limit=100)
    finally:
        client.close()


def test_transaction_history_keeps_rows_before_empty_null_terminal_page():
    requests = []

    def respond(request):
        if request.url.path == "/v5/market/time":
            return httpx.Response(200, json={"retCode": 0, "time": 1000})
        requests.append(request)
        assert len(requests) <= 2
        assert request.url.path == "/v5/account/transaction-log"
        assert request.url.params.get("cursor") == (
            None if len(requests) == 1 else "next"
        )
        page = (
            {
                "list": [{"id": "settlement-1", "type": "SETTLEMENT"}],
                "nextPageCursor": "next",
            }
            if len(requests) == 1
            else {"list": [], "nextPageCursor": None}
        )
        return httpx.Response(200, json={"retCode": 0, "result": page})

    client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
    client._http_client.close()
    client._http_client = httpx.Client(
        base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
    )
    try:
        rows = _historical_rows(
            client,
            "/v5/account/transaction-log",
            {"accountType": "UNIFIED"},
            0,
            1000,
            limit=50,
        )
        assert rows == [{"id": "settlement-1", "type": "SETTLEMENT"}]
        assert len(requests) == 2
    finally:
        client.close()


@pytest.mark.parametrize(
    "path,page,cursor",
    [
        ("/v5/account/transaction-log", [{"id": "unconfirmed-continuation"}], None),
        ("/v5/account/transaction-log", [], 0),
        ("/v5/account/transaction-log", [], False),
        ("/v5/account/transaction-log", [], []),
        ("/v5/account/transaction-log", [], {}),
        ("/v5/order/realtime", [], None),
        ("/v5/position/list", [], None),
        ("/v5/execution/list", [], None),
    ],
)
def test_terminal_transaction_compatibility_does_not_accept_malformed_pages(
    path, page, cursor
):
    def respond(request):
        if request.url.path == "/v5/market/time":
            return httpx.Response(200, json={"retCode": 0, "time": 1000})
        return httpx.Response(
            200, json={"retCode": 0, "result": {"list": page, "nextPageCursor": cursor}}
        )

    client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
    client._http_client.close()
    client._http_client = httpx.Client(
        base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
    )
    try:
        with pytest.raises(TradeExecutionError, match="invalid page cursor"):
            _historical_rows(client, path, {}, 0, 1000, limit=50)
    finally:
        client.close()


@pytest.fixture
def export_database(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    now = datetime.now(UTC)
    with closing(sqlite3.connect(database_path)) as database, database:
        database.executescript(
            """
            CREATE TABLE execution_plans (
                intent_id TEXT, payload_json TEXT, bybit_order_ids_json TEXT,
                created_at TEXT
            );
            CREATE TABLE intents (
                intent_id TEXT, status TEXT, approval_mode TEXT, payload_json TEXT
            );
            CREATE TABLE position_actions (
                payload_json TEXT, status TEXT, bybit_order_id TEXT, created_at TEXT
            );
            """
        )
        database.execute(
            "INSERT INTO execution_plans VALUES (?,?,?,?)",
            (
                "intent-1",
                json.dumps(
                    {
                        "strategy_version": 2,
                        "symbol": "BTCUSDT",
                        "side": "LONG",
                        "stop_loss": "90",
                    }
                ),
                '["entry-1"]',
                now.isoformat(),
            ),
        )
        database.execute(
            "INSERT INTO intents VALUES (?,?,?,?)",
            ("intent-1", "EXECUTED", "AUTO", "{}"),
        )
    return database_path, int(now.timestamp() * 1000)


@pytest.mark.parametrize("owned", [True, False])
def test_export_probe_ids_respect_strategy_and_action_prefixes(
    tmp_path, monkeypatch, export_database, owned
):
    database_path, timestamp = export_database
    if owned:
        with closing(sqlite3.connect(database_path)) as db, db:
            db.execute(
                "CREATE TABLE position_strategies(strategy_id TEXT, status TEXT)"
            )
            db.execute(
                "INSERT INTO position_strategies VALUES (?, 'CLOSED')",
                ("abcdef01-2345-6789-abcd-ef0123456789",),
            )
            db.execute(
                "INSERT INTO position_actions(payload_json) VALUES (?)",
                (json.dumps({"action_id": "ba987654-3210-fedc-ba98-76543210fedc"}),),
            )

    strategy = "ccb-v2-abcdef0123456789abcd-"
    action = "ccb-action-ba9876543210fedcba987654"
    links = [
        ("zone", "ccb-zone-test"),
        ("strategy", strategy + "t1r2"),
        ("strategy-only", strategy),
        ("separator", strategy[:-1] + "_e1"),
        ("foreign-strategy", strategy[:-2] + "0-e1"),
        ("short", "ccb-v2-a"),
        ("case", strategy.replace("abc", "ABC")),
        ("unrelated", "CCB-v2-untracked"),
        ("action", action),
        ("suffix", action + "extra"),
        ("truncated", action[:-1]),
        ("foreign-action", action[:-1] + "0"),
        ("recovery", "ccb-recover-test"),
        ("zone", "ccb-zone-test"),
    ]
    executions = [
        {"orderId": "entry-1", "execType": "Trade", "execTime": str(timestamp)},
        *[{"orderId": key, "orderLinkId": link} for key, link in links],
    ]
    exchange = SimpleNamespace(
        sync_clock=lambda: None,
        close=lambda: None,
        paginate_private_list=lambda path, _: (
            executions if path == "/v5/execution/list" else []
        ),
    )
    monkeypatch.setattr(exporter, "BybitClient", lambda **kwargs: exchange)
    bundle = tmp_path / "links.zip"
    exporter.export_bundle(
        bundle,
        skip_market_candles=True,
        access=exporter.ForensicAccess(database_path, "dummy", "dummy"),
    )
    with zipfile.ZipFile(bundle) as archive:
        result = json.loads(archive.read("forensic/analysis/probe_order_ids.jsonl"))
    expected = [
        "case",
        "foreign-action",
        "foreign-strategy",
        "recovery",
        "separator",
        "short",
        "truncated",
        "zone",
    ]
    if not owned:
        expected.extend(["action", "strategy", "strategy-only", "suffix"])
    assert result == {"probe_order_ids": sorted(expected)}


@pytest.mark.parametrize("skip_candles", [False, True])
@pytest.mark.parametrize("explicit_access", [False, True])
def test_export_bundle_uses_supported_private_page_sizes(
    tmp_path, monkeypatch, skip_candles, explicit_access, export_database
) -> None:
    database_path, timestamp = export_database
    pages = {
        "/v5/execution/list": (
            100,
            [
                {
                    "execType": "Trade",
                    "orderId": "entry-1",
                    "execTime": str(timestamp),
                    "execQty": "2",
                    "execPrice": "100",
                    "closedSize": "0",
                }
            ],
        ),
        "/v5/account/transaction-log": (
            50,
            [
                {
                    "type": "SETTLEMENT",
                    "symbol": "BTCUSDT",
                    "transactionTime": str(timestamp),
                    "funding": "-1",
                }
            ],
        ),
        "/v5/position/closed-pnl": (
            100,
            [
                {
                    "symbol": "BTCUSDT",
                    "side": "Sell",
                    "updatedTime": str(timestamp),
                    "closedSize": "2",
                    "closedPnl": "17",
                }
            ],
        ),
        "/v5/order/history": (50, []),
        "/v5/order/realtime": (50, []),
        "/v5/position/list": (200, []),
    }
    seen = set()

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v5/market/time":
            return httpx.Response(200, json={"retCode": 0, "time": timestamp})
        if path == "/v5/market/kline":
            assert not skip_candles
            return httpx.Response(200, json={"retCode": 0, "result": {"list": []}})
        maximum, rows = pages[path]
        if int(request.url.params["limit"]) > maximum:
            return httpx.Response(
                200, json={"retCode": 10001, "retMsg": "limit exceeds endpoint maximum"}
            )
        seen.add(path)
        return httpx.Response(
            200, json={"retCode": 0, "result": {"list": rows, "nextPageCursor": ""}}
        )

    client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
    client._http_client.close()
    client._http_client = httpx.Client(
        base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(exporter, "BybitClient", lambda **kwargs: client)
    monkeypatch.setattr(
        exporter,
        "get_settings",
        lambda: SimpleNamespace(
            database_path=database_path,
            bybit_api_key="synthetic-key",
            bybit_api_secret="synthetic-secret",
        ),
    )
    bundle = tmp_path / "export.zip"
    try:
        access = (
            exporter.ForensicAccess(database_path, "synthetic-key", "synthetic-secret")
            if explicit_access
            else None
        )
        if explicit_access:

            def no_app_settings():
                pytest.fail("Publisher export loaded full application credentials")

            monkeypatch.setattr(exporter, "get_settings", no_app_settings)
        metadata = exporter.export_bundle(
            bundle, skip_market_candles=skip_candles, access=access
        )
    finally:
        client.close()
    assert seen == set(pages)
    assert metadata["filled_v2_cases"] == 1
    assert metadata["market_candles_included"] is not skip_candles
    positions = reconcile(bundle)
    assert len(positions) == 1 and not positions[0]["complete"]
    assert positions[0]["entry_identity_complete"] is False
    assert positions[0]["net_pnl"] == 17
    assert positions[0]["funding"] == -1
    if explicit_access and skip_candles:
        import publish_trade_feed as publisher

        with closing(sqlite3.connect(database_path)) as database:
            with database:
                database.executescript(
                    "CREATE TABLE execution_policy(id INTEGER, risk_per_trade_pct REAL);"
                    "INSERT INTO execution_policy VALUES(1,3);"
                )
        before = database_path.read_bytes()
        secrets = tmp_path / "publisher-secrets"
        secrets.mkdir()
        for name in ("bybit_api_key", "bybit_api_secret"):
            (secrets / name).write_text("PRIVATE_CREDENTIAL_CANARY", encoding="utf-8")
        client = BybitClient(DEMO_BASE_URL, "synthetic-key", "synthetic-secret")
        client._http_client.close()
        client._http_client = httpx.Client(
            base_url=DEMO_BASE_URL, transport=httpx.MockTransport(respond)
        )
        config = publisher.PublisherSettings(
            _env_file=None,
            database_path=database_path,
            publisher_secrets_dir=secrets,
            publisher_work_dir=tmp_path / "publisher-work",
        )
        public_output = tmp_path / "public.json"
        try:
            publisher.export_feed(config, tmp_path / "publisher.zip", public_output)
        finally:
            client.close()
        public = json.loads(public_output.read_text(encoding="utf-8"))
        assert public["risk"]["risk_per_trade_pct"] == 3
        assert public["trade_history"]["total_completed"] == 0
        assert public["trade_history"]["rows"] == []
        assert "PRIVATE" not in public_output.read_text(encoding="utf-8")
        assert database_path.read_bytes() == before
