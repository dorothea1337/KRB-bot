"""Role checks for the administrative entry points."""

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

ADMIN_MENU_CALLBACK = "admin:menu"
ADMIN_MENU_TEXT = "⚙️ Админ-меню. Административные функции появятся по мере подключения."
ACCESS_DENIED = "Админ-меню доступно только администраторам."


def create_admin_router(admin_ids: frozenset[int]) -> Router:
    router = Router(name="admin")

    @router.message(F.chat.type == "private", Command("admin"))
    async def admin_command(message: Message) -> None:
        if message.from_user and message.from_user.id in admin_ids:
            await message.answer(ADMIN_MENU_TEXT)
        else:
            await message.answer(ACCESS_DENIED)

    @router.callback_query(F.data == ADMIN_MENU_CALLBACK)
    async def admin_callback(query: CallbackQuery) -> None:
        if not isinstance(query.message, Message) or query.message.chat.type != "private":
            await query.answer("Откройте админ-меню в личном чате с ботом.", show_alert=True)
            return
        if query.from_user.id not in admin_ids:
            await query.answer(ACCESS_DENIED, show_alert=True)
            return
        await query.answer()
        await query.message.answer(ADMIN_MENU_TEXT)

    return router
