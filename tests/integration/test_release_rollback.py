"""Учебный откат 011 к 010 на синтетических данных без подключения к Telegram."""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from app.database import migrate
from app.services.backup import backup, restore


@pytest.mark.asyncio
async def test_upgrade_then_rollback_before_polling(tmp_path, monkeypatch):
    prior = tmp_path / "v10"
    prior.mkdir()
    for file in sorted(migrate.MIGRATIONS_DIR.glob("*.sql")):
        if int(file.name[:3]) <= 10:
            (prior / file.name).write_bytes(file.read_bytes())
    db = tmp_path / "temporary.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "MIGRATIONS_DIR", prior)
        await migrate.migrate(db)
    with closing(sqlite3.connect(db, isolation_level=None)) as connection:
        connection.execute("INSERT INTO processed_updates VALUES(42,'now')")
        connection.execute("""INSERT INTO submissions(id,type,status,created_at,updated_at)
                              VALUES(41,'news','sent','now','now')""")
    snap = backup(db, tmp_path / "copies", datetime.now(timezone.utc))
    await migrate.migrate(db)
    with closing(sqlite3.connect(db, isolation_level=None)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (11,)
        connection.execute("INSERT INTO processed_updates VALUES(43,'after-upgrade')")
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "MIGRATIONS_DIR", prior)
        with pytest.raises(ValueError, match="Версия"):
            await migrate.migrate(db)
        isolated = restore(snap, tmp_path / "rollback")
        await migrate.migrate(isolated)
    with closing(sqlite3.connect(isolated)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (10,)
        assert connection.execute("SELECT update_id FROM processed_updates").fetchall() == [(42,)]
        assert connection.execute("SELECT id,status FROM submissions").fetchall() == [(41, "sent")]
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT count(*) FROM processed_updates").fetchone() == (2,)
