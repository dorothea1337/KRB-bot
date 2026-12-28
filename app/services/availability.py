"""Приостановка фоновых очередей при недоступности Telegram."""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.methods import GetUpdates, TelegramMethod

logger = logging.getLogger(__name__)


class TelegramAvailability:
    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.ready.set()

    async def __call__(self, make_request, bot: Bot, method: TelegramMethod):
        try:
            result = await make_request(bot, method)
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            if self.ready.is_set():
                logger.warning("telegram_unavailable")
                self.ready.clear()
            raise
        # Long polling continues even when all delivery workers are paused.
        if isinstance(method, GetUpdates) and not self.ready.is_set():
            self.ready.set()
            logger.info("telegram_available")
        return result
