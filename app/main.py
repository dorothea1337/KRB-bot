"""Command-line entry point for the bot."""

import argparse
import asyncio
import sqlite3
import sys

from aiogram import Dispatcher

from app.config import ConfigError, Settings, load_settings
from app.database.migrate import migrate
from app.handlers.admin import create_admin_router
from app.handlers.start import create_start_router


def create_dispatcher(settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(create_start_router(settings.admin_ids))
    dispatcher.include_router(create_admin_router(settings.admin_ids))
    return dispatcher


def main() -> int:
    parser = argparse.ArgumentParser(description="КРБ бот")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--check-config", action="store_true", help="проверить настройки")
    actions.add_argument("--init-db", action="store_true", help="применить миграции SQLite")
    parser.add_argument("--production", action="store_true", help="проверить настройки рабочего запуска")
    args = parser.parse_args()

    try:
        settings = load_settings(production=args.production)
    except ConfigError as error:
        print(f"Ошибка конфигурации — {error}", file=sys.stderr)
        return 1

    if args.init_db:
        try:
            asyncio.run(migrate(settings.database_path))
        except (OSError, sqlite3.Error, ValueError) as error:
            print(f"Ошибка подготовки SQLite ({type(error).__name__}).", file=sys.stderr)
            return 1
        print("База SQLite подготовлена.")
    else:
        print("Конфигурация проверена.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
