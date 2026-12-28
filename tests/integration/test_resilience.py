"""Изолированная проверка блокировок и нагрузки без Telegram."""

import asyncio
import os
import resource
import subprocess
import sys
import time
from datetime import datetime, timezone
from threading import Barrier
from openpyxl import load_workbook
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import load_settings
from app.database import queue
from app.database.connection import connect
from app.database.migrate import migrate
from app.database.permissions import process_lock
from app.services.delivery import deliver
from app.services.export import build_exports
from app.services.intake import timestamp


def test_process_exclusion_and_crash(tmp_path):
    path = tmp_path / "test.sqlite3"
    uid = os.getpid() + 100000000
    code = """
import sys, time
from pathlib import Path
from app.database.permissions import process_lock
with process_lock(Path(sys.argv[1]), int(sys.argv[2])):
    print('ready', flush=True)
    time.sleep(20)
"""
    with subprocess.Popen([sys.executable, "-c", code, str(path), str(uid)],
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(BlockingIOError), process_lock(path, uid + 1):
                pytest.fail("База занята")
            with pytest.raises(BlockingIOError), process_lock(tmp_path / "other.db", uid):
                pytest.fail("Токен занят")
        finally:
            child.kill()
    with process_lock(path, uid):
        assert child.returncode != 0


@pytest.mark.asyncio
async def test_parallel_exports_and_queue(tmp_path):
    path = tmp_path / "load.sqlite3"
    cfg = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(path),
    })
    await migrate(path)
    now = datetime.now(timezone.utc)
    stamp = timestamp(now)
    size = 1000
    async with connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.executemany("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(?,?,?)",
                             [(i, stamp, stamp) for i in range(1, size + 1)])
        await db.execute("""INSERT INTO submissions(id,user_id,type,created_at,updated_at,series_number)
            SELECT telegram_id,telegram_id,'news',created_at,updated_at,telegram_id FROM users""")
        await db.execute("""INSERT INTO submission_items
            (submission_id,position,source_chat_id,source_message_id,content_type,text_content,created_at)
            SELECT id,1,id,1,'text',?,created_at FROM submissions""", ("Тест " * 50,))
        for i in range(1, size + 1):
            assert await queue.submit(db, cfg, i, i, stamp) == "accepted"
        await db.commit()

    class Telegram:
        calls = 0

        async def send_message(self, *args, **kwargs):
            self.calls += 1
            return SimpleNamespace(message_id=self.calls)

        copy_message = send_message

    bot = Telegram()

    async def drain():
        for _ in range(size):
            job = await queue.claim(cfg, stamp)
            assert job is not None
            await deliver(bot, cfg, job)

    barrier = Barrier(2, timeout=15)

    def write_export(folder):
        barrier.wait()
        files = build_exports(path, folder, "news", True, None, ZoneInfo("Europe/Moscow"), -100123, now.date())
        assert len(files) == 1
        with files[0].open("rb") as stream:
            book = load_workbook(stream, read_only=True)
            try:
                rows = book["Материалы"].iter_rows(min_row=2, values_only=True)
                assert {row[0] for row in rows} == {f"KRB-Н-{i:04d}" for i in range(1, size + 1)}
            finally:
                book.close()

    async def export(index):
        folder = tmp_path / str(index)
        folder.mkdir()
        await asyncio.to_thread(write_export, folder)

    async def receive():
        samples = []
        async with connect(path) as db:
            while not worker.done():
                start = time.monotonic()
                await db.execute("INSERT INTO processed_updates VALUES(?,?)", (len(samples), stamp))
                samples.append(time.monotonic() - start)
                await asyncio.sleep(.05)
        return samples

    start = time.monotonic()
    worker = asyncio.create_task(drain())
    _, _, _, samples = await asyncio.gather(worker, export(1), export(2), receive())
    elapsed = time.monotonic() - start
    async with connect(path) as db:
        assert await db.execute_fetchall("SELECT status,count(*) FROM submissions GROUP BY status") == [("sent", size)]
        assert await db.execute_fetchall("PRAGMA integrity_check") == [("ok",)]
    assert bot.calls == size * 3 and samples
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
    print(f"queue={elapsed:.2f}s peak={rss:.1f}MiB writes={len(samples)} max_write={max(samples):.3f}s")
    assert rss < 1024


def test_main_blocks_second_instance_before_migrations(tmp_path, monkeypatch, capsys):
    from app.main import main

    path = tmp_path / "offline.sqlite3"
    cfg = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(path),
    })
    monkeypatch.setattr(sys, "argv", ["app.main"])
    monkeypatch.setattr("app.main.os.umask", lambda mask: 0o077)
    monkeypatch.setattr("app.main.load_settings", lambda **kwargs: cfg)
    with process_lock(path, os.getpid() + 200000000):
        assert main() == 1
    assert "уже заняты" in capsys.readouterr().err
    assert not path.exists()
