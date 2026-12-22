"""Russian-language entry menu for private chats."""

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.handlers.admin import ADMIN_MENU_CALLBACK


def create_start_router(admin_ids: frozenset[int]) -> Router:
    router = Router(name="start")

    @router.message(F.chat.type == "private", Command("start", "menu"))
    async def show_start(message: Message) -> None:
        keyboard = None
        if message.from_user and message.from_user.id in admin_ids:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⚙️ Админ-меню", callback_data=ADMIN_MENU_CALLBACK)
            ]])
        await message.answer("Привет! Это КРБ бот.", reply_markup=keyboard)

    return router
