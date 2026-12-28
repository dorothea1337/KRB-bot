from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.config import load_settings
from app.database.connection import connect
from app.database.migrate import migrate
from app.handlers.admin import SUMMARY_CALLBACK
from app.main import create_dispatcher
from app.services.summary import summary_text

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def settings(tmp_path):
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
    })
    await migrate(settings.database_path)
    return settings


@pytest.mark.asyncio
async def test_summary_counts_delivery_by_moscow_day_and_active_statuses(settings):
    async with connect(settings.database_path) as db:
        await db.executemany(
            """INSERT INTO submissions (type, status, created_at, updated_at, sent_at)
               VALUES (?, ?, 'now', 'now', ?)""",
            [
                ("news", "sent", "2026-12-15T21:00:00Z"),
                ("news", "sent", "2026-12-15T20:59:59Z"),
                ("info", "sent", "2026-12-22T11:00:00Z"),
                ("info", "sent", "2026-11-22T20:59:59Z"),
                ("info", "pending", None),
                ("news", "sending", None),
                ("news", "failed", None),
                ("info", "needs_review", None),
                ("info", "draft", None),
                ("news", "cancelled", None),
            ],
        )

    text = await summary_text(settings, NOW)

    assert "Новости: 1 / 2" in text
    assert "Инфоповоды: 1 / 1" in text
    assert all(f"{label}: 1" in text for label in ("В очереди", "В доставке", "С ошибкой", "Требуют проверки"))
    assert text.endswith("22.12.2026 14:00 МСК")


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_refresh_summary_requires_admin_and_has_navigation(settings, admin):
    user = User(id=10 if admin else 20, is_bot=False, first_name="Тест")
    message = Message(message_id=1, date=NOW, chat=Chat(id=user.id, type="private"), from_user=user)
    query = CallbackQuery(
        id="test", from_user=user, message=message, chat_instance="test", data=SUMMARY_CALLBACK,
    )
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        await create_dispatcher(settings).feed_update(bot, Update(update_id=1, callback_query=query))
        methods = [call.args[1] for call in request.await_args_list]

    assert isinstance(methods[0], AnswerCallbackQuery)
    if admin:
        assert isinstance(methods[1], SendMessage)
        assert "Последняя успешная доставка: Пока нет" in methods[1].text
        assert [row[0].text for row in methods[1].reply_markup.inline_keyboard] == ["Проблемные материалы", "Обновить", "Назад"]
    else:
        assert len(methods) == 1
        assert methods[0].show_alert is True


@pytest.mark.asyncio
async def test_problem_pages_show_only_failures_and_keep_operation_details(settings):
    async with connect(settings.database_path) as db:
        await db.executemany(
            """INSERT INTO submissions (id,type,status,created_at,updated_at,last_error_code,
                                         target_chat_id,target_thread_id,header_message_id,author_name)
               VALUES (?, 'news', ?, ?, ?, 'incomplete_response', -100123, 2, 42, 'private author')""",
            [(number, "needs_review" if number <= 9 else "sent", NOW.isoformat(), NOW.isoformat())
             for number in range(1, 11)],
        )
        await db.execute(
            """INSERT INTO delivery_ops (id,submission_id,position,kind,status,attempts,updated_at,error_code)
               VALUES (91,9,1,'album','ambiguous',1,?,'incomplete_response')""",
            (NOW.isoformat(),),
        )
    admin = User(id=10, is_bot=False, first_name="Тест")
    outsider = User(id=20, is_bot=False, first_name="Тест")
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        dispatcher = create_dispatcher(settings)
        for update_id, user, action in (
            (1, admin, "admin:problems:0"),
            (2, admin, "admin:problems:1"),
            (3, admin, "admin:problem:9:0:0"),
            (4, admin, "admin:problem:10:0:0"),
            (5, outsider, "admin:problem:9:0:0"),
        ):
            message = Message(
                message_id=1, date=NOW, chat=Chat(id=user.id, type="private"), from_user=user,
            )
            query = CallbackQuery(id=str(update_id), from_user=user, message=message, chat_instance="test", data=action)
            await dispatcher.feed_update(bot, Update(update_id=update_id, callback_query=query))
        methods = [call.args[1] for call in request.await_args_list]
    first, second, detail, resolved = [method for method in methods if isinstance(method, SendMessage)]
    assert first.reply_markup.inline_keyboard[0][0].callback_data == "admin:problem:9:0:0"
    assert first.reply_markup.inline_keyboard[-2][0].callback_data == "admin:problems:1"
    assert second.reply_markup.inline_keyboard[0][0].callback_data == "admin:problem:1:1:0"
    assert detail.reply_markup.inline_keyboard[0][0].url == "https://t.me/c/123/2/42"
    assert "#91 · Альбом · Результат неизвестен · попыток: 1" in detail.text
    assert "private author" not in detail.text
    assert "больше не находится" in resolved.text
    assert isinstance(methods[-1], AnswerCallbackQuery) and methods[-1].show_alert

    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions WHERE id=9") == [("needs_review",)]
        assert await db.execute_fetchall("SELECT attempts FROM delivery_ops WHERE id=91") == [(1,)]


async def _seed_review(settings):
    async with connect(settings.database_path) as db:
        await db.execute(
            """INSERT INTO submissions (id,type,status,created_at,updated_at,last_error_code,
                                         target_chat_id,target_thread_id,header_message_id)
               VALUES (1,'news','needs_review',?,?,'interrupted',-100123,2,42)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        await db.execute(
            """INSERT INTO submission_items (
                   id,submission_id,position,source_chat_id,source_message_id,content_type,created_at
               ) VALUES (1,1,1,20,45,'text',?)""",
            (NOW.isoformat(),),
        )
        await db.executemany(
            """INSERT INTO delivery_ops (
                   id,submission_id,position,kind,status,attempts,updated_at,returned_message_ids_json
               ) VALUES (?,1,?,?,?,1,?,?)""",
            [(1, 0, "header", "sent", NOW.isoformat(), "[42]"),
             (2, 1, "single", "ambiguous", NOW.isoformat(), "[]")],
        )
        await db.execute("INSERT INTO delivery_op_items (op_id,item_id,position) VALUES (2,1,1)")


@pytest.mark.asyncio
async def test_manual_retry_requires_confirmation_and_preserves_a_delivered_header(settings):
    await _seed_review(settings)
    admin = User(id=10, is_bot=False, first_name="Тест")
    outsider = User(id=20, is_bot=False, first_name="Тест")
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        dispatcher = create_dispatcher(settings)

        async def click(update_id, user, action):
            msg = Message(message_id=1, date=NOW, chat=Chat(id=user.id, type="private"), from_user=user)
            callback = CallbackQuery(
                id=str(update_id), from_user=user, message=msg, chat_instance="test",
                data=f"admin:review:2:1:ambiguous:{action}",
            )
            await dispatcher.feed_update(bot, Update(update_id=update_id, callback_query=callback))

        await click(1, admin, "retry")
        assert "дубль" in request.await_args.args[1].text
        await click(2, outsider, "retry_ok")
        assert request.await_args.args[1].show_alert is True
        async with connect(settings.database_path) as db:
            assert await db.execute_fetchall("SELECT status FROM delivery_ops WHERE id=2") == [("ambiguous",)]
        await click(3, admin, "retry_ok")
        await click(4, admin, "retry_ok")
        assert request.await_args.args[1].show_alert is True

    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status,header_message_id FROM submissions") == [("pending", 42)]
        assert await db.execute_fetchall("SELECT status,attempts FROM delivery_ops ORDER BY id") == [
            ("sent", 1), ("pending", 1),
        ]
        assert await db.execute_fetchall("SELECT admin_id,action,entity_id FROM admin_audit") == [
            (10, "delivery_retry", 2),
        ]


@pytest.mark.asyncio
async def test_manual_confirmation_requires_new_id_then_saves_verified_result(settings):
    from app.services.intake import persist_update

    await _seed_review(settings)
    admin = User(id=10, is_bot=False, first_name="Тест")
    chat = Chat(id=10, type="private")
    await persist_update(settings, Update(update_id=999, message=Message(
        message_id=999, date=NOW, chat=chat, from_user=admin, text="/start")), allowed=True)
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        dispatcher = create_dispatcher(settings)
        prompt = Message(
            message_id=1, date=NOW, chat=chat, from_user=User(id=bot.id, is_bot=True, first_name="КРБ"),
            text="Сверка операции #2 · попытка 1\nУкажите ID.",
        )
        for update_id, value, expected in (
            (1, "42", "уже связан"),
            (2, "101", "Результат записан"),
            (3, "102", "Состояние операции изменилось"),
        ):
            message = Message(
                message_id=update_id + 1, date=NOW, chat=chat, from_user=admin,
                text=value, reply_to_message=prompt,
            )
            update = Update(update_id=update_id, message=message)
            assert await persist_update(settings, update, allowed=True) == (True, None)
            await dispatcher.feed_update(bot, update)
            assert expected in request.await_args.args[1].text
            if update_id == 2:
                assert await persist_update(settings, update, allowed=True) == (False, None)

    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status,header_message_id FROM submissions") == [("pending", 42)]
        assert await db.execute_fetchall("SELECT status,returned_message_ids_json FROM delivery_ops ORDER BY id") == [
            ("sent", "[42]"), ("sent", "[101]"),
        ]
        assert await db.execute_fetchall("SELECT target_message_id FROM submission_items") == [(101,)]
        assert await db.execute_fetchall("SELECT action,entity_id FROM admin_audit") == [("delivery_confirm", 2)]
