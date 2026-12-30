from __future__ import annotations

from uuid import UUID

import aiosqlite

from ..domain import ApprovalMode, IntentStatus
from ._connection import _Store, sqlite_connection


class SharedRepositoryMixin(_Store):
    async def _transition_pending(
        self,
        *,
        table: str,
        id_column: str,
        record_id: UUID,
        status: IntentStatus,
        user_id: int | None,
        expected_approval_mode: ApprovalMode | None = None,
    ) -> bool:
        approval_filter = ""
        parameters: list[object] = [
            status.value,
            user_id,
            str(record_id),
            IntentStatus.PENDING.value,
        ]

        if expected_approval_mode is not None:
            approval_filter = " AND approval_mode = ?"
            parameters.append(expected_approval_mode.value)

        async with sqlite_connection(self._database_path) as db:
            ownership_filter = ""
            if table == "intents":
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='demo_intent_assignments'"
                ) as cursor:
                    if await cursor.fetchone() is not None:
                        ownership_filter = (
                            "AND NOT EXISTS (SELECT 1 FROM demo_intent_assignments "
                            "WHERE intent_id = intents.intent_id)"
                        )
            cursor = await db.execute(
                f"""
                UPDATE {table}
                SET
                    status = ?,
                    decision_user_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE
                    {id_column} = ?
                    AND status = ?
                    {approval_filter}
                    {ownership_filter}
                """,
                parameters,
            )
            await db.commit()
            return cursor.rowcount == 1

    async def _mark_failed(
        self,
        *,
        table: str,
        id_column: str,
        record_id: UUID,
        error: str,
    ) -> None:
        async with sqlite_connection(self._database_path) as db:
            await db.execute(
                f"""
                UPDATE {table}
                SET
                    status = ?,
                    error = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE {id_column} = ?
                """,
                (
                    IntentStatus.FAILED.value,
                    error[:2000],
                    str(record_id),
                ),
            )
            await db.commit()

    async def _get_pending_auto_ids(
        self,
        *,
        table: str,
        id_column: str,
        limit: int | None,
    ) -> tuple[UUID, ...]:
        rows = await self._fetch(
            f"""
            SELECT {id_column}
            FROM {table}
            WHERE approval_mode = ? AND status = ?
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (
                ApprovalMode.AUTO.value,
                IntentStatus.PENDING.value,
                limit if limit is not None else -1,
            ),
            many=True,
        )

        return tuple(UUID(row[0]) for row in rows)

    @staticmethod
    async def _quarantine_executing_records(
        db: aiosqlite.Connection,
        *,
        table: str,
        id_column: str,
        has_executions: bool,
        error: str,
    ) -> tuple[UUID, ...]:
        await db.execute(
            f"""INSERT OR IGNORE INTO manual_deliveries(record_id, kind)
                SELECT {id_column}, ? FROM {table}
                WHERE status = 'EXECUTING' AND approval_mode = 'AUTO'""",
            ("OPEN" if table == "intents" else "ACTION",),
        )
        cursor = await db.execute(
            f"SELECT {id_column} FROM {table} WHERE ? AND status = ?",
            (has_executions, IntentStatus.EXECUTING.value),
        )
        record_ids = tuple(UUID(row[0]) for row in await cursor.fetchall())
        await db.execute(
            f"""
            UPDATE {table}
            SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP
            WHERE ? AND status = ?
            """,
            (
                IntentStatus.UNCERTAIN.value,
                error,
                has_executions,
                IntentStatus.EXECUTING.value,
            ),
        )
        return record_ids
