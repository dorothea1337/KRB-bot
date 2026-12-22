from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.config import load_settings
from app.handlers.admin import ACCESS_DENIED, ADMIN_MENU_CALLBACK, ADMIN_MENU_TEXT
from app.main import create_dispatcher


@pytest_asyncio.fixture
async def telegram():
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example",
        "ADMIN_IDS": "10",
        "STORAGE_CHAT_ID": "-100123",
        "NEWS_TOPIC_ID": "1",
        "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3",
        "ACCESS_MODE": "open",
    })
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        yield bot, create_dispatcher(settings), request


def message(user_id, text, chat_type="private"):
    return Message(
        message_id=1,
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        chat=Chat(id=user_id if chat_type == "private" else -100123, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name="Тест"),
        text=text,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/start", "/menu"])
@pytest.mark.parametrize("user_id", [10, 20])
async def test_start_menu(telegram, command, user_id):
    bot, dispatcher, request = telegram
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(user_id, command)))
    method = request.call_args.args[1]
    assert isinstance(method, SendMessage)
    assert method.text == "Привет! Это КРБ бот."
    assert bool(method.reply_markup) == (user_id == 10)
    if method.reply_markup:
        assert method.reply_markup.inline_keyboard[0][0].callback_data == ADMIN_MENU_CALLBACK


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id, expected", [(10, ADMIN_MENU_TEXT), (20, ACCESS_DENIED)])
async def test_admin_command(telegram, user_id, expected):
    bot, dispatcher, request = telegram
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(user_id, "/admin")))
    assert request.call_args.args[1].text == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,chat_type,allowed", [
    (10, "private", True),
    (20, "private", False),
    (10, "supergroup", False),
])
async def test_admin_callback(telegram, user_id, chat_type, allowed):
    bot, dispatcher, request = telegram
    query = CallbackQuery(
        id="test",
        from_user=User(id=user_id, is_bot=False, first_name="Тест"),
        message=message(10, "Меню", chat_type),
        chat_instance="test",
        data=ADMIN_MENU_CALLBACK,
    )
    await dispatcher.feed_update(bot, Update(update_id=1, callback_query=query))
    methods = [call.args[1] for call in request.call_args_list]
    assert isinstance(methods[0], AnswerCallbackQuery)
    if allowed:
        assert len(methods) == 2
        assert isinstance(methods[1], SendMessage)
        assert methods[1].text == ADMIN_MENU_TEXT
    else:
        assert len(methods) == 1
        assert methods[0].show_alert is True


@pytest.mark.asyncio
async def test_start_ignores_group_messages(telegram):
    bot, dispatcher, request = telegram
    update = Update(update_id=1, message=message(10, "/start", "supergroup"))
    await dispatcher.feed_update(bot, update)
    request.assert_not_awaited()
