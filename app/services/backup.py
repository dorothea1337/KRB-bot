"""Локальные снимки SQLite и восстановление в новый изолированный каталог."""

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.database.migrate import MIGRATIONS_DIR

MOSCOW = ZoneInfo("Europe/Moscow")
FORMAT = "krb-%Y%m%dT%H%M%S%fZ.sqlite3"


def verify(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    latest = max(int(p.name[:3]) for p in MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
    if not 1 <= version <= latest:
        raise ValueError("Неподдерживаемая версия базы")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Нарушена целостность базы")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Нарушены связи базы")
    db.execute("SELECT id FROM submissions LIMIT 1")


def snapshot(source: Path, target: Path) -> None:
    if source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1:
        raise ValueError("Недопустимый источник")
    folder = target.parent
    if folder.is_symlink():
        raise ValueError("Недопустимый каталог")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.stat().st_mode & 0o077:
        raise ValueError("Каталог копий должен быть закрытым (0700)")
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
        if shutil.disk_usage(folder).free < size + 16 * 1024**2:
            raise OSError("Недостаточно места")
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            path = Path(temp) / "snapshot.sqlite3"
            path.touch(mode=0o600)
            with closing(sqlite3.connect(path)) as copy:
                db.backup(copy, pages=128)
                copy.execute("PRAGMA journal_mode=DELETE")
                verify(copy)
            with path.open("rb") as file:
                os.fsync(file.fileno())
            if os.path.lexists(target):
                raise FileExistsError("Копия уже существует")
            path.rename(target)
            fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def rotate(folder: Path) -> None:
    days, weeks = set(), set()
    for path in sorted(folder.glob("krb-*.sqlite3"), reverse=True):
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            continue
        try:
            utc = datetime.strptime(path.name, FORMAT).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if utc.strftime(FORMAT) != path.name:
            continue
        day = utc.astimezone(MOSCOW).date()
        week = day.isocalendar()[:2]
        if day not in days and len(days) < 7:
            days.add(day)
        elif len(days) == 7 and day < min(days) and week not in weeks and len(weeks) < 4:
            weeks.add(week)
        else:
            path.unlink()


def backup(source: Path, folder: Path, now: datetime) -> Path:
    if source.resolve().parent == folder.resolve():
        raise ValueError("Для копий нужен отдельный каталог")
    target = folder / now.astimezone(timezone.utc).strftime(FORMAT)
    snapshot(source, target)
    rotate(folder)
    return target


def restore(source: Path, directory: Path) -> Path:
    directory.mkdir(mode=0o700)
    target = directory / "restored.sqlite3"
    snapshot(source, target)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Резервная копия SQLite")
    parser.add_argument("--restore", nargs=2, type=Path, metavar=("COPY", "NEW_DIRECTORY"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.restore:
            restore(*args.restore)
            print("Восстановлено в новом каталоге. До запуска требуется сверка очередей и согласий.")
        else:
            source = Path(os.environ.get("DATABASE_PATH", "/opt/krb-bot/data/krb.sqlite3"))
            folder = Path(os.environ.get("BACKUP_DIR", "/opt/krb-bot/data/backups"))
            if not str(os.getenv("BACKUP_DIR", "default")).strip():
                raise ValueError("Пустой BACKUP_DIR")
            result = backup(source, folder, datetime.now(timezone.utc))
            print("Проверена копия", result.name)
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"Ошибка копирования или восстановления: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
