import sqlite3
from pathlib import Path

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
        assert await db.execute_fetchall("PRAGMA user_version") == [(11,)]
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


@pytest.mark.asyncio
async def test_upgrade_contact_controls(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    old = tmp_path / "old"
    old.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:4]:
        (old / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "previous.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", old)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(1,'now','now')")
        await db.execute("INSERT INTO contacts(user_id,updated_at) VALUES(1,'now')")
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT user_id,withdrawal_token FROM contacts") == [(1, None)]
        assert await db.execute_fetchall("SELECT redacted FROM contact_notifications") == []


@pytest.mark.asyncio
async def test_upgrade_campaign_editor(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    previous = tmp_path / "previous"
    previous.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:5]:
        (previous / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "v5.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", previous)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO processed_updates VALUES(1,'now')")
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT update_id FROM processed_updates") == [(1,)]
        await db.execute("INSERT INTO campaigns(editor_id,state,updated_at) VALUES(1,'compose','now')")
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("INSERT INTO campaigns(editor_id,state,updated_at) VALUES(1,'compose','now')")


@pytest.mark.asyncio
async def test_upgrade_campaign_documents(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    previous = tmp_path / "previous"
    previous.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:6]:
        (previous / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "v6.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", previous)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO campaigns(editor_id,state,updated_at) VALUES(1,'compose','now')")
        await db.execute("INSERT INTO campaign_items VALUES(1,1,5,'photo','pic')")
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT file_id FROM campaign_items") == [("pic",)]
        await db.execute("INSERT INTO campaign_documents VALUES(1,1,6,'pdf','test.pdf')")
        assert await db.execute_fetchall("PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_upgrade_does_not_queue_old_tests(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    previous = tmp_path / "previous"
    previous.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:7]:
        (previous / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "v7.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", previous)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO campaigns(editor_id,state,updated_at) VALUES(1,'tested','now')")
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT state FROM campaigns") == [("tested",)]
        assert not await db.execute_fetchall("SELECT * FROM campaign_runs")
        assert not await db.execute_fetchall("SELECT * FROM campaign_recipients")


@pytest.mark.asyncio
async def test_upgrade_audience_leaves_existing_users_and_runs_intact(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    previous = tmp_path / "previous"
    previous.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:8]:
        (previous / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "v8.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", previous)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(1,'now','now')")
    await migrate(path)
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT telegram_id FROM users") == [(1,)]
        assert not await db.execute_fetchall("SELECT * FROM campaign_audience")
        assert not await db.execute_fetchall("SELECT * FROM campaign_recipients")


@pytest.mark.asyncio
async def test_upgrade_preserves_blocked_without_replaying_events(tmp_path, monkeypatch):
    from app.database.migrate import MIGRATIONS_DIR

    previous = tmp_path / "previous"
    previous.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob("*.sql"))[:9]:
        (previous / file.name).write_bytes(file.read_bytes())
    path = tmp_path / "v9.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("app.database.migrate.MIGRATIONS_DIR", previous)
        await migrate(path)
    async with connect(path) as db:
        await db.execute("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(1,'now','now')")
        await db.execute("INSERT INTO campaign_audience VALUES(1,1)")
    await migrate(path)
    await migrate(path)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT blocked FROM campaign_audience") == [(1,)]
        assert not await db.execute_fetchall("SELECT * FROM contact_availability")


@pytest.mark.asyncio
async def test_storage_modes_and_reopen(tmp_path):
    from stat import S_IMODE
    from types import SimpleNamespace
    from app.main import initialize_storage

    data = tmp_path / "data"
    path = data / "test.sqlite3"
    backups = data / "backups"
    settings = SimpleNamespace(database_path=path, backup_dir=backups)
    await initialize_storage(settings)
    assert S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    data.chmod(0o755)
    backups.chmod(0o755)
    copy = backups / "sample.sqlite3"
    copy.write_bytes(b"test")
    copy.chmod(0o644)
    await initialize_storage(settings)
    assert all(S_IMODE(d.stat().st_mode) == 0o700 for d in (data, backups))
    async with connect(path) as db:
        await db.execute("INSERT INTO processed_updates VALUES(1,'now')")
        for f in (path, copy, Path(str(path)+"-wal"), Path(str(path)+"-shm")):
            assert S_IMODE(f.stat().st_mode) == 0o600
    assert copy.read_bytes() == b"test"


@pytest.mark.asyncio
async def test_storage_does_not_change_shared_parent_or_follow_links(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    await migrate(shared / "test.sqlite3")
    assert shared.stat().st_mode & 0o777 == 0o755
    target = tmp_path / "target"
    target.touch(mode=0o644)
    target.chmod(0o644)
    link = shared / "link.sqlite3"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        await migrate(link)
    assert target.stat().st_mode & 0o777 == 0o644


@pytest.mark.asyncio
async def test_independent_numbers_after_upgrade(tmp_path):
    from aiogram.types import User
    from app.database.drafts import create_draft
    from app.database.migrate import MIGRATIONS_DIR

    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as old:
        for script in sorted(MIGRATIONS_DIR.glob("0*.sql")):
            if int(script.name[:3]) <= 10:
                old.executescript(script.read_text())
        old.execute("PRAGMA user_version=10")
        old.execute("""INSERT INTO submissions(id,type,status,created_at,updated_at)
                       VALUES(42,'news','sent','now','now')""")
    old.close()
    await migrate(path)
    user = User(id=123, first_name="Тест", is_bot=False)
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT display_number FROM submissions") == [("KRB-0042",)]
        for kind, expected in zip(("news", "info", "news", "info"),
                                  ("KRB-Н-0001", "KRB-И-0001", "KRB-Н-0002", "KRB-И-0002"), strict=True):
            key, number = await create_draft(db, user, kind, "2026-12-26T00:00:00Z")
            assert number == expected
            await db.execute("UPDATE submissions SET status='cancelled' WHERE id=?", (key,))
