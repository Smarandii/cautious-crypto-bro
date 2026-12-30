from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator, Sequence
from contextvars import copy_context
from datetime import datetime
from decimal import Decimal, getcontext, setcontext
from threading import Event

from ..domain import AccountPnlSummary, AccountPnlSyncState, ClosedPnlRecord, StoreError
from ._connection import _Store, sqlite_connection


def _closed_pnl_parameters(record: ClosedPnlRecord) -> tuple[str | None, ...]:
    return (
        record.record_id,
        record.order_id,
        record.symbol,
        record.position_side.value,
        str(record.closed_pnl),
        str(record.closed_size),
        str(record.avg_entry_price) if record.avg_entry_price is not None else None,
        str(record.avg_exit_price) if record.avg_exit_price is not None else None,
        record.updated_at.isoformat(),
    )


class PnlRepositoryImpl(_Store):
    async def upsert_closed_pnl(
        self,
        records: Sequence[ClosedPnlRecord],
    ) -> None:
        if not records:
            return

        async with sqlite_connection(self._database_path) as db:
            sql = """
                INSERT INTO account_closed_pnl(
                    record_id,
                    order_id,
                    symbol,
                    position_side,
                    closed_pnl,
                    closed_size,
                    avg_entry_price,
                    avg_exit_price,
                    closed_at,
                    synced_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    CURRENT_TIMESTAMP
                )
                ON CONFLICT(record_id)
                DO UPDATE SET
                    order_id =
                        excluded.order_id,
                    symbol =
                        excluded.symbol,
                    position_side =
                        excluded.position_side,
                    closed_pnl =
                        excluded.closed_pnl,
                    closed_size =
                        excluded.closed_size,
                    avg_entry_price =
                        excluded.avg_entry_price,
                    avg_exit_price =
                        excluded.avg_exit_price,
                    closed_at =
                        excluded.closed_at,
                    synced_at =
                        CURRENT_TIMESTAMP
                """
            # SQLite consumes the iterator on its worker. Copy the mutable
            # decimal context too, so formatting stays stable throughout.
            snapshot = tuple(records)
            context = copy_context()
            context.run(setcontext, getcontext().copy())
            cancelled = Event()

            def rows() -> Iterator[tuple[str | None, ...]]:
                for record in snapshot:
                    if cancelled.is_set():
                        return
                    yield context.run(_closed_pnl_parameters, record)

            # Keep the writer independent of event-loop scheduling between rows.
            try:
                await db.executemany(sql, rows())
            except asyncio.CancelledError:
                # Cancelling the await leaves SQLite running until it drains.
                cancelled.set()
                raise

            await db.commit()

    async def get_account_pnl_sync_state(
        self,
    ) -> AccountPnlSyncState | None:
        row = await self._fetch(
            """
            SELECT history_start_at, last_synced_at
            FROM account_pnl_sync
            WHERE id = 1
            """
        )

        if row is None:
            return None

        return AccountPnlSyncState(
            history_start_at=datetime.fromisoformat(row[0]),
            last_synced_at=datetime.fromisoformat(row[1]),
        )

    async def mark_account_pnl_synced(
        self,
        *,
        history_start_at: datetime,
        last_synced_at: datetime,
    ) -> None:
        async with sqlite_connection(self._database_path) as db:
            await db.execute(
                """
                INSERT INTO account_pnl_sync(
                    id,
                    history_start_at,
                    last_synced_at,
                    updated_at
                )
                VALUES (
                    1,
                    ?,
                    ?,
                    CURRENT_TIMESTAMP
                )
                ON CONFLICT(id)
                DO UPDATE SET
                    history_start_at =
                        CASE
                            WHEN
                                excluded.history_start_at
                                <
                                account_pnl_sync.history_start_at
                            THEN
                                excluded.history_start_at
                            ELSE
                                account_pnl_sync.history_start_at
                        END,
                    last_synced_at =
                        CASE
                            WHEN
                                excluded.last_synced_at
                                >
                                account_pnl_sync.last_synced_at
                            THEN
                                excluded.last_synced_at
                            ELSE
                                account_pnl_sync.last_synced_at
                        END,
                    updated_at =
                        CURRENT_TIMESTAMP
                """,
                (
                    history_start_at.isoformat(),
                    last_synced_at.isoformat(),
                ),
            )

            await db.commit()

    async def get_account_pnl_summary(
        self,
    ) -> AccountPnlSummary | None:
        sync_state = await self.get_account_pnl_sync_state()

        if sync_state is None:
            return None

        realized = Decimal("0")
        record_count = positive_count = negative_count = 0
        try:
            async with (
                sqlite_connection(self._database_path) as db,
                db.execute("SELECT closed_pnl FROM account_closed_pnl") as cursor,
            ):
                while rows := await cursor.fetchmany(2048):
                    values = [Decimal(row[0]) for row in rows]
                    # Preserve Decimal rounding order across batch boundaries.
                    realized = sum(values, realized)
                    record_count += len(values)
                    positive_count += sum(value > 0 for value in values)
                    negative_count += sum(value < 0 for value in values)
        except sqlite3.Error as exc:
            raise StoreError(f"SQLite operation failed: {exc}") from exc

        return AccountPnlSummary(
            realized_pnl=realized,
            record_count=record_count,
            positive_count=positive_count,
            negative_count=negative_count,
            history_start_at=sync_state.history_start_at,
            last_synced_at=sync_state.last_synced_at,
        )
