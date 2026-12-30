"""Durable bounded replay work; completed pages do not prove immutable history."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Sequence
from datetime import datetime

import aiosqlite

from ..domain import StoreError
from ..execution_history import (
    HISTORY_PAGE_BUDGET,
    HISTORY_QUERY_BUDGET,
    HISTORY_QUERY_INTERVAL_MS,
    HISTORY_RETENTION_MS,
    HISTORY_WINDOW_MS,
    RECENT_HISTORY_MS,
    HistoryQuery,
)
from ._connection import _Store, sqlite_connection

DAY_MS = 24 * 60 * 60 * 1000


def _retention_floor(now_ms: int) -> int:
    # Keep one full day of request headroom, then align inside the limit.
    # The floor stays stable within a UTC day, preserving page cursors.
    return max(1, ((now_ms - HISTORY_RETENTION_MS) // DAY_MS + 2) * DAY_MS)


def _window(
    lane: str,
    previous_end: int,
    now_ms: int,
    allocation_since_ms: int | None = None,
    *,
    wrap: bool = False,
) -> tuple[int, int]:
    recent = max(1, now_ms - RECENT_HISTORY_MS)
    if lane == "recent":
        return max(recent, allocation_since_ms or 1), now_ms
    floor = max(_retention_floor(now_ms), allocation_since_ms or 1)
    start = previous_end + 1
    if wrap or start < floor or start >= recent:
        start = floor
    return start, min(start + HISTORY_WINDOW_MS, recent - 1)


def _allocation_clock(
    _cursor: sqlite3.Cursor, row: tuple[str, str]
) -> tuple[str, int | None]:
    symbol, payload = row
    try:
        created = datetime.fromisoformat(
            json.loads(payload)["created_at"].replace("Z", "+00:00")
        )
        if created.tzinfo is None:
            return symbol, None
        return symbol, int(created.timestamp() * 1000)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, OSError):
        return symbol, None


async def _allocation_bounds(
    db: aiosqlite.Connection, symbols: Sequence[str], now_ms: int
) -> dict[str, int | None]:
    """Unknown legacy clocks retain full catch-up; no inferred fill timestamps."""
    cursor = await db.execute(
        "SELECT g.symbol,z.plan_json FROM zone_allocations z "
        "JOIN zone_groups g USING(group_id) "
        "WHERE g.symbol IN (SELECT value FROM json_each(?))",
        (json.dumps(symbols),),
    )
    # Decode on the SQLite worker as each row arrives. Only this cursor
    # returns clocks, so fetchall need not retain every serialized plan.
    # aiosqlite types the setter as a class, but SQLite accepts any callable.
    cursor.row_factory = _allocation_clock  # pyright: ignore[reportAttributeAccessIssue]
    try:
        clocks = await cursor.fetchall()
    except asyncio.CancelledError:
        # Closing this dedicated connection waits for the worker. Stop the
        # scan so it does not hold the writer lock decoding discarded plans.
        await db.interrupt()
        raise
    oldest: dict[str, int] = {}
    unknown = set()
    for symbol, timestamp in clocks:
        if timestamp is None or timestamp <= 0 or timestamp > now_ms:
            unknown.add(symbol)
        else:
            oldest[symbol] = min(timestamp, oldest.get(symbol, timestamp))
    # A day of headroom preserves broker/application clock differences and
    # boundary fills; creation evidence narrows reads, never proves completion.
    return {
        symbol: max(1, oldest[symbol] - DAY_MS)
        if symbol in oldest and symbol not in unknown
        else None
        for symbol in symbols
    }


class ZoneHistoryRepositoryImpl(_Store):
    async def prepare_zone_history_queries(
        self, symbols: Sequence[str], now_ms: int
    ) -> tuple[HistoryQuery, ...]:
        if not symbols:
            return ()
        floor = _retention_floor(now_ms)
        async with sqlite_connection(self._database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            symbols = tuple(sorted(set(symbols)))
            bounds = await _allocation_bounds(db, symbols, now_ms)
            eligible = []
            windows = []
            resets = []
            for symbol in symbols:
                query_floor = max(floor, bounds[symbol] or 1)
                for lane in ("recent", "archive"):
                    if lane == "archive" and query_floor >= max(
                        1, now_ms - RECENT_HISTORY_MS
                    ):
                        continue
                    eligible.append((symbol, lane))
                    start, end = _window(lane, 0, now_ms, bounds[symbol])
                    windows.append((symbol, lane, start, end, floor))
                    resets.append((start, end, symbol, lane, query_floor))
            await db.executemany(
                "INSERT OR IGNORE INTO zone_history_queries"
                "(symbol,lane,start_ms,end_ms,limited_before_ms) VALUES (?,?,?,?,?)",
                windows,
            )
            # Retention is an explicit limitation, never fabricated coverage.
            await db.executemany(
                "UPDATE zone_history_queries SET start_ms=?,end_ms=?,cursor='',"
                "seen_cursors_json='[]',last_error='History window precedes allocation/retention boundary' "
                "WHERE symbol=? AND lane=? AND start_ms<?",
                resets,
            )
            await db.executemany(
                "UPDATE zone_history_queries SET limited_before_ms=? "
                "WHERE symbol=? AND lane=?",
                ((floor, symbol, lane) for symbol, lane in eligible),
            )
            # Bind exact pairs as data so the SQL expression depth stays constant.
            cursor = await db.execute(
                "SELECT symbol,lane,start_ms,end_ms,cursor,seen_cursors_json,limited_before_ms "
                "FROM zone_history_queries JOIN json_each(?) AS eligible "
                "ON symbol=json_extract(eligible.value,'$[0]') "
                "AND lane=json_extract(eligible.value,'$[1]') "
                "WHERE last_attempt_ms<=? ORDER BY last_attempt_ms,lane DESC,symbol LIMIT ?",
                (
                    json.dumps(eligible),
                    now_ms - HISTORY_QUERY_INTERVAL_MS,
                    HISTORY_QUERY_BUDGET,
                ),
            )
            queries = tuple(
                HistoryQuery(
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    tuple(json.loads(row[5])),
                    now_ms,
                    row[6],
                    bounds[row[0]],
                )
                for row in await cursor.fetchall()
            )
            await db.executemany(
                "UPDATE zone_history_queries SET last_attempt_ms=? WHERE symbol=? AND lane=?",
                ((now_ms, query.symbol, query.lane) for query in queries),
            )
            await db.commit()
        return queries

    async def finish_zone_history_query(
        self,
        query: HistoryQuery,
        next_cursor: str,
        now_ms: int,
        *,
        error: str | None = None,
    ) -> None:
        if error is None and next_cursor:
            if next_cursor in (*query.seen_cursors, query.cursor):
                raise StoreError(
                    "Execution history cursor repeated across persisted pages"
                )
            if len(query.seen_cursors) >= HISTORY_PAGE_BUDGET - 1:
                raise StoreError(
                    "Execution history page budget exceeded; query remains incomplete"
                )
        start, end = query.start_ms, query.end_ms
        seen = (*query.seen_cursors, next_cursor) if next_cursor else ()
        completed = error is None and not next_cursor
        if completed:
            start, end = _window(
                query.lane,
                query.end_ms,
                now_ms,
                query.allocation_since_ms,
                wrap=query.lane == "archive"
                and query.end_ms - query.start_ms < HISTORY_WINDOW_MS,
            )
        if error is not None:
            # Retry the same window from its first page: expired cursors must
            # not strand recovery. Already retained execution IDs are idempotent.
            next_cursor, seen = "", ()
        async with sqlite_connection(self._database_path) as db:
            cursor = await db.execute(
                "UPDATE zone_history_queries SET start_ms=?,end_ms=?,cursor=?,"
                "seen_cursors_json=?,last_error=?,"
                "completed_start_ms=CASE WHEN ? THEN ? ELSE completed_start_ms END,"
                "completed_end_ms=CASE WHEN ? THEN ? ELSE completed_end_ms END,"
                "completed_at_ms=CASE WHEN ? THEN ? ELSE completed_at_ms END "
                "WHERE symbol=? AND lane=? AND start_ms=? AND end_ms=? AND cursor=? "
                "AND last_attempt_ms=?",
                (
                    start,
                    end,
                    next_cursor,
                    json.dumps(seen),
                    error[:1000] if error else None,
                    completed,
                    query.start_ms,
                    completed,
                    query.end_ms,
                    completed,
                    now_ms,
                    query.symbol,
                    query.lane,
                    query.start_ms,
                    query.end_ms,
                    query.cursor,
                    query.attempted_at_ms,
                ),
            )
            if cursor.rowcount != 1:
                raise StoreError("Execution history query ownership changed")
            await db.commit()
