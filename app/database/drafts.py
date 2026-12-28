"""SQLite operations for the intake transaction."""

import aiosqlite

from aiogram.types import (
    Message, MessageOriginChannel, MessageOriginChat, MessageOriginHiddenUser, MessageOriginUser, User,
)


async def find_draft(db: aiosqlite.Connection, user_id: int):
    async with db.execute(
        """SELECT id, type, display_number, (SELECT count(*) FROM submission_items WHERE submission_id = s.id)
           FROM submissions AS s WHERE user_id = ? AND status = 'draft'""",
        (user_id,),
    ) as cursor:
        return await cursor.fetchone()


async def create_draft(db: aiosqlite.Connection, user: User, kind: str, now: str) -> tuple[int, str]:
    await db.execute(
        """INSERT INTO users (telegram_id, username, full_name, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(telegram_id) DO UPDATE SET
               username = excluded.username, full_name = excluded.full_name,
               updated_at = excluded.updated_at""",
        (user.id, user.username, user.full_name, now, now),
    )
    async with db.execute(
        """INSERT INTO submissions (user_id, type, created_at, updated_at, series_number)
           SELECT ?, ?, ?, ?, coalesce(max(series_number), 0) + 1 FROM submissions
           WHERE type = ? RETURNING id, display_number""",
        (user.id, kind, now, now, kind),
    ) as cursor:
        draft_id, number = await cursor.fetchone()
        return draft_id, number


def _forward_origin(message: Message) -> tuple:
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.type, origin.chat.title, origin.chat.username, origin.chat.id, origin.message_id
    if isinstance(origin, MessageOriginChat):
        return origin.type, origin.sender_chat.title, origin.sender_chat.username, origin.sender_chat.id, None
    if isinstance(origin, MessageOriginUser):
        return origin.type, origin.sender_user.full_name, origin.sender_user.username, None, None
    if isinstance(origin, MessageOriginHiddenUser):
        return origin.type, origin.sender_user_name, None, None, None
    return None, None, None, None, None


async def append_message(
    db: aiosqlite.Connection, draft_id: int, message: Message, now: str
) -> bool:
    media = getattr(message, message.content_type, None)
    if message.photo:
        media = message.photo[-1]
    async with db.execute(
        """INSERT INTO submission_items (
               submission_id, position, source_chat_id, source_message_id, media_group_id,
               content_type, text_content, file_name, file_id, created_at,
               forward_origin_type, forward_origin_name, forward_origin_username,
               forward_origin_chat_id, forward_origin_message_id
           )
           VALUES (?, (SELECT coalesce(max(position), 0) + 1 FROM submission_items
                       WHERE submission_id = ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source_chat_id, source_message_id) DO NOTHING""",
        (
            draft_id, draft_id, message.chat.id, message.message_id, message.media_group_id,
            message.content_type, message.text or message.caption, getattr(media, "file_name", None),
            getattr(media, "file_id", None), now, *_forward_origin(message),
        ),
    ) as cursor:
        added = cursor.rowcount == 1
    if added:
        await db.execute("UPDATE submissions SET updated_at = ? WHERE id = ?", (now, draft_id))
    return added


async def close_draft(db: aiosqlite.Connection, draft_id: int, status: str, now: str) -> None:
    await db.execute("DELETE FROM submission_items WHERE submission_id = ?", (draft_id,))
    await db.execute(
        """UPDATE submissions SET status = ?, updated_at = ?, user_id = NULL,
                  author_name = NULL, author_username = NULL
           WHERE id = ? AND status = 'draft'""",
        (status, now, draft_id),
    )


async def cleanup(db: aiosqlite.Connection, draft_cutoff: str, update_cutoff: str, now: str) -> None:
    async with db.execute(
        "SELECT id FROM submissions WHERE status = 'draft' AND updated_at <= ?", (draft_cutoff,)
    ) as cursor:
        expired = await cursor.fetchall()
    for (draft_id,) in expired:
        await close_draft(db, draft_id, "expired", now)
    await db.execute("DELETE FROM processed_updates WHERE processed_at <= ?", (update_cutoff,))


async def album_submitted(db: aiosqlite.Connection, message: Message) -> bool:
    async with db.execute(
        """SELECT 1 FROM submission_items AS i JOIN submissions AS s ON s.id = i.submission_id
           WHERE i.source_chat_id = ? AND i.media_group_id = ? AND s.submitted_at IS NOT NULL
           LIMIT 1""",
        (message.chat.id, message.media_group_id),
    ) as cursor:
        return await cursor.fetchone() is not None
