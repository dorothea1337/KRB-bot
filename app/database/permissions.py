"""Restrict bot-owned SQLite files before opening them."""

import fcntl
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path


def _private_file(path: Path, *, create: bool = False) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Ожидается отдельный обычный файл базы данных")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def prepare_database(path: Path) -> None:
    directory = path.parent
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("Путь к базе не должен быть символической ссылкой")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Never chmod an arbitrary existing parent such as the working directory or /tmp.
    if directory.name == "data":
        directory.chmod(0o700)
    _private_file(path, create=True)
    for suffix in ("-wal", "-shm", "-journal"):
        _private_file(path.with_name(path.name + suffix))


def prepare_backups(database: Path, backups: Path) -> None:
    # Only the dedicated backup directory inside this bot's data tree.
    if backups != database.parent / "backups" or database.parent.name != "data":
        return
    if backups.is_symlink():
        raise ValueError("Каталог резервных копий не должен быть ссылкой")
    backups.mkdir(mode=0o700, exist_ok=True)
    backups.chmod(0o700)
    for path in backups.iterdir():
        if path.suffix in {".sqlite3", ".sqlite", ".db", ".bak", ".backup"}:
            _private_file(path)


@contextmanager
def process_lock(database: Path, bot_id: int) -> Iterator[None]:
    """Блокировки ядра освобождаются и при аварийном завершении процесса."""
    directory = database.parent
    if directory.is_symlink():
        raise ValueError("Недопустимый каталог базы")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = (database.with_name(database.name + ".lock"), Path(tempfile.gettempdir()) / f"krb-{os.getuid()}-{bot_id}.lock")
    with ExitStack() as stack:
        for path in paths:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Недопустимый файл блокировки")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
