from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import CopyMessage
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

from app.config import load_settings
from app.database import queue
from app.database.connection import connect
from app.database.migrate import migrate
from app.services.delivery import deliver
from app.services.intake import persist_update, timestamp

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def settings(tmp_path):
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
    })
    await migrate(settings.database_path)
    return settings


async def act(settings, event_id, *, user_id=20, button=None, now=NOW, **content):
    user = User(id=user_id, is_bot=False, first_name="Тест")
    message = Message(
        message_id=event_id, date=NOW, from_user=user, chat=Chat(id=user_id, type="private"), **content,
    )
    if button:
        update = Update(update_id=event_id, callback_query=CallbackQuery(
            id=str(event_id), from_user=user, message=message, chat_instance="test", data=button,
        ))
    else:
        update = Update(update_id=event_id, message=message)
    _, reply = await persist_update(settings, update, allowed=True, now=now)
    return reply


async def send_queued(settings, bot):
    job = await queue.claim(settings, timestamp(NOW + timedelta(seconds=2)))
    assert job is not None
    await deliver(bot, settings, job)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,thread", [("news", 1), ("info", 2)])
async def test_submit_and_deliver_text(settings, kind, thread):
    await act(settings, 1, button=f"draft:{kind}")
    assert "хотя бы одно" in (await act(settings, 2, button="draft:submit:1")).text
    await act(settings, 3, text="Проверка")
    assert "недоступен" in (await act(settings, 4, user_id=21, button="draft:submit:1")).text
    assert "принят в обработку" in (await act(settings, 5, button="draft:submit:1")).text
    assert "ожидает" in (await act(settings, 6, button="draft:submit:1")).text

    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.return_value = SimpleNamespace(message_id=101)
    await send_queued(settings, bot)
    assert bot.send_message.await_args_list[0].kwargs["message_thread_id"] == thread
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == thread
    assert bot.copy_message.await_args.kwargs["reply_parameters"].message_id == 100
    assert bot.copy_message.await_args.kwargs["message_id"] == 3
    assert "передан редакции" in bot.send_message.await_args.args[1]
    assert await queue.claim(settings, timestamp(NOW)) is None
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status, header_message_id FROM submissions") == [("sent", 100)]
        assert await db.execute_fetchall("SELECT target_message_id FROM submission_items") == [(101,)]
        assert await db.execute_fetchall("SELECT count(*) FROM delivery_ops") == [(2,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_album_is_copied_as_one_operation(settings, partial):
    await act(settings, 1, button="draft:info")
    photo = PhotoSize(file_id="photo", file_unique_id="photo-unique", width=10, height=10)
    await act(settings, 2, photo=[photo], media_group_id="album")
    await act(settings, 3, photo=[photo], media_group_id="album")
    prompt = await act(settings, 4, button="draft:submit:1", now=NOW + timedelta(seconds=1))
    assert "Альбом ещё поступает" in prompt.text
    await act(settings, 5, button="draft:submit:1", now=NOW + timedelta(seconds=2))
    await act(settings, 6, button="draft:info", now=NOW + timedelta(seconds=2))
    late = await act(settings, 7, photo=[photo], media_group_id="album", now=NOW + timedelta(seconds=3))
    assert "Поздний элемент не вошёл" in late.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions ORDER BY id") == [
            ("pending",), ("draft",),
        ]
        assert await db.execute_fetchall("SELECT source_message_id FROM submission_items ORDER BY id") == [(2,), (3,)]
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_messages.return_value = [SimpleNamespace(message_id=101)]
    if not partial:
        bot.copy_messages.return_value.append(SimpleNamespace(message_id=102))
    await send_queued(settings, bot)

    bot.copy_message.assert_not_awaited()
    bot.copy_messages.assert_awaited_once_with(
        chat_id=-100123, message_thread_id=2, from_chat_id=20, message_ids=[2, 3],
    )
    async with connect(settings.database_path) as db:
        expected = "needs_review" if partial else "sent"
        assert await db.execute_fetchall("SELECT status FROM submissions WHERE id = 1") == [(expected,)]
        assert await db.execute_fetchall("SELECT target_message_id FROM submission_items") == [(None,), (None,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,expected", [(TelegramBadRequest, "failed"), (TelegramNetworkError, "needs_review")])
async def test_delivery_failure_keeps_confirmed_header(settings, error_type, expected):
    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Новость")
    await act(settings, 3, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = error_type(
        method=CopyMessage(chat_id=-100123, from_chat_id=20, message_id=2), message="test",
    )
    await send_queued(settings, bot)
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status, header_message_id, sent_at FROM submissions") == [
            (expected, 100, None),
        ]
    assert "ещё не полностью" in bot.send_message.await_args.args[1]
    assert await queue.claim(settings, timestamp(NOW)) is None


@pytest.mark.asyncio
async def test_single_document_is_copied_after_the_text(settings):
    await act(settings, 1, button="draft:info")
    await act(settings, 2, text="Инфоповод")
    await act(settings, 3, document={
        "file_id": "document", "file_unique_id": "document-unique", "file_name": "material.pdf",
    }, caption="Описание")
    await act(settings, 4, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = [
        SimpleNamespace(message_id=101), SimpleNamespace(message_id=102),
    ]

    await send_queued(settings, bot)

    assert [call.kwargs["message_id"] for call in bot.copy_message.await_args_list] == [2, 3]
    assert all(call.kwargs["message_thread_id"] == 2 for call in bot.copy_message.await_args_list)
    assert "передан редакции" in bot.send_message.await_args.args[1]
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall(
            "SELECT file_name, text_content, target_message_id FROM submission_items ORDER BY position"
        ) == [(None, "Инфоповод", 101), ("material.pdf", "Описание", 102)]


@pytest.mark.asyncio
async def test_rate_limit_resumes_only_unfinished_operation(settings, monkeypatch):
    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Новость")
    await act(settings, 3, button="draft:submit:1")
    monkeypatch.setattr("app.services.delivery._now", lambda: timestamp(NOW))
    monkeypatch.setattr("app.services.delivery.uniform", lambda low, high: 0.5)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = [
        TelegramRetryAfter(
            method=CopyMessage(chat_id=-100123, from_chat_id=20, message_id=2),
            message="test rate limit", retry_after=10,
        ),
        SimpleNamespace(message_id=101),
    ]
    await send_queued(settings, bot)
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall(
            "SELECT status, attempts FROM delivery_ops ORDER BY position"
        ) == [("sent", 1), ("pending", 1)]
        assert await db.execute_fetchall("SELECT status, next_attempt_at FROM submissions") == [
            ("pending", timestamp(NOW + timedelta(seconds=10.5))),
        ]
    await queue.recover(settings, timestamp(NOW + timedelta(seconds=1)))
    assert await queue.claim(settings, timestamp(NOW + timedelta(seconds=10))) is None
    job = await queue.claim(settings, timestamp(NOW + timedelta(seconds=10.5)))
    await deliver(bot, settings, job)
    assert sum("message_thread_id" in call.kwargs for call in bot.send_message.await_args_list) == 1
    assert bot.copy_message.await_count == 2
    assert "передан редакции" in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["claimed", "header_sent", "copy_started", "copy_sent"])
async def test_restart_respects_operation_checkpoint(settings, checkpoint):
    now = timestamp(NOW)
    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Новость")
    await act(settings, 3, button="draft:submit:1")
    job = await queue.claim(settings, now)
    if checkpoint != "claimed":
        header = await queue.begin_operation(settings, job.id, now)
        await queue.record_result(settings, job, header, now, [100])
    if checkpoint in {"copy_started", "copy_sent"}:
        copy = await queue.begin_operation(settings, job.id, now)
        if checkpoint == "copy_sent":
            await queue.record_result(settings, job, copy, now, [101])

    await queue.recover(settings, now)
    resumed = await queue.claim(settings, now)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.return_value = SimpleNamespace(message_id=101)
    if checkpoint != "copy_started":
        await deliver(bot, settings, resumed)
    else:
        assert resumed is None
    calls_to_thread = sum("message_thread_id" in call.kwargs for call in bot.send_message.await_args_list)
    assert calls_to_thread == (checkpoint == "claimed")
    assert bot.copy_message.await_count == int(checkpoint in {"claimed", "header_sent"})
    async with connect(settings.database_path) as db:
        state = "needs_review" if checkpoint == "copy_started" else "sent"
        assert await db.execute_fetchall("SELECT status, header_message_id FROM submissions") == [(state, 100)]
        state = "ambiguous" if checkpoint == "copy_started" else "sent"
        assert await db.execute_fetchall("SELECT status FROM delivery_ops ORDER BY position") == [
            ("sent",), (state,),
        ]


@pytest.mark.asyncio
async def test_invalid_thread_does_not_fall_back_to_general(settings):
    from aiogram.methods import SendMessage

    await act(settings, 1, button="draft:info")
    await act(settings, 2, text="Инфоповод")
    await act(settings, 3, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.side_effect = [
        TelegramBadRequest(method=SendMessage(chat_id=-100123, text="test"), message="test thread error"),
        SimpleNamespace(message_id=100),
    ]
    await send_queued(settings, bot)
    first, notification = bot.send_message.await_args_list
    assert first.kwargs["message_thread_id"] == 2
    assert notification.args[0] == 20
    bot.copy_message.assert_not_awaited()
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status, sent_at FROM submissions") == [("failed", None)]


@pytest.mark.asyncio
async def test_delivery_preserves_available_forward_sources(settings):
    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Пост канала", forward_origin={
        "type": "channel", "date": NOW, "message_id": 321,
        "chat": {"id": -100333, "type": "channel", "title": "Источник КРБ", "username": "krb_source"},
    })
    await act(settings, 3, text="Пересланное сообщение", forward_origin={
        "type": "hidden_user", "date": NOW, "sender_user_name": "Видимое имя",
    })
    await act(settings, 4, text="Обычный текст")
    await act(settings, 5, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = [SimpleNamespace(message_id=i) for i in range(101, 104)]
    await send_queued(settings, bot)

    header = bot.send_message.await_args_list[0].kwargs["text"]
    assert "Автор: Тест" in header
    assert "Источник: Источник КРБ — https://t.me/krb_source/321" in header
    assert "Источник: Видимое имя\n" in header
    assert header.count("Источник:") == 2
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall(
            """SELECT forward_origin_type, forward_origin_name, forward_origin_username,
                      forward_origin_chat_id, forward_origin_message_id
               FROM submission_items ORDER BY position"""
        ) == [
            ("channel", "Источник КРБ", "krb_source", -100333, 321),
            ("hidden_user", "Видимое имя", None, None, None),
            (None, None, None, None, None),
        ]
