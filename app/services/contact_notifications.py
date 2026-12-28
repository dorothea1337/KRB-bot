"""Send subscription notifications and threaded withdrawals."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ReplyParameters

from app.config import Settings
from app.database import availability
from app.database.connection import connect
from app.database.subscribers import ACTIVE_CONTACTS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Notice:
    id: int
    subscription_id: int
    kind: str
    chat_id: int
    thread_id: int
    attempts: int
    reply_to: int | None
    redacted: bool


async def _claim(settings: Settings, now: str) -> Notice | None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            """UPDATE contact_notifications AS n SET status='skipped'
               WHERE n.status='pending' AND n.chat_id=? AND n.kind='unsubscribed' AND EXISTS (
                   SELECT 1 FROM contact_notifications p
                   WHERE p.subscription_id=n.subscription_id AND p.kind='subscribed'
                     AND p.status IN ('failed','unknown','skipped')
               )""",
            (settings.storage_chat_id,),
        )
        async with db.execute(
            """SELECT n.id,n.subscription_id,n.kind,n.chat_id,n.thread_id,n.attempts,p.message_id,n.redacted
               FROM contact_notifications n LEFT JOIN contact_notifications p
                 ON p.subscription_id=n.subscription_id AND p.kind='subscribed'
               WHERE n.status='pending' AND n.chat_id=? AND (n.next_attempt_at IS NULL OR n.next_attempt_at<=?)
                 AND ((n.kind='subscribed' AND ? AND n.thread_id=?)
                   OR (n.kind='unsubscribed' AND p.status='sent' AND p.message_id>0))
               ORDER BY n.id LIMIT 1""",
            (settings.storage_chat_id, now, settings.contacts_enabled, settings.ad_contacts_topic_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            await db.execute(
                "UPDATE contact_notifications SET status='in_flight',attempts=attempts+1 WHERE id=?",
                (row[0],),
            )
        elif settings.contacts_enabled and settings.ad_contacts_topic_id is not None:
            row = await availability.claim(db, settings.storage_chat_id, settings.ad_contacts_topic_id, now)
        await db.commit()
    return Notice(*row) if row else None


async def process_notice(bot: Bot, settings: Settings, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    notice = await _claim(settings, now.isoformat())
    if not notice:
        return False

    message_id = retry_at = reply = None
    try:
        if notice.kind == "subscribed":
            async with connect(settings.database_path) as db:
                rows = await db.execute_fetchall(
                    ACTIVE_CONTACTS + " AND a.id=?", (notice.subscription_id,),
                )
                if not rows:
                    await db.execute("UPDATE contact_notifications SET status='skipped' WHERE id=?", (notice.id,))
                    return True
            name, username, user_id, phone, _, processing, signed, advertising = rows[0]
            local = datetime.fromisoformat(signed).astimezone(settings.timezone)
            text = (
                f"🟢 Новый рекламный контакт · РК-{notice.subscription_id:06d}\n\n"
                f"Имя: {' '.join(name.split())}\n"
                f"Username: {'@' + username if username else '—'}\n"
                f"Telegram ID: {user_id}\nТелефон: {phone}\n"
                f"Подписка: {local:%d.%m.%Y %H:%M} МСК\n"
                f"✅ Обработка данных · {processing}\n✅ Рассылка · {advertising}"
            )
        elif notice.kind in ("blocked", "returned"):
            text = ("🔴 Пользователь заблокировал бота. Подписка не отозвана."
                    if notice.kind == "blocked" else "🟢 Пользователь снова доступен в Telegram.")
            reply = ReplyParameters(message_id=notice.reply_to, allow_sending_without_reply=False)
        else:
            if not notice.redacted:
                try:
                    await bot.edit_message_text(
                        chat_id=notice.chat_id, message_id=notice.reply_to,
                        text="🔴 Подписка прекращена. Контактные данные удалены.",
                    )
                except TelegramBadRequest as error:
                    if "message is not modified" not in error.message.lower():
                        raise
                async with connect(settings.database_path) as db:
                    await db.execute("UPDATE contact_notifications SET redacted=1 WHERE id=?", (notice.id,))
            text = "Пользователь отписался от рекламных предложений."
            reply = ReplyParameters(message_id=notice.reply_to, allow_sending_without_reply=False)
        message = await bot.send_message(
            chat_id=notice.chat_id, message_thread_id=notice.thread_id, text=text,
            reply_parameters=reply, protect_content=False, disable_web_page_preview=True,
        )
        message_id = message.message_id if message.message_id > 0 else None
        status = "sent" if message_id else "unknown"
    except TelegramRetryAfter as error:
        status = "pending" if notice.attempts < 4 else "failed"
        if status == "pending":
            retry_at = (now + timedelta(seconds=max(1, error.retry_after))).isoformat()
    except (TelegramBadRequest, TelegramForbiddenError):
        status = "failed"
    except (TelegramAPIError, TimeoutError):
        status = "unknown"

    async with connect(settings.database_path) as db:
        if notice.kind in ("blocked", "returned"):
            await availability.finish(db, notice.id, status, message_id, retry_at)
        else:
            await db.execute(
                "UPDATE contact_notifications SET status=?,message_id=?,next_attempt_at=? WHERE id=?",
                (status, message_id, retry_at, notice.id),
            )
    if status in {"failed", "unknown"}:
        logger.warning("contact_notice_%s notification_id=%s", status, notice.id)
    return True


async def notify_contacts(bot: Bot, settings: Settings, *, ready: asyncio.Event | None = None) -> None:
    async with connect(settings.database_path) as db:
        await db.execute(
            "UPDATE contact_notifications SET status='unknown' WHERE status='in_flight' AND chat_id=?",
            (settings.storage_chat_id,),
        )
        await availability.recover(db, settings.storage_chat_id)
    while True:
        if ready is not None:
            await ready.wait()
        if not await process_notice(bot, settings):
            await asyncio.sleep(2)
