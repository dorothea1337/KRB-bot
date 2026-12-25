import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.database.migrate import migrate
from app.services import backup

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_wal_snapshot_and_retention(tmp_path):
    source = tmp_path / "source.sqlite3"
    await migrate(source)
    folder = tmp_path / "backups"
    with closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO processed_updates VALUES(1,'now')")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO processed_updates VALUES(2,'now')")
        snap = backup.backup(source, folder, NOW)
        db.rollback()
    assert snap.stat().st_mode & 0o777 == 0o600
    assert folder.stat().st_mode & 0o777 == 0o700
    restored = backup.restore(snap, tmp_path / "isolated")
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("SELECT update_id FROM processed_updates").fetchall() == [(1,)]
    with pytest.raises(FileExistsError):
        backup.restore(snap, restored.parent)
    other = folder / "other.sqlite3"
    other.write_bytes(b"keep")
    for day in range(1, 41):
        backup.backup(source, folder, NOW + timedelta(days=day))
    latest = backup.backup(source, folder, NOW + timedelta(days=40, minutes=1))
    files = sorted(folder.glob("krb-*.sqlite3"))
    assert len(files) == 11 and latest == files[-1]
    dates = [datetime.strptime(f.name, backup.FORMAT).date() for f in files]
    assert len({d.isocalendar()[:2] for d in dates[:4]}) == 4
    assert dates[4:] == [(NOW + timedelta(days=i)).date() for i in range(34, 41)]
    assert other.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_failure_retains_backups(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    await migrate(source)
    folder = tmp_path / "backups"
    previous = backup.backup(source, folder, NOW)
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError):
        backup.backup(source, folder, NOW + timedelta(days=1))
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"synthetic broken database")
    with pytest.raises(sqlite3.DatabaseError):
        backup.restore(bad, tmp_path / "isolated")
    assert not (tmp_path / "isolated/restored.sqlite3").exists()
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(OSError):
        backup.backup(source, folder, NOW + timedelta(days=2))
    assert list(folder.iterdir()) == [previous]
