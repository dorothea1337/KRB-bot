import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetChatMember, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

from app.config import load_settings
from app.database.connection import connect
from app.database.migrate import migrate
from app.main import create_dispatcher
from app.polling import poll
from app.services.intake import persist_update

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
USER = User(id=20, is_bot=False, first_name="Тест")


@pytest_asyncio.fixture
async def settings(tmp_path):
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
    })
    await migrate(settings.database_path)
    return settings


def event(update_id, *, text=None, data=None, message_id=None, **media):
    message = Message(
        message_id=message_id or update_id, date=NOW, from_user=USER,
        chat=Chat(id=USER.id, type="private"), text=text, **media,
    )
    if data:
        return Update(update_id=update_id, callback_query=CallbackQuery(
            id=str(update_id), from_user=USER, message=message, chat_instance="test", data=data,
        ))
    return Update(update_id=update_id, message=message)


async def capture(settings, update):
    return await persist_update(settings, update, allowed=True, now=NOW)


@pytest.mark.asyncio
async def test_resume_cancel_and_deduplicate(settings):
    _, opened = await capture(settings, event(1, data="draft:news"))
    assert "KRB-0001" in opened.text
    material = event(2, text="Новость")
    assert (await capture(settings, material))[0]
    assert await capture(settings, material) == (False, None)
    assert await capture(settings, event(3, text="Новость", message_id=2)) == (True, None)
    photo = PhotoSize(file_id="photo", file_unique_id="photo-unique", width=10, height=10)
    await capture(settings, event(4, photo=[photo], media_group_id="album", caption="Подпись"))
    await migrate(settings.database_path)
    _, resumed = await capture(settings, event(5, text="/start"))
    assert "Сообщений: 2" in resumed.text
    _, duplicate_draft = await capture(settings, event(6, data="draft:info"))
    assert "KRB-0001" in duplicate_draft.text

    _, prompt = await capture(settings, event(7, text="/cancel"))
    assert "Отменить черновик" in prompt.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall(
            "SELECT content_type, text_content, media_group_id FROM submission_items ORDER BY position"
        ) == [("text", "Новость", None), ("photo", "Подпись", "album")]

    await capture(settings, event(8, data="draft:confirm:1"))
    await capture(settings, event(9, data="draft:info"))
    await capture(settings, event(10, data="draft:confirm:1"))
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status, user_id FROM submissions ORDER BY id") == [
            ("cancelled", None), ("draft", USER.id),
        ]
        assert await db.execute_fetchall("SELECT count(*) FROM submission_items") == [(0,)]


@pytest.mark.asyncio
async def test_database_failure_stops_polling_and_rolls_back_update(settings):
    async with connect(settings.database_path) as db:
        await db.execute(
            "CREATE TRIGGER reject_item BEFORE INSERT ON submission_items "
            "BEGIN SELECT RAISE(ABORT, 'test write failure'); END"
        )
    bot = AsyncMock()
    bot.get_updates.return_value = [
        event(1, data="draft:news"), event(2, text="Материал"), event(3, text="/cancel"),
    ]
    with pytest.raises(sqlite3.IntegrityError, match="test write failure"):
        await poll(bot, create_dispatcher(settings), settings)
    bot.get_updates.assert_awaited_once_with(
        offset=None, timeout=25, allowed_updates=["message", "callback_query"],
    )
    assert bot.send_message.await_count == 1
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT update_id FROM processed_updates") == [(1,)]
        assert await db.execute_fetchall("SELECT count(*) FROM submission_items") == [(0,)]
        await db.execute("DROP TRIGGER reject_item")
    assert (await capture(settings, event(2, text="Материал")))[0]


@pytest.mark.asyncio
async def test_reply_failure_does_not_prevent_acknowledgement(settings):
    bot = AsyncMock()
    bot.get_updates.side_effect = [[event(1, data="draft:news")], RuntimeError("stop polling")]
    bot.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=USER.id, text="test"), message="test network failure",
    )
    with pytest.raises(RuntimeError, match="stop polling"):
        await poll(bot, create_dispatcher(settings), settings)
    assert bot.get_updates.await_args.kwargs["offset"] == 2
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT update_id FROM processed_updates") == [(1,)]
        assert await db.execute_fetchall("SELECT status FROM submissions") == [("draft",)]


@pytest.mark.asyncio
async def test_membership_failure_prevents_opening_a_draft(settings):
    settings = replace(settings, access_mode="members", membership_chat_id=-100456)
    bot = AsyncMock()
    bot.get_chat_member.side_effect = TelegramNetworkError(
        method=GetChatMember(chat_id=-100456, user_id=USER.id), message="test network failure",
    )
    bot.get_updates.side_effect = [[event(1, data="draft:info")], RuntimeError("stop polling")]

    with pytest.raises(RuntimeError, match="stop polling"):
        await poll(bot, create_dispatcher(settings), settings)
    bot.get_chat_member.assert_awaited_once_with(chat_id=-100456, user_id=USER.id)
    assert "доступен участникам" in bot.send_message.await_args.args[1]
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT count(*) FROM submissions") == [(0,)]
