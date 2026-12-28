"""Sequential Telegram polling with a durable SQLite checkpoint per update."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import Message, Update

from app.config import Settings
from app.database import campaigns, drafts
from app.services import campaign_editor
from app.database.connection import connect
from app.services.contacts import PREFIX as CONTACT_PREFIX
from app.services.intake import KINDS, command, key_action, persist_update, timestamp

logger = logging.getLogger(__name__)


async def _can_intake(bot: Bot, settings: Settings, update: Update) -> bool:
    if settings.access_mode == "open":
        return True
    query = update.callback_query
    message = query.message if query else update.message
    if not isinstance(message, Message) or message.chat.type != "private":
        return False
    user = query.from_user if query else message.from_user
    if not user:
        return False
    if user.id in settings.admin_ids:
        return True
    if query and query.data not in KINDS and not (query.data or "").startswith(
        ("draft:continue:", "draft:submit:", "draft:confirm:", CONTACT_PREFIX)
    ):
        return True
    if not query and (key_action(message) or command(message)) not in (
        None, "/subscribe", "/unsubscribe", "/ask_unsubscribe", "/skip_contact", "/start", "/menu", "/submit", "/cancel", "/bank", *KINDS,
    ):
        return True
    return await _is_member(bot, settings.membership_chat_id, user.id)


async def _is_member(bot: Bot, chat_id: int | None, user_id: int) -> bool:
    if chat_id is None:
        return False
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
    except (TelegramAPIError, TimeoutError) as error:
        logger.warning("membership_check_failed %s", type(error).__name__)
        return False
    return member.status in {"creator", "administrator", "member"} or (
        member.status == "restricted" and member.is_member
    )


async def _bank_member(bot: Bot, settings: Settings, update: Update) -> bool:
    query = update.callback_query
    message = query.message if query else update.message
    if not isinstance(message, Message) or message.chat.type != "private":
        return False
    user = query.from_user if query else message.from_user
    if user is None:
        return False
    if query:
        if not (query.data or "").startswith(("draft:confirm:", "draft:submit:", CONTACT_PREFIX, campaign_editor.PREFIX, "run:")):
            return False
    elif message.text not in campaign_editor.KEYS and not message.contact and (key_action(message) or command(message)) not in (
        "/start", "/menu", "/bank", "/cancel", "/submit", "/skip_contact",
        "/subscribe", "/unsubscribe", "/ask_unsubscribe", "/campaign", "/preview", "/mailings",
    ):
        async with connect(settings.database_path) as db:
            if not await campaigns.find(db, user.id):
                return False
    return await _is_member(bot, settings.storage_chat_id, user.id)


async def _prune(settings: Settings, now: datetime) -> None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await drafts.cleanup(
            db, timestamp(now - timedelta(days=settings.draft_ttl_days)),
            timestamp(now - timedelta(hours=72)), timestamp(now),
        )
        await db.commit()


async def poll(
    bot: Bot, dispatcher: Dispatcher, settings: Settings, intake_lock: asyncio.Lock | None = None
) -> None:
    intake_lock = intake_lock if intake_lock is not None else asyncio.Lock()
    offset = None
    last_update = asyncio.get_running_loop().time()
    next_cleanup = 0.0
    while True:
        clock = asyncio.get_running_loop().time()
        if clock >= next_cleanup:
            await _prune(settings, datetime.now(timezone.utc))
            next_cleanup = clock + 60 * 60
        if clock - last_update >= 48 * 60 * 60:
            offset = None
        try:
            updates = await bot.get_updates(
                offset=offset, timeout=25, allowed_updates=["message", "callback_query", "my_chat_member"]
            )
        except TelegramRetryAfter as error:
            await asyncio.sleep(error.retry_after)
            continue
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
            logger.warning("poll_retry %s", type(error).__name__)
            await asyncio.sleep(5)
            continue

        for update in updates:
            last_update = asyncio.get_running_loop().time()
            allowed = await _can_intake(bot, settings, update)
            bank_member = await _bank_member(bot, settings, update)
            async with intake_lock:
                fresh, reply = await persist_update(settings, update, allowed=allowed, bank_member=bank_member)
                offset = update.update_id + 1
                query = update.callback_query
                try:
                    if query and (reply is not None or (query.data or "").startswith(
                        ("draft:", CONTACT_PREFIX, campaign_editor.PREFIX, "run:")
                    )):
                        try:
                            await bot.answer_callback_query(query.id)
                        except TelegramAPIError:
                            logger.warning("callback_ack_failed")
                    if not fresh:
                        continue
                    if reply is not None:
                        message = query.message if query else update.message
                        if reply.preview:
                            try:
                                await reply.preview.send(bot, message.chat.id)
                            except TelegramAPIError:
                                logger.warning("campaign_preview_failed")
                                await bot.send_message(
                                    message.chat.id,
                                    "Предпросмотр не отправлен. Черновик сохранён. Повторите /preview "
                                    "или удалите недоступное вложение.",
                                    reply_markup=campaign_editor.recovery_keyboard(reply.keyboard),
                                )
                                continue
                        await bot.send_message(
                            message.chat.id, reply.text, reply_markup=reply.keyboard, parse_mode=reply.parse_mode,
                        )
                    elif not query or not (query.data or "").startswith(("draft:", CONTACT_PREFIX, campaign_editor.PREFIX, "run:")):
                        await dispatcher.feed_update(bot, update)
                except (TelegramAPIError, TimeoutError) as error:
                    logger.warning("intake_reply_failed update_id=%s %s", update.update_id, type(error).__name__)
