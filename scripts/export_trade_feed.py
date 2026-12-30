"""Export the public Demo trade feed from a private forensic bundle and read-only DB."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from export_dashboard_data import forensic_as_of  # noqa: E402

from cautious_crypto_bro.config import get_settings  # noqa: E402
from cautious_crypto_bro.dashboard_feed import public_feed_from_snapshot  # noqa: E402
from cautious_crypto_bro.dashboard_metrics import (  # noqa: E402
    build_channel_analytics,
    public_strategy_performance,
    public_trade_history,
)
from cautious_crypto_bro.forensic_pnl import reconcile  # noqa: E402
from cautious_crypto_bro.strategy_versions import MIRROR_STRATEGY_VERSION  # noqa: E402


def build_trade_feed(database, bundle: Path, risk: dict) -> dict:
    policy = database.execute(
        "SELECT risk_per_trade_pct FROM execution_policy WHERE id=1"
    ).fetchone()
    positions = reconcile(bundle)
    mirrored = reconcile(bundle, strategy_version=MIRROR_STRATEGY_VERSION)
    history = public_trade_history([*positions, *mirrored], available=True)
    history["as_of"] = forensic_as_of(bundle)
    channels = build_channel_analytics(database, positions)
    snapshot = {
        "generated_at": datetime.now(UTC).isoformat(),
        "trade_history": history,
        "channel_analytics": channels,
        "strategy_performance": public_strategy_performance(positions, mirrored),
        "risk": {
            **risk,
            "risk_per_trade_pct": float(policy[0]) if policy else None,
        },
    }
    # Validate every row before considering a shorter history.
    full_feed = _feed_if_fits(snapshot)
    if full_feed is not None:
        return full_feed

    # Each row adds more bytes than omitted_count can save when it loses a digit.
    # Try dropping just one row first, then bisect for the largest fitting prefix.
    rows = history["rows"]
    low, high = 0, len(rows) - 1
    keep = high
    best = None
    while low <= high:
        snapshot["trade_history"] = {
            **history,
            "rows": rows[:keep],
            "limit": max(1, keep),
            "omitted_count": history["total_completed"] - keep,
        }
        feed = _feed_if_fits(snapshot)
        if feed is None:
            high = keep - 1
        else:
            best = feed
            low = keep + 1
        keep = (low + high) // 2
    assert best is not None  # An oversized empty history raises in _feed_if_fits.
    return best


def _feed_if_fits(snapshot: dict) -> dict | None:
    try:
        return public_feed_from_snapshot(snapshot)
    except ValueError as exc:
        if (
            str(exc) != "Public feed exceeds dispatch payload budget"
            or not snapshot["trade_history"]["rows"]
        ):
            raise
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    settings = get_settings()
    risk = {
        "long_risk_multiplier": float(settings.demo_long_risk_multiplier),
        "long_momentum_gate_enabled": settings.demo_long_momentum_gate,
        "long_participation_skip_fraction": float(
            settings.demo_long_participation_skip_fraction
        ),
        "portfolio_stop_risk_cap_usdt": float(
            settings.demo_portfolio_stop_risk_cap_usdt
        )
        if settings.demo_portfolio_stop_risk_cap_usdt is not None
        else None,
        "exit_profile": settings.demo_exit_profile,
        "long_exit_control_fraction": float(settings.demo_long_exit_control_fraction),
    }
    uri = settings.database_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        feed = build_trade_feed(database, args.bundle, risk)
    args.output.write_text(json.dumps(feed, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
