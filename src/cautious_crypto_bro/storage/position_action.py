from __future__ import annotations

from datetime import UTC, datetime
from itertools import batched
from uuid import UUID

import aiosqlite

from ..domain import (
    ApprovalMode,
    IntentStatus,
    LifecycleRoutingSkipReason,
    PositionActionIntent,
    PositionActionType,
    StoreError,
    StrategyStatus,
    TradingIntent,
)
from ._connection import _Store, sqlite_connection
from ._shared import SharedRepositoryMixin
from .schema import LATEST_SCHEMA_SQL, SIGNAL_CONTEXT_INDEX_SQL

EXPIRED_ACTION_ERROR = (
    "Lifecycle instruction expired before approval; no exchange action sent"
)
CONTRACT_REVIEW_PREFIX = "Unverified lifecycle contract: "
ROUTING_SKIP_PREFIX = "Lifecycle routing skip: "

# SQLite omits IF NOT EXISTS from the stored index definitions.
_STANDARD_DDL = {
    sql.strip()
    for sql in (
        LATEST_SCHEMA_SQL + SIGNAL_CONTEXT_INDEX_SQL.replace("IF NOT EXISTS ", "")
    ).split(";")
}


async def _withdrawal_batch_size(db: aiosqlite.Connection, count: int) -> int:
    if count < 16:
        return 1
    # Check under the writer lock. Custom triggers, views or constraints may
    # depend on updating each intent and its strategy before the next pair.
    table_count = 0
    for kind, sql in await db.execute_fetchall(
        "SELECT type, sql FROM sqlite_master WHERE sql IS NOT NULL AND "
        "tbl_name COLLATE NOCASE IN ('intents', 'position_strategies', 'position_actions')"
    ):
        if sql not in _STANDARD_DDL:
            return 1
        if kind == "table":
            table_count += 1
    return 256 if table_count == 3 else 1


def lifecycle_routing_skip_reason(
    error: str | None,
) -> LifecycleRoutingSkipReason | None:
    if error and error.startswith(ROUTING_SKIP_PREFIX):
        try:
            return LifecycleRoutingSkipReason(error.removeprefix(ROUTING_SKIP_PREFIX))
        except ValueError:
            return None
    return None


class PositionActionRepositoryImpl(SharedRepositoryMixin, _Store):
    async def prepare_manual_action_delivery(
        self, action_id: UUID, *, max_age_seconds: int
    ) -> PositionActionIntent | None:
        """Return an eligible approval or durable expired notice, never a handled action."""
        if max_age_seconds <= 0:
            raise ValueError("Lifecycle age limit must be positive")
        async with sqlite_connection(self._database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT payload_json,status,approval_mode,error FROM position_actions WHERE action_id=?",
                (str(action_id),),
            )
            row = await cursor.fetchone()
            if row is None or row[2] != ApprovalMode.MANUAL.value:
                return None
            action = PositionActionIntent.model_validate_json(row[0])
            if row[1] == IntentStatus.SKIPPED.value:
                if row[3] == EXPIRED_ACTION_ERROR or (row[3] or "").startswith(
                    CONTRACT_REVIEW_PREFIX
                ):
                    return action.model_copy(
                        update={
                            "status": IntentStatus.SKIPPED,
                            "contract_review_reason": self._contract_review_reason(
                                row[3]
                            ),
                        }
                    )
                return None
            if row[1] != IntentStatus.PENDING.value:
                return None
            if action.age_seconds(datetime.now(UTC)) <= max_age_seconds:
                return action
            cursor = await db.execute(
                "UPDATE position_actions SET status='SKIPPED',error=?,updated_at=? "
                "WHERE action_id=? AND status='PENDING' AND approval_mode='MANUAL'",
                (EXPIRED_ACTION_ERROR, datetime.now(UTC).isoformat(), str(action_id)),
            )
            if cursor.rowcount != 1:
                raise StoreError("Lifecycle expiry transition was not recorded")
            await db.commit()
        return action.model_copy(update={"status": IntentStatus.SKIPPED})

    async def get_position_action(
        self,
        action_id: UUID,
    ) -> PositionActionIntent | None:
        row = await self._fetch(
            """
            SELECT payload_json, status, approval_mode, error
            FROM position_actions
            WHERE action_id = ?
            """,
            (str(action_id),),
            row_factory=True,
        )

        if row is None:
            return None

        action = PositionActionIntent.model_validate_json(row["payload_json"])

        return action.model_copy(
            update={
                "status": IntentStatus(row["status"]),
                "approval_mode": ApprovalMode(row["approval_mode"]),
                "contract_review_reason": self._contract_review_reason(row["error"]),
                "routing_skip_reason": lifecycle_routing_skip_reason(row["error"]),
            }
        )

    @staticmethod
    def _contract_review_reason(error: str | None) -> str | None:
        if error and error.startswith(CONTRACT_REVIEW_PREFIX):
            return error.removeprefix(CONTRACT_REVIEW_PREFIX)
        return None

    async def claim_position_action_for_execution(
        self,
        action_id: UUID,
        user_id: int | None,
        *,
        expected_approval_mode: ApprovalMode | None = None,
    ) -> bool:
        return await self._transition_pending(
            table="position_actions",
            id_column="action_id",
            record_id=action_id,
            status=IntentStatus.EXECUTING,
            user_id=user_id,
            expected_approval_mode=expected_approval_mode,
        )

    async def mark_position_action_skipped(
        self,
        action_id: UUID,
        user_id: int | None,
    ) -> bool:
        return await self._transition_pending(
            table="position_actions",
            id_column="action_id",
            record_id=action_id,
            status=IntentStatus.SKIPPED,
            user_id=user_id,
        )

    async def complete_position_action(
        self,
        action: PositionActionIntent,
        order_id: str,
    ) -> None:
        """Commit a confirmed action and its strategy transition atomically."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """
                    UPDATE position_actions
                    SET status = ?, bybit_order_id = ?, error = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE action_id = ?
                    """,
                    (
                        IntentStatus.EXECUTED.value,
                        order_id,
                        str(action.action_id),
                    ),
                )

                if action.action is PositionActionType.REDUCE:
                    await db.execute(
                        """
                        UPDATE position_strategies
                        SET entry_frozen = 1, rebalance_needed = 1,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE symbol = ? AND status NOT IN (?, ?)
                        """,
                        (
                            action.symbol,
                            StrategyStatus.CLOSED.value,
                            StrategyStatus.MANUAL_OVERRIDE.value,
                        ),
                    )
                else:
                    await db.execute(
                        """
                        UPDATE position_strategies
                        SET status = ?, entry_frozen = 1, rebalance_needed = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE symbol = ? AND status NOT IN (?, ?, ?)
                        """,
                        (
                            StrategyStatus.CLOSING.value,
                            action.symbol,
                            StrategyStatus.CLOSED.value,
                            StrategyStatus.MANUAL_OVERRIDE.value,
                            StrategyStatus.UNCERTAIN.value,
                        ),
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def mark_position_action_failed(
        self,
        action_id: UUID,
        error: str,
    ) -> None:
        await self._mark_failed(
            table="position_actions",
            id_column="action_id",
            record_id=action_id,
            error=error,
        )

    async def mark_position_action_uncertain(
        self,
        action_id: UUID,
        symbol: str,
        order_id: str | None,
        error: str,
    ) -> None:
        """Persist ambiguous execution and quarantine exposure in one commit."""
        async with sqlite_connection(self._database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """
                    UPDATE position_actions
                    SET status = ?, bybit_order_id = ?, error = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE action_id = ?
                    """,
                    (
                        IntentStatus.UNCERTAIN.value,
                        order_id,
                        error[:2000],
                        str(action_id),
                    ),
                )
                await db.execute(
                    """
                    UPDATE position_strategies
                    SET status = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE symbol = ? AND status IN (?, ?, ?, ?)
                    """,
                    (
                        StrategyStatus.UNCERTAIN.value,
                        symbol.upper(),
                        StrategyStatus.ENTERING.value,
                        StrategyStatus.OPEN_RISK.value,
                        StrategyStatus.PROFIT_PROTECTED.value,
                        StrategyStatus.CLOSING.value,
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def get_recent_executed_closes(
        self,
        *,
        limit: int = 100,
    ) -> tuple[PositionActionIntent, ...]:
        """Filter closes after limiting the most recent executed actions.

        Equal timestamps follow ascending rowid across all approval modes.
        This keeps ANALYZE from changing which actions fall inside the limit.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")

        rows = await self._fetch(
            """
            SELECT payload_json, status
            FROM position_actions
            WHERE status = 'EXECUTED'
            ORDER BY created_at DESC, rowid ASC
            LIMIT ?
            """,
            (limit,),
            many=True,
            row_factory=True,
        )

        actions = (
            PositionActionIntent.model_validate_json(row["payload_json"]).model_copy(
                update={"status": IntentStatus(row["status"])}
            )
            for row in rows
        )

        return tuple(
            action for action in actions if action.action is PositionActionType.CLOSE
        )

    async def entry_cancellation_targets(
        self, action: PositionActionIntent
    ) -> tuple[UUID, ...]:
        rows = await self._fetch(
            "SELECT payload_json FROM intents WHERE channel_id = ? AND status IN (?, ?, ?, ?, ?)",
            (
                action.source.channel_id,
                IntentStatus.EXECUTING.value,
                IntentStatus.FAILED.value,
                IntentStatus.PENDING.value,
                IntentStatus.EXECUTED.value,
                IntentStatus.UNCERTAIN.value,
            ),
            many=True,
        )
        intents = (TradingIntent.model_validate_json(row[0]) for row in rows)
        return tuple(
            i.intent_id
            for i in intents
            if i.symbol == action.symbol
            and action.target_strategy_id in (None, i.intent_id)
            and i.source.published_at <= action.source.published_at
            and (action.expected_side is None or i.side is action.expected_side)
        )

    async def record_entry_cancellation(
        self,
        action: PositionActionIntent,
        targets: tuple[UUID, ...],
        *,
        complete: bool = False,
        flat: bool = False,
        error: str | None = None,
    ) -> None:
        async with sqlite_connection(self._database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            batch_size = await _withdrawal_batch_size(db, len(targets))
            for ids in batched(map(str, targets), batch_size):
                await db.executemany(
                    "UPDATE intents SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP WHERE intent_id = ? AND status IN (?, ?)",
                    (
                        (
                            IntentStatus.SKIPPED.value,
                            "Entry withdrawn by source",
                            ident,
                            IntentStatus.PENDING.value,
                            IntentStatus.EXECUTING.value,
                        )
                        for ident in ids
                    ),
                )
                await db.executemany(
                    "UPDATE position_strategies SET entry_frozen = 1, rebalance_needed = 1, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ? AND status != ?",
                    ((ident, StrategyStatus.CLOSED.value) for ident in ids),
                )
                if complete and flat:
                    await db.executemany(
                        "UPDATE position_strategies SET status = ?, rebalance_needed = 0, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                        ((StrategyStatus.CLOSED.value, ident) for ident in ids),
                    )
            if complete or error is not None:
                await db.execute(
                    "UPDATE position_actions SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP WHERE action_id = ?",
                    (
                        IntentStatus.EXECUTED.value
                        if complete
                        else IntentStatus.UNCERTAIN.value,
                        error,
                        str(action.action_id),
                    ),
                )
            await db.commit()
