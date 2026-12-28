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
    # Existing private users from before automatic audience enrollment.
    async with connect(settings.database_path) as db:
        await db.executemany("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(?,?,?)",
                             [(uid, NOW.isoformat(), NOW.isoformat()) for uid in [20, 21, 31]])
        await db.execute("INSERT INTO campaign_audience(user_id) SELECT telegram_id FROM users")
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
    article = "Проверка https://example.test/news"
    await act(settings, 3, text=article, entities=[{"type": "url", "offset": 9, "length": len(article) - 9}])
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
        assert await db.execute_fetchall("SELECT text_content FROM submission_items") == [(article,)]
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
@pytest.mark.parametrize("error_type,expected", [(TelegramBadRequest, "failed"), (TelegramNetworkError, "needs_review"),
                                                 (TimeoutError, "needs_review")])
async def test_delivery_failure_keeps_confirmed_header(settings, error_type, expected):
    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Новость")
    await act(settings, 3, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = TimeoutError() if error_type is TimeoutError else error_type(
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


@pytest.mark.asyncio
async def test_submission_rate_across_types_and_restart(settings):
    for i in range(6):
        await act(settings, 3*i+1, button="draft:info" if i % 2 else "draft:news")
        await act(settings, 3*i+2, text="Сохранить")
        response = await act(settings, 3*i+3, text="Отправить")
        if i < 5:
            assert "принят в обработку" in response.text
    assert "через 10 мин" in response.text and "Черновик сохранён" in response.text
    assert "ожидает" in (await act(settings, 19, button="draft:submit:1")).text
    await migrate(settings.database_path)
    await act(settings, 20, user_id=31, button="draft:news")
    await act(settings, 21, user_id=31, text="Другой автор")
    assert "принят в обработку" in (await act(settings, 22, user_id=31, text="/submit")).text
    boundary = NOW + timedelta(minutes=10)
    retry = await act(settings, 23, button="draft:submit:6", now=boundary-timedelta(microseconds=1))
    assert "через 1 с" in retry.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions WHERE id=6") == [("draft",)]
        assert await db.execute_fetchall("SELECT text_content FROM submission_items WHERE submission_id=6") == [("Сохранить",)]
        assert not await db.execute_fetchall("SELECT 1 FROM delivery_ops WHERE submission_id=6")
    assert "принят в обработку" in (await act(settings, 24, text="/submit", now=boundary)).text


@pytest.mark.asyncio
async def test_rolling_day_limit_uses_later_deadline(settings):
    from dataclasses import replace
    settings = replace(settings, max_submissions_per_10_min=2, max_submissions_per_day=2)
    for i in range(3):
        await act(settings, 3*i+1, button="draft:news")
        await act(settings, 3*i+2, text="Данные")
        result = await act(settings, 3*i+3, text="/submit")
    assert "через 24 ч" in result.text
    boundary = NOW + timedelta(hours=24)
    assert "через 1 мин" in (await act(settings, 10, text="/submit", now=boundary-timedelta(minutes=1))).text
    assert "принят в обработку" in (await act(settings, 11, text="/submit", now=boundary)).text


@pytest.mark.asyncio
async def test_outage_holds_next_submission_until_poll_recovers(settings):
    import asyncio
    from aiogram import Bot
    from aiogram.methods import GetUpdates, SendMessage
    from app.services.availability import TelegramAvailability
    from app.services.delivery import work

    for idx, uid in enumerate((20, 21), 1):
        await act(settings, idx * 3, user_id=uid, button="draft:news")
        await act(settings, idx * 3 + 1, user_id=uid, text="Проверка")
        await act(settings, idx * 3 + 2, user_id=uid, button=f"draft:submit:{idx}")

    gate = TelegramAvailability()
    first_done = asyncio.Event()
    second_done = asyncio.Event()
    headers = []

    async def api(bot, method, **kwargs):
        if isinstance(method, GetUpdates):
            return []
        if isinstance(method, SendMessage):
            if method.chat_id == settings.storage_chat_id:
                headers.append(method.text.splitlines()[0])
                if len(headers) == 1:
                    raise TelegramNetworkError(method=method, message="offline")
            elif method.chat_id == 20:
                first_done.set()
            elif method.chat_id == 21:
                second_done.set()
        return SimpleNamespace(message_id=100)

    async with Bot(settings.bot_token) as bot:
        bot.session.make_request = api
        bot.session.middleware(gate)
        worker = asyncio.create_task(work(bot, settings, asyncio.Lock(), ready=gate.ready))
        try:
            await asyncio.wait_for(first_done.wait(), 5)
            assert not gate.ready.is_set()
            async with connect(settings.database_path) as db:
                assert await db.execute_fetchall("SELECT status FROM submissions ORDER BY id") == [
                    ("needs_review",), ("pending",)]
            await bot.get_updates()
            await asyncio.wait_for(second_done.wait(), 5)
            assert headers == ["📰 Новость · KRB-Н-0001", "📰 Новость · KRB-Н-0002"]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_restore_interrupted_copy(settings, tmp_path):
    from dataclasses import replace
    from app.services.backup import backup, restore

    await act(settings, 1, button="draft:news")
    await act(settings, 2, text="Проверка восстановления")
    await act(settings, 3, button="draft:submit:1")
    now = timestamp(NOW)
    job = await queue.claim(settings, now)
    header = await queue.begin_operation(settings, job.id, now)
    await queue.record_result(settings, job, header, now, [100])
    await queue.begin_operation(settings, job.id, now)
    snapshot = backup(settings.database_path, tmp_path / "backups", NOW)
    recovered = replace(settings, database_path=restore(snapshot, tmp_path / "isolated"))
    await queue.recover(recovered, now)
    assert await queue.claim(recovered, now) is None
    async with connect(recovered.database_path) as db:
        assert await db.execute_fetchall("SELECT status,header_message_id FROM submissions") == [
            ("needs_review", 100)]
        assert await db.execute_fetchall("SELECT text_content FROM submission_items") == [
            ("Проверка восстановления",)]
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions") == [("sending",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"location": {"latitude": 1.0, "longitude": 2.0}},
    {"text": "Материал с защитой", "has_protected_content": True},
])
async def test_rejected_input_keeps_draft_empty(settings, payload):
    await act(settings, 1, button="draft:info")
    reply = await act(settings, 2, **payload)
    assert "нельзя принять" in reply.text
    assert "хотя бы одно" in (await act(settings, 3, button="draft:submit:1")).text
    assert await queue.claim(settings, timestamp(NOW)) is None
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT count(*) FROM submission_items") == [(0,)]


@pytest.mark.asyncio
async def test_mixed_info_topic_order(settings):
    await act(settings, 1, button="draft:info")
    await act(settings, 2, text="Тестовый инфоповод")
    await act(settings, 3, photo=[PhotoSize(file_id="photo", file_unique_id="p", width=10, height=10)])
    await act(settings, 4, document=dict(file_id="pdf", file_unique_id="d", file_name="test.pdf",
                                         mime_type="application/pdf"))
    await act(settings, 5, video=dict(file_id="video", file_unique_id="v", width=10, height=10, duration=2))
    await act(settings, 6, button="draft:submit:1")
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=100)
    bot.copy_message.side_effect = [SimpleNamespace(message_id=i) for i in range(101, 105)]
    await send_queued(settings, bot)
    assert [call.kwargs["message_id"] for call in bot.copy_message.await_args_list] == [2, 3, 4, 5]
    assert all(call.kwargs["message_thread_id"] == 2 and call.kwargs["reply_parameters"].message_id == 100
               for call in bot.copy_message.await_args_list)
    assert sum("message_thread_id" in call.kwargs for call in bot.send_message.await_args_list) == 1
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall(
            "SELECT content_type,target_message_id FROM submission_items ORDER BY position"
        ) == [("text", 101), ("photo", 102), ("document", 103), ("video", 104)]
        assert await db.execute_fetchall("SELECT status FROM submissions") == [("sent",)]
