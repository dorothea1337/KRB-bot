"""Deliver queued submissions through the Telegram Bot API."""

import asyncio
import logging
import re
from random import uniform
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter,
)
from aiogram.types import ReplyParameters

from app.config import Settings
from app.database import queue
from app.services.intake import timestamp

logger = logging.getLogger(__name__)


def _now() -> str:
    return timestamp(datetime.now(timezone.utc))


async def _source_lines(settings: Settings, submission_id: int) -> str:
    lines = []
    remaining = 1800
    sources = await queue.forward_sources(settings, submission_id)
    for kind, name, username, post_id in dict.fromkeys(sources):
        label = " ".join((name or "").split())[:160] or (f"@{username}" if username else "Источник скрыт")
        line = f"Источник: {label}"
        if kind == "channel" and post_id and username and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
            line += f" — https://t.me/{username}/{post_id}"
        line += "\n"
        if len(line) > remaining:
            lines.append("Другие источники сохранены в заявке.\n")
            break
        remaining -= len(line)
        lines.append(line)
    return "".join(lines)


async def _header(job: queue.Submission, settings: Settings) -> str:
    title = "📰 Новость" if job.kind == "news" else "💡 Инфоповод"
    submitted = datetime.fromisoformat(job.submitted_at).astimezone(settings.timezone)
    author = job.author_name or "—"
    if job.author_username:
        author += f" (@{job.author_username})"
    sources = await _source_lines(settings, job.id)
    return (
        f"{title} · {job.display_number}\n"
        f"Получено: {submitted:%d.%m.%Y %H:%M} {submitted:%Z}\n"
        f"Автор: {author}\n{sources}Сообщений: {job.item_count}\nТекст и вложения ниже."
    )


async def _send(
    bot: Bot, settings: Settings, job: queue.Submission, op: queue.Operation, header: int | None
) -> list[int]:
    target = {"chat_id": job.chat_id, "message_thread_id": job.thread_id}
    if op.kind == "header":
        return [(await bot.send_message(**target, text=await _header(job, settings), parse_mode=None)).message_id]
    if op.kind == "single":
        _, source_chat, source_id = op.items[0]
        message = await bot.copy_message(
            **target, from_chat_id=source_chat, message_id=source_id,
            reply_parameters=ReplyParameters(message_id=header),
        )
        return [message.message_id]
    source_chat = op.items[0][1]
    result = await bot.copy_messages(
        **target, from_chat_id=source_chat, message_ids=[item[2] for item in op.items],
    )
    return [message.message_id for message in result]


async def _notify(bot: Bot, job: queue.Submission, text: str) -> None:
    try:
        await bot.send_message(job.user_id, f"Материал № {job.display_number} {text}")
    except (TelegramAPIError, TimeoutError) as error:
        logger.warning("delivery_notification_failed submission_id=%s %s", job.id, type(error).__name__)


async def deliver(bot: Bot, settings: Settings, job: queue.Submission) -> None:
    header = job.header_id
    while (op := await queue.begin_operation(settings, job.id, _now())) is not None:
        failure = None
        retry_at = None
        ids = []
        if op.kind != "header" and (
            header is None or not op.items or len({item[1] for item in op.items}) != 1
        ):
            failure = ("failed", "failed", "invalid_operation")
        else:
            try:
                ids = await _send(bot, settings, job, op, header)
            except TelegramRetryAfter as error:
                if op.attempts < 5:
                    delay = timedelta(seconds=max(0, error.retry_after) + uniform(0, 1))
                    retry_at = timestamp(datetime.fromisoformat(_now()) + delay)
                    failure = ("pending", "pending", type(error).__name__)
                else:
                    failure = ("failed", "failed", type(error).__name__)
            except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as error:
                failure = ("failed", "failed", type(error).__name__)
            except (TelegramAPIError, TimeoutError) as error:
                failure = ("ambiguous", "needs_review", type(error).__name__)
            else:
                expected = 1 if op.kind == "header" else len(op.items)
                if len(ids) != expected or len(set(ids)) != expected or any(value <= 0 for value in ids):
                    failure = ("ambiguous", "needs_review", "incomplete_response")

        await queue.record_result(settings, job, op, _now(), ids, failure=failure, retry_at=retry_at)
        if retry_at is not None:
            logger.info("delivery_deferred submission_id=%s op_id=%s", job.id, op.id)
            return
        if failure:
            logger.warning("delivery_failed submission_id=%s code=%s", job.id, failure[2])
            await _notify(bot, job, "сохранён, но ещё не полностью передан редакции.")
            return
        if op.kind == "header":
            header = ids[0]

    if await queue.finish(settings, job.id, _now()):
        await _notify(bot, job, "передан редакции. Спасибо!")


async def work(bot: Bot, settings: Settings, intake_lock: asyncio.Lock, *, ready: asyncio.Event | None = None) -> None:
    await queue.recover(settings, _now())
    while True:
        if ready is not None:
            await ready.wait()
        async with intake_lock:
            job = await queue.claim(settings, _now())
        if job is None:
            await asyncio.sleep(0.5)
            continue
        await deliver(bot, settings, job)
