"""Transactional manual reconciliation of one failed delivery operation."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

import aiosqlite

from app.config import Settings
from app.database.connection import connect


class ReconciliationError(ValueError):
    """An obsolete or invalid administrative action."""


@dataclass(frozen=True)
class ReviewOperation:
    submission_id: int
    operation_id: int
    kind: str
    status: str
    attempts: int
    chat_id: int
    thread_id: int
    expected_count: int
    known_ids: tuple[int, ...]


async def _load(db: aiosqlite.Connection, settings: Settings, operation_id: int) -> ReviewOperation | None:
    async with db.execute(
        """SELECT s.id, o.id, o.kind, o.status, o.attempts, s.target_chat_id, s.target_thread_id,
                  CASE WHEN o.kind = 'header' THEN 1 ELSE
                      (SELECT count(*) FROM delivery_op_items l
                       JOIN submission_items i ON i.id = l.item_id AND i.submission_id = s.id
                       WHERE l.op_id = o.id) END,
                  o.returned_message_ids_json
           FROM delivery_ops o JOIN submissions s ON s.id = o.submission_id
           WHERE o.id = ? AND s.target_chat_id = ? AND s.target_thread_id > 0
             AND o.status IN ('failed', 'ambiguous') AND s.status IN ('failed', 'needs_review')""",
        (operation_id, settings.storage_chat_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    return ReviewOperation(*row[:-1], tuple(json.loads(row[-1] or "[]")))


async def review_operation(settings: Settings, operation_id: int) -> ReviewOperation | None:
    async with connect(settings.database_path) as db:
        return await _load(db, settings, operation_id)


async def _validate_ids(db: aiosqlite.Connection, operation: ReviewOperation, ids: list[int]) -> None:
    if len(ids) != operation.expected_count or not ids or len(set(ids)) != len(ids):
        raise ReconciliationError(f"Укажите {operation.expected_count} разных ID для этой операции.")
    if any(not 0 < item <= 2**63 - 1 for item in ids):
        raise ReconciliationError("ID сообщений должны быть положительными числами.")
    known = {value for value in operation.known_ids if value > 0}
    if not known.issubset(ids):
        raise ReconciliationError("Список должен включать ID, которые Telegram уже вернул для этой операции.")
    async with db.execute(
        """SELECT 1 FROM delivery_ops o JOIN submissions s ON s.id = o.submission_id,
                   json_each(o.returned_message_ids_json) AS existing
           WHERE s.target_chat_id = ? AND o.id != ? AND o.status IN ('sent', 'ambiguous')
             AND existing.value IN (SELECT value FROM json_each(?))
           LIMIT 1""",
        (operation.chat_id, operation.operation_id, json.dumps(ids)),
    ) as cursor:
        if await cursor.fetchone():
            raise ReconciliationError("Один из этих ID уже связан с другой операцией доставки.")


async def resolve(
    settings: Settings, admin_id: int, operation_id: int, attempts: int, status: str,
    ids: list[int] | None = None, *, update_id: int | None = None,
) -> str:
    if admin_id not in settings.admin_ids:
        raise ReconciliationError("Действие доступно только администраторам.")
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        if update_id is not None:
            marker = await db.execute(
                "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?) ON CONFLICT DO NOTHING",
                (update_id, now),
            )
            if not marker.rowcount:
                raise ReconciliationError("Решение уже обработано.")
        operation = await _load(db, settings, operation_id)
        if operation is None or (operation.attempts, operation.status) != (attempts, status):
            raise ReconciliationError("Состояние операции изменилось. Откройте заявку заново.")
        if ids is not None:
            if operation.status != "ambiguous":
                raise ReconciliationError("Подтверждать можно только операцию с неизвестным результатом.")
            await _validate_ids(db, operation, ids)
            await db.execute(
                """UPDATE delivery_ops SET status = 'sent', returned_message_ids_json = ?,
                          error_code = NULL, next_attempt_at = NULL, updated_at = ? WHERE id = ?""",
                (json.dumps(ids), now, operation_id),
            )
            if operation.kind == "header":
                await db.execute(
                    "UPDATE submissions SET header_message_id = ? WHERE id = ?", (ids[0], operation.submission_id),
                )
            elif operation.kind == "single":
                await db.execute(
                    """UPDATE submission_items SET target_message_id = ?
                       WHERE submission_id = ? AND id IN (
                           SELECT item_id FROM delivery_op_items WHERE op_id = ?
                       )""",
                    (ids[0], operation.submission_id, operation_id),
                )
        else:
            await db.execute(
                """UPDATE delivery_ops SET status = 'pending', error_code = NULL,
                          next_attempt_at = NULL, updated_at = ? WHERE id = ?""",
                (now, operation_id),
            )

        async with db.execute(
            """SELECT status, error_code FROM delivery_ops WHERE submission_id = ?
                 AND status IN ('failed', 'ambiguous')
               ORDER BY (status = 'ambiguous') DESC, position LIMIT 1""",
            (operation.submission_id,),
        ) as cursor:
            remaining = await cursor.fetchone()
        next_status = "pending"
        error = None
        if remaining:
            next_status = "needs_review" if remaining[0] == "ambiguous" else "failed"
            error = remaining[1]
        await db.execute(
            """UPDATE submissions SET status = ?, last_error_code = ?, next_attempt_at = NULL, updated_at = ?
               WHERE id = ?""",
            (next_status, error, now, operation.submission_id),
        )
        await db.execute(
            """INSERT INTO admin_audit (admin_id, action, entity_id, result, occurred_at)
               VALUES (?, ?, ?, ?, ?)""",
            (admin_id, "delivery_confirm" if ids is not None else "delivery_retry", operation_id, next_status, now),
        )
        await db.commit()
        return next_status
