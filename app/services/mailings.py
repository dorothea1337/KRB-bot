"""One Telegram operation per durable checkpoint, scoped to the approved campaign audience."""

import asyncio
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter,
)

from app.config import Settings
from app.database import mailings as repo
from app.database.connection import connect
from app.services import contacts
from app.services.intake import _contact_reply, timestamp
from app.services.replies import Preview


async def _send(bot, settings, job):
    if job.kind == "invite":
        offer = _contact_reply(contacts.Step("contact"), settings, None)
        message = await bot.send_message(job.user_id, offer.text, reply_markup=offer.keyboard,
                                         parse_mode=offer.parse_mode, disable_web_page_preview=True)
        return [message.message_id], 1, False
    visual = [item for item in job.items if item.kind != "document"]
    documents = [item for item in job.items if item.kind == "document"]
    batches = [batch for batch in (visual, documents) if batch] or [[]]
    items = batches[job.part]
    preview = Preview(job.draft.body if not job.part else "", job.draft.entities if not job.part else "[]", items)
    messages = await preview.send(bot, job.user_id)
    return [message.message_id for message in messages], max(1, len(items)), job.part + 1 < len(batches)


async def _report(bot, settings, cid, editor, now):
    from app.polling import _is_member

    async with connect(settings.database_path) as db:
        text, _ = await repo.stats(db, cid, editor, now)
    result, retry_at = "failed", None
    try:
        if settings.campaign_access(editor) and await _is_member(bot, settings.storage_chat_id, editor):
            await bot.send_message(editor, text)
            result = "sent"
    except TelegramRetryAfter as error:
        result, retry_at = "pending", repo.after(now, max(1, error.retry_after))
    except (TelegramAPIError, TimeoutError):
        pass
    async with connect(settings.database_path) as db:
        await db.execute("""UPDATE campaign_runs SET report_status=?,report_after=?
            WHERE campaign_id=? AND report_status='sending'""", (result, retry_at, cid))


async def process_one(bot: Bot, settings: Settings, now: str, lock: asyncio.Lock) -> bool:
    # Reserve the offer and its dialog atomically. Never wait for Telegram under the intake lock.
    async with lock:
        async with connect(settings.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            job = await repo.claim(db, settings, now)
            report = None if job else await repo.take_report(db, now)
            await db.commit()
    if job:
        await _deliver(bot, settings, job, now)
    elif report:
        await _report(bot, settings, *report, now)
    return bool(job or report)


async def _deliver(bot, settings, job, now):
    ids, retry_at, more = [], None, False
    try:
        ids, expected, has_more = await _send(bot, settings, job)
        if len(ids) != expected or len(set(ids)) != expected or any(i <= 0 for i in ids):
            status = "unknown"
        else:
            more = has_more
            status = "pending" if more else "sent"
    except TelegramRetryAfter as error:
        status = "pending" if job.attempts < 4 else "failed"
        retry_at = repo.after(now, max(1, error.retry_after))
    except TelegramForbiddenError as error:
        status = "blocked" if "blocked by the user" in error.message.lower() else "failed"
    except (TelegramBadRequest, TelegramNotFound):
        status = "failed"
    except (TelegramAPIError, TimeoutError):
        status = "unknown"

    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        if status == "pending" and await repo.one(db, """SELECT 1 FROM campaign_runs
                WHERE campaign_id=? AND stopped_at IS NOT NULL""", (job.campaign_id,)):
            status = "cancelled"
        await repo.record(db, job, status, ids, retry_at, more)
        await db.commit()


async def work(bot: Bot, settings: Settings, lock: asyncio.Lock, *, ready: asyncio.Event | None = None) -> None:
    async with connect(settings.database_path) as db:
        await repo.recover(db)
    while True:
        if ready is not None:
            await ready.wait()
        await process_one(bot, settings, timestamp(datetime.now(timezone.utc)), lock)
        await asyncio.sleep(1)
