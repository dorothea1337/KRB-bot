"""Command-line entry point for the bot."""

import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError

from app.config import ConfigError, Settings, load_settings
from app.database.migrate import migrate
from app.database.permissions import prepare_backups, process_lock
from app.handlers.admin import create_admin_router
from app.handlers.start import create_start_router
from app.polling import poll
from app.services.availability import TelegramAvailability
from app.services.contact_notifications import notify_contacts
from app.services.delivery import work
from app.services.mailings import work as deliver_campaigns


def create_dispatcher(settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(create_start_router(settings.admin_ids))
    dispatcher.include_router(create_admin_router(settings))
    return dispatcher


async def initialize_storage(settings: Settings) -> None:
    await migrate(settings.database_path)
    prepare_backups(settings.database_path, settings.backup_dir)


async def run_bot(settings: Settings) -> None:
    await initialize_storage(settings)
    async with Bot(settings.bot_token) as bot:
        availability = TelegramAvailability()
        bot.session.middleware(availability)
        loop = asyncio.get_running_loop()
        intake_lock = asyncio.Lock()
        dispatcher = create_dispatcher(settings)
        tasks = (
            asyncio.create_task(poll(bot, dispatcher, settings, intake_lock)),
            asyncio.create_task(work(bot, settings, intake_lock, ready=availability.ready)),
            asyncio.create_task(notify_contacts(bot, settings, ready=availability.ready)),
        )
        if settings.delivery_enabled:
            tasks += (asyncio.create_task(deliver_campaigns(bot, settings, intake_lock, ready=availability.ready)),)
        shutdown = loop.create_future()
        loop.add_signal_handler(signal.SIGTERM, lambda: shutdown.done() or shutdown.set_result(None))
        try:
            finished, _ = await asyncio.wait((*tasks, shutdown), return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task in finished:
                    task.result()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            shutdown.cancel()
            await dispatcher.emit_shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="КРБ бот")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check-config", action="store_true", help="проверить настройки")
    actions.add_argument("--init-db", action="store_true", help="применить миграции SQLite")
    parser.add_argument("--production", action="store_true", help="проверить настройки рабочего запуска")
    args = parser.parse_args()

    try:
        settings = load_settings(production=args.production or not (args.check_config or args.init_db))
    except ConfigError as error:
        print(f"Ошибка конфигурации — {error}", file=sys.stderr)
        return 1

    os.umask(0o077)
    if args.init_db:
        try:
            asyncio.run(initialize_storage(settings))
        except (OSError, sqlite3.Error, ValueError) as error:
            print(f"Ошибка подготовки SQLite ({type(error).__name__}).", file=sys.stderr)
            return 1
        print("База SQLite подготовлена.")
    elif args.check_config:
        print("Конфигурация проверена.")
    else:
        logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
        try:
            bot_id = int(settings.bot_token.split(":", 1)[0])
            with process_lock(settings.database_path, bot_id):
                asyncio.run(run_bot(settings))
        except BlockingIOError:
            print("База или бот уже заняты другим процессом.", file=sys.stderr)
            return 1
        except (OSError, sqlite3.Error, ValueError, TelegramAPIError) as error:
            print(f"Ошибка запуска или приёма ({type(error).__name__}).", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
