"""Разовое уведомление после исчерпания лимита запусков systemd."""

import asyncio
import logging
import os

from aiogram import Bot

logger = logging.getLogger(__name__)
NOTICE = (
    "🔴 Бот остановлен. Исчерпан лимит запусков за 5 минут. "
    "Проверьте журнал krb-bot.service на сервере."
)


BACKUP_NOTICE = (
    "🔴 Не удалось создать или обслужить резервную копию КРБ. "
    "Проверьте журнал krb-backup.service, свободное место и дату последней исправной копии."
)


async def notify(bot: Bot, admins: set[int], message: str = NOTICE) -> int:
    async def send(uid: int) -> bool:
        try:
            await bot.send_message(uid, message, request_timeout=15)
            return True
        except Exception as error:
            # Ответ Telegram и URL запроса могут содержать приватные данные.
            logger.error("alert_failed %s", type(error).__name__)
            return False

    results = await asyncio.gather(*(send(uid) for uid in sorted(admins)))
    logger.info("alerts_sent=%d total=%d", sum(results), len(results))
    return 0 if all(results) else 1


async def run(*, backup: bool = False) -> int:
    if backup:
        return await send_notice(BACKUP_NOTICE)
    return await send_notice(NOTICE)


async def send_notice(message: str) -> int:
    # Ошибка других настроек основного приложения не должна мешать оповещению.
    admins = {int(value) for value in os.environ["ADMIN_IDS"].split(",")}
    if not admins or min(admins) <= 0:
        raise ValueError("ADMIN_IDS")
    async with Bot(os.environ["BOT_TOKEN"].strip()) as bot:
        return await notify(bot, admins, message)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        return asyncio.run(run(backup=os.environ.get("KRB_ALERT_SOURCE") == "backup"))
    except Exception as error:
        logger.error("alert_start_failed %s", type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
