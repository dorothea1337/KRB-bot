import sqlite3

import pytest

from app.database.connection import connect
from app.database.migrate import migrate


@pytest.mark.asyncio
async def test_migrate_new_database_and_reopen(tmp_path):
    path = tmp_path / "data" / "krb.sqlite3"
    await migrate(path)
    async with connect(path) as db:
        await db.execute(
            "INSERT INTO users (telegram_id, created_at, updated_at) VALUES (?, ?, ?)",
            (1, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )

    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("PRAGMA user_version") == [(2,)]
        assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
        assert await db.execute_fetchall("PRAGMA synchronous") == [(2,)]
        assert await db.execute_fetchall("SELECT telegram_id FROM users") == [(1,)]
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await db.execute(
                "INSERT INTO submissions (user_id, type, created_at, updated_at) "
                "VALUES (99, 'news', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )


@pytest.mark.asyncio
async def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_initial.sql").write_text(
        "CREATE TABLE example (id INTEGER);\nINSERT INTO missing VALUES (1);\n"
    )
    monkeypatch.setattr("app.database.migrate.MIGRATIONS_DIR", migrations)
    path = tmp_path / "failed.sqlite3"

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await migrate(path)

    async with connect(path) as db:
        assert await db.execute_fetchall("PRAGMA user_version") == [(0,)]
        assert await db.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ) == []
