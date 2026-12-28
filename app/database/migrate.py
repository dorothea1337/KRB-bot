"""Apply the bundled SQL migrations in version order."""

from collections.abc import Iterator
from pathlib import Path
from sqlite3 import complete_statement

from app.database.connection import connect
from app.database.permissions import prepare_database

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


def _statements(sql: str) -> Iterator[str]:
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if complete_statement(statement):
            yield statement
            statement = ""
    if statement.strip():
        raise ValueError("Незавершённая SQL-команда в миграции")


async def migrate(path: Path) -> None:
    migrations = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
    versions = [int(file.name[:3]) for file in migrations]
    if not versions or versions != list(range(1, len(versions) + 1)):
        raise ValueError("Миграции SQLite должны быть пронумерованы подряд, начиная с 001")

    prepare_database(path)
    async with connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute("PRAGMA user_version") as cursor:
                (current_version,) = await cursor.fetchone()
            if current_version < 0 or current_version > versions[-1]:
                raise ValueError("Версия схемы SQLite не поддерживается")
            for version, file in zip(versions, migrations, strict=True):
                if version <= current_version:
                    continue
                for statement in _statements(file.read_text(encoding="utf-8")):
                    await db.execute(statement)
                await db.execute(f"PRAGMA user_version = {version}")
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
