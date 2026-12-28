"""Transactional submission and delivery queue operations."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiosqlite

from app.config import Settings
from app.database.connection import connect


@dataclass(frozen=True)
class SubmissionLimit:
    wait: timedelta


async def _submission_limit(
    db: aiosqlite.Connection, settings: Settings, owner: int, now: datetime,
) -> SubmissionLimit | None:
    # Each window reopens when its Nth most recent accepted submission ages out.
    # This also handles a limit lowered below the current number of submissions.
    available = now
    for limit, window in (
        (settings.max_submissions_per_10_min, timedelta(minutes=10)),
        (settings.max_submissions_per_day, timedelta(days=1)),
    ):
        async with db.execute(
            """SELECT submitted_at FROM submissions
               WHERE user_id=? AND submitted_at IS NOT NULL
               ORDER BY submitted_at DESC LIMIT 1 OFFSET ?""",
            (owner, limit - 1),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            available = max(available, datetime.fromisoformat(row[0]) + window)
    return SubmissionLimit(available - now) if available > now else None


async def submit(
    db: aiosqlite.Connection, settings: Settings, draft_id: int, owner: int, now: str,
) -> str | SubmissionLimit:
    async with db.execute(
        """SELECT s.status, s.type, u.full_name, u.username
           FROM submissions s JOIN users u ON u.telegram_id = s.user_id
           WHERE s.id = ? AND s.user_id = ?""",
        (draft_id, owner),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return "missing"
    status, kind, name, username = row
    if status != "draft":
        return status

    items = await db.execute_fetchall(
        """SELECT id, media_group_id, source_message_id, created_at FROM submission_items
           WHERE submission_id = ? ORDER BY source_message_id""",
        (draft_id,),
    )
    if not items:
        return "empty"
    cutoff = datetime.fromisoformat(now) - timedelta(seconds=2)
    if any(item[1] and datetime.fromisoformat(item[3]) > cutoff for item in items):
        return "album_receiving"
    limit = await _submission_limit(db, settings, owner, datetime.fromisoformat(now))
    if limit:
        return limit
    thread = settings.news_topic_id if kind == "news" else settings.info_topic_id
    await db.execute(
        """UPDATE submissions SET status = 'pending', submitted_at = ?, updated_at = ?,
                  author_name = ?, author_username = ?, target_chat_id = ?, target_thread_id = ?
           WHERE id = ? AND user_id = ? AND status = 'draft'""",
        (now, now, name, username, settings.storage_chat_id, thread, draft_id, owner),
    )
    await db.execute(
        "INSERT INTO delivery_ops (submission_id, position, kind, updated_at) VALUES (?, 0, 'header', ?)",
        (draft_id, now),
    )
    groups = {}
    for item in items:
        item_id, album, _, _ = item
        groups.setdefault((album, None if album else item_id), []).append(item)
    for position, ((album, _), group) in enumerate(groups.items(), 1):
        async with db.execute(
            """INSERT INTO delivery_ops (submission_id, position, kind, updated_at)
               VALUES (?, ?, ?, ?) RETURNING id""",
            (draft_id, position, "album" if album else "single", now),
        ) as cursor:
            (op_id,) = await cursor.fetchone()
        await db.executemany(
            "INSERT INTO delivery_op_items (op_id, item_id, position) VALUES (?, ?, ?)",
            [(op_id, item[0], index) for index, item in enumerate(group, 1)],
        )
    return "accepted"


@dataclass(frozen=True)
class Submission:
    id: int
    user_id: int
    kind: str
    chat_id: int
    thread_id: int
    author_name: str
    author_username: str | None
    submitted_at: str
    item_count: int
    header_id: int | None
    display_number: str


@dataclass(frozen=True)
class Operation:
    id: int
    kind: str
    items: list[tuple[int, int, int]]
    attempts: int


async def claim(settings: Settings, now: str) -> Submission | None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            """SELECT id, user_id, type, target_chat_id, target_thread_id, author_name,
                      author_username, submitted_at,
                      (SELECT count(*) FROM submission_items WHERE submission_id = s.id),
                      header_message_id, display_number
               FROM submissions s WHERE status = 'pending'
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM submissions
                      WHERE status = 'pending' AND last_error_code = 'TelegramRetryAfter'
                        AND target_chat_id = s.target_chat_id AND next_attempt_at > ?
                  )
               ORDER BY id LIMIT 1""",
            (now, now),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            await db.rollback()
            return None
        await db.execute(
            "UPDATE submissions SET status = 'sending', updated_at = ? WHERE id = ? AND status = 'pending'",
            (now, row[0]),
        )
        await db.commit()
        return Submission(*row)


async def forward_sources(
    settings: Settings, submission_id: int,
) -> list[tuple[str, str | None, str | None, int | None]]:
    async with connect(settings.database_path) as db:
        return list(await db.execute_fetchall(
            """SELECT forward_origin_type, forward_origin_name,
                      forward_origin_username, forward_origin_message_id
               FROM submission_items
               WHERE submission_id = ? AND forward_origin_type IS NOT NULL
               ORDER BY position""",
            (submission_id,),
        ))


async def begin_operation(settings: Settings, submission_id: int, now: str) -> Operation | None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            """SELECT id, kind, attempts FROM delivery_ops
               WHERE submission_id = ? AND status = 'pending' ORDER BY position LIMIT 1""",
            (submission_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            await db.rollback()
            return None
        op_id, kind, attempts = row
        items = await db.execute_fetchall(
            """SELECT i.id, i.source_chat_id, i.source_message_id FROM delivery_op_items oi
               JOIN submission_items i ON i.id = oi.item_id AND i.submission_id = ?
               WHERE oi.op_id = ? ORDER BY oi.position""",
            (submission_id, op_id),
        )
        await db.execute(
            """UPDATE delivery_ops SET status = 'in_flight', attempts = attempts + 1, updated_at = ?
               WHERE id = ? AND status = 'pending'""",
            (now, op_id),
        )
        await db.commit()
        return Operation(op_id, kind, items, attempts + 1)


async def record_result(
    settings: Settings, job: Submission, op: Operation, now: str, message_ids: list[int],
    *, failure: tuple[str, str, str] | None = None, retry_at: str | None = None,
) -> None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        op_status, job_status, code = failure or ("sent", "sending", None)
        await db.execute(
            """UPDATE delivery_ops SET status = ?, updated_at = ?, returned_message_ids_json = ?, error_code = ?, next_attempt_at = ?
               WHERE id = ? AND status = 'in_flight'""",
            (op_status, now, json.dumps(message_ids), code, retry_at, op.id),
        )
        if failure:
            await db.execute(
                """UPDATE submissions SET status = ?, updated_at = ?, last_error_code = ?, next_attempt_at = ?
                   WHERE id = ? AND status = 'sending'""",
                (job_status, now, code, retry_at, job.id),
            )
        elif op.kind == "header":
            await db.execute(
                "UPDATE submissions SET header_message_id = ? WHERE id = ?", (message_ids[0], job.id),
            )
        elif op.kind == "single":
            await db.execute(
                "UPDATE submission_items SET target_message_id = ? WHERE id = ? AND submission_id = ?",
                (message_ids[0], op.items[0][0], job.id),
            )
        await db.commit()


async def finish(settings: Settings, submission_id: int, now: str) -> bool:
    async with connect(settings.database_path) as db:
        async with db.execute(
            """UPDATE submissions SET status = 'sent', sent_at = ?, updated_at = ?, last_error_code = NULL, next_attempt_at = NULL
               WHERE id = ? AND status = 'sending' AND header_message_id IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM delivery_ops WHERE submission_id = ? AND status != 'sent')""",
            (now, now, submission_id, submission_id),
        ) as cursor:
            return cursor.rowcount == 1


async def recover(settings: Settings, now: str) -> None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            """UPDATE delivery_ops SET status = 'ambiguous', error_code = 'interrupted', updated_at = ?
               WHERE status = 'in_flight' AND submission_id IN (
                   SELECT id FROM submissions WHERE status = 'sending'
               )""",
            (now,),
        )
        await db.execute(
            """UPDATE submissions SET status = 'needs_review', last_error_code = 'interrupted',
                      next_attempt_at = NULL, updated_at = ?
               WHERE status = 'sending' AND EXISTS (
                   SELECT 1 FROM delivery_ops WHERE submission_id = submissions.id AND status = 'ambiguous'
               )""",
            (now,),
        )
        await db.execute(
            """UPDATE submissions SET status = 'pending', updated_at = ?
               WHERE status = 'sending' AND NOT EXISTS (
                   SELECT 1 FROM delivery_ops
                   WHERE submission_id = submissions.id AND status NOT IN ('sent', 'pending')
               )""",
            (now,),
        )
        await db.commit()
