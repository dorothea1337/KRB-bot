"""Administrative entry points and XLSX export controls."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery, ForceReply, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
    Message, ReplyKeyboardMarkup, Update,
)

from app.config import Settings
from app.database.connection import connect
from app.services.summary import summary_text
from app.services.problems import OP_KINDS, list_problems, problem_detail
from app.services.reconciliation import ReconciliationError, resolve, review_operation
from app.services.export import build_contact_exports, build_exports, utc_bounds

logger = logging.getLogger(__name__)
ADMIN_MENU_CALLBACK = "admin:menu"
ADMIN_MENU_LABEL = "⚙️ Админ-меню"
SUMMARY_LABEL = "📊 Сводка и ошибки"
SUMMARY_CALLBACK = "admin:summary"
ADMIN_MENU_TEXT = "⚙️ Админ-меню"
ACCESS_DENIED = "Админ-меню доступно только администраторам."
TITLES = {"news": "Новости", "info": "Инфоповоды"}
CONTACT_EXPORT = "📊 Выгрузить рекламные контакты"
EXPORT_BUTTONS = {"📥 Выгрузить инфоповоды": "info", "📥 Выгрузить новости": "news"}
MODES = {"sent": "Только доставленные", "all": "Все принятые, включая ошибки"}
PROMPTS = {
    f"{kind}:{mode}": (
        f"{title} · {label}. Ответьте двумя датами в формате ДД.ММ.ГГГГ ДД.ММ.ГГГГ."
    )
    for kind, title in TITLES.items() for mode, label in MODES.items()
}
PROMPT_KEYS = {text: key for key, text in PROMPTS.items()}
REVIEW_PROMPT = re.compile(r"Сверка операции #([0-9]{1,19}) · попытка ([0-9]{1,9})\n")


def is_review_reply(message: Message) -> bool:
    prompt = message.reply_to_message
    return bool(prompt and prompt.from_user and prompt.from_user.is_bot and REVIEW_PROMPT.match(prompt.text or ""))


def is_period_reply(message: Message) -> bool:
    prompt = message.reply_to_message
    return bool(prompt and prompt.from_user and prompt.from_user.is_bot and prompt.text in PROMPT_KEYS)


def _keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data)] for label, data in buttons
    ])


def _menu(show_contacts: bool = False) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            *[[KeyboardButton(text=label)] for label in EXPORT_BUTTONS],
            *([[KeyboardButton(text=CONTACT_EXPORT)]] if show_contacts else []),
            [KeyboardButton(text=SUMMARY_LABEL)],
            [KeyboardButton(text="В меню")],
        ],
        is_persistent=True,
        resize_keyboard=True,
    )


async def _show_modes(message: Message, kind: str) -> None:
    prefix = f"admin:export:{kind}"
    await message.answer(
        TITLES[kind],
        reply_markup=_keyboard(
            *((label, f"{prefix}:{mode}") for mode, label in MODES.items()),
            ("Назад", ADMIN_MENU_CALLBACK),
        ),
    )


async def _audit(settings: Settings, user_id: int, kind: str, result: str) -> None:
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO admin_audit (admin_id, action, result, occurred_at) VALUES (?, ?, ?, ?)",
            (user_id, f"export_{kind}", result, datetime.now(timezone.utc).isoformat()),
        )


def create_admin_router(settings: Settings) -> Router:
    router = Router(name="admin")
    current_export: asyncio.Task | None = None

    async def finish_exports() -> None:
        if current_export is not None:
            await current_export

    router.shutdown.register(finish_exports)

    def authorized(message: Message, user_id: int) -> bool:
        return message.chat.type == "private" and message.chat.id == user_id and user_id in settings.admin_ids

    def can_export_contacts(user_id: int) -> bool:
        return settings.contacts_enabled and user_id in settings.contact_admin_ids and user_id in settings.admin_ids

    async def export_and_send(message: Message, user_id: int, kind: str, mode: str, bounds) -> None:
        result = "failed"
        try:
            await _audit(settings, user_id, kind, "requested")
            with TemporaryDirectory(prefix="krb-export-") as directory:
                today = datetime.now(settings.timezone).date()
                if kind == "contacts":
                    if not authorized(message, user_id) or not can_export_contacts(user_id):
                        return
                    paths = await asyncio.to_thread(
                        build_contact_exports, settings.database_path, Path(directory), settings.timezone, today,
                    )
                else:
                    paths = await asyncio.to_thread(
                        build_exports, settings.database_path, Path(directory), kind, mode == "all", bounds,
                        settings.timezone, settings.storage_chat_id, today,
                    )
                for path in paths:
                    await message.answer_document(
                        FSInputFile(path), reply_markup=_menu(can_export_contacts(user_id)),
                    )
            result = "sent"
        except Exception as error:
            logger.warning("export_failed %s", type(error).__name__)
            try:
                await message.answer("Выгрузку сформировать или отправить не удалось. Попробуйте ещё раз.", reply_markup=_menu(can_export_contacts(message.chat.id)))
            except TelegramAPIError:
                logger.warning("export_error_notice_failed")
        finally:
            try:
                await _audit(settings, user_id, kind, result)
            except Exception as error:
                logger.warning("export_audit_failed %s", type(error).__name__)

    async def schedule(message: Message, user_id: int, kind: str, mode: str, bounds) -> None:
        nonlocal current_export
        if current_export is not None and not current_export.done():
            await message.answer("Другая выгрузка уже готовится. Попробуйте чуть позже.", reply_markup=_menu(can_export_contacts(message.chat.id)))
            return
        current_export = asyncio.create_task(export_and_send(message, user_id, kind, mode, bounds))

    @router.message(F.chat.type == "private", Command("admin"))
    @router.message(F.chat.type == "private", F.text == ADMIN_MENU_LABEL, ~F.forward_origin)
    async def admin_command(message: Message) -> None:
        if message.from_user and authorized(message, message.from_user.id):
            await message.answer(ADMIN_MENU_TEXT, reply_markup=_menu(can_export_contacts(message.chat.id)))
        else:
            await message.answer(ACCESS_DENIED)

    @router.message(F.chat.type == "private", F.text == CONTACT_EXPORT, ~F.forward_origin)
    async def contact_export_button(message: Message) -> None:
        if not message.from_user or not authorized(message, message.from_user.id) or not can_export_contacts(message.chat.id):
            await message.answer("Выгрузка рекламных контактов недоступна.")
            return
        await schedule(message, message.chat.id, "contacts", "active", None)

    @router.message(F.chat.type == "private", F.text.in_(EXPORT_BUTTONS), ~F.forward_origin)
    async def export_button(message: Message) -> None:
        if message.from_user and authorized(message, message.from_user.id):
            await _show_modes(message, EXPORT_BUTTONS[message.text])
        else:
            await message.answer(ACCESS_DENIED)

    async def show_summary(message: Message) -> None:
        await message.answer(
            await summary_text(settings),
            reply_markup=_keyboard(
                ("Проблемные материалы", "admin:problems:0"),
                ("Обновить", SUMMARY_CALLBACK), ("Назад", ADMIN_MENU_CALLBACK),
            ),
        )

    @router.message(F.chat.type == "private", F.text == SUMMARY_LABEL, ~F.forward_origin)
    async def admin_summary(message: Message) -> None:
        if message.from_user and authorized(message, message.from_user.id):
            await show_summary(message)
        else:
            await message.answer(ACCESS_DENIED)

    @router.callback_query(F.data == SUMMARY_CALLBACK)
    async def refresh_summary(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message) or not authorized(message, query.from_user.id):
            await query.answer(ACCESS_DENIED, show_alert=True)
            return
        await query.answer()
        await show_summary(message)

    @router.callback_query(F.data.startswith("admin:problems:"))
    @router.callback_query(F.data.startswith("admin:problem:"))
    async def show_problems(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message) or not authorized(message, query.from_user.id):
            await query.answer(ACCESS_DENIED, show_alert=True)
            return
        _, action, *parts = query.data.split(":")
        if action == "problems" and len(parts) == 1 and re.fullmatch(r"[0-9]{1,6}", parts[0]):
            page = int(parts[0])
            problems = await list_problems(settings, page)
            buttons = [(label, f"admin:problem:{number}:{page}:0") for number, label in problems.entries]
            if page:
                buttons.append(("Предыдущая страница", f"admin:problems:{page - 1}"))
            if problems.more:
                buttons.append(("Следующая страница", f"admin:problems:{page + 1}"))
            buttons.append(("Назад", SUMMARY_CALLBACK))
            text = f"Проблемные материалы · страница {page + 1}" if problems.entries else "На этой странице нет проблемных материалов."
            await query.answer()
            await message.answer(text, reply_markup=_keyboard(*buttons))
            return
        if action == "problem" and len(parts) == 3 and all(
            re.fullmatch(pattern, value)
            for pattern, value in zip((r"[0-9]{1,19}", r"[0-9]{1,6}", r"[0-9]{1,6}"), parts)
        ):
            number, listing, page = map(int, parts)
            if not 0 < number <= 2**63 - 1:
                await query.answer("Некорректный номер материала.", show_alert=True)
                return
            detail = await problem_detail(settings, number, page)
            buttons = [
                (f"Разобрать операцию #{op_id}", f"admin:review:{op_id}:{attempts}:{status}:open")
                for op_id, attempts, status in (detail.reviewable if detail else [])
            ]
            if page:
                buttons.append(("Предыдущие операции", f"admin:problem:{number}:{listing}:{page - 1}"))
            if detail and detail.more:
                buttons.append(("Следующие операции", f"admin:problem:{number}:{listing}:{page + 1}"))
            buttons.append(("Назад к списку", f"admin:problems:{listing}"))
            keyboard = _keyboard(*buttons)
            if detail and detail.editorial_url:
                keyboard.inline_keyboard.insert(0, [
                    InlineKeyboardButton(text="Открыть карточку в редакционном чате", url=detail.editorial_url)
                ])
            await query.answer()
            await message.answer(
                detail.text if detail else "Заявка больше не находится в списке проблемных.",
                reply_markup=keyboard,
            )
            return
        await query.answer("Эта кнопка устарела. Откройте сводку снова.", show_alert=True)

    @router.callback_query(F.data.startswith("admin:review:"))
    async def review_callback(query: CallbackQuery, event_update: Update) -> None:
        message = query.message
        if not isinstance(message, Message) or not authorized(message, query.from_user.id):
            await query.answer(ACCESS_DENIED, show_alert=True)
            return
        match = re.fullmatch(
            r"admin:review:([0-9]{1,19}):([0-9]{1,9}):(failed|ambiguous):(open|found|retry|retry_ok)",
            query.data,
        )
        if not match or not 0 < int(match[1]) <= 2**63 - 1:
            await query.answer("Эта кнопка устарела. Откройте заявку снова.", show_alert=True)
            return
        op_id, attempts = int(match[1]), int(match[2])
        status, action = match[3], match[4]
        operation = await review_operation(settings, op_id)
        if operation is None or (operation.attempts, operation.status) != (attempts, status):
            await query.answer("Состояние операции изменилось. Откройте заявку снова.", show_alert=True)
            return

        back = ("Назад к заявке", f"admin:problem:{operation.submission_id}:0:0")
        prefix = f"admin:review:{op_id}:{attempts}:{status}"
        if action == "open":
            buttons = []
            if status == "ambiguous":
                buttons.append(("Подтвердить найденное", f"{prefix}:found"))
            buttons.extend([("Повторить операцию", f"{prefix}:retry"), back])
            await query.answer()
            await message.answer(f"Операция #{op_id} · {OP_KINDS[operation.kind]}", reply_markup=_keyboard(*buttons))
        elif action == "found" and status == "ambiguous":
            known = ", ".join(map(str, operation.known_ids))
            suffix = f" Уже возвращённые Telegram ID: {known}." if known else ""
            await query.answer()
            await message.answer(
                f"Сверка операции #{op_id} · попытка {attempts}\n"
                f"Проверьте тему в редакционном чате и ответьте на это сообщение: "
                f"укажите все ID найденных сообщений через пробел (нужно {operation.expected_count}).{suffix}",
                reply_markup=ForceReply(selective=True),
            )
        elif action == "retry":
            warning = (
                "Telegram мог уже доставить сообщение. Проверьте редакционный чат. "
                "Повтор может создать дубль."
                if status == "ambiguous"
                else "Операция завершилась ошибкой. Убедитесь, что причина устранена перед повтором."
            )
            await query.answer()
            await message.answer(
                warning,
                reply_markup=_keyboard(("Да, повторить", f"{prefix}:retry_ok"), back),
            )
        elif action == "retry_ok":
            try:
                result = await resolve(settings, query.from_user.id, op_id, attempts, status, update_id=event_update.update_id)
            except ReconciliationError as error:
                await query.answer(str(error), show_alert=True)
                return
            await query.answer()
            text = (
                "Операция поставлена в очередь повторной доставки."
                if result == "pending" else
                "Повтор разрешён. Заявка продолжит доставку после разбора остальных проблем."
            )
            await message.answer(text, reply_markup=_keyboard(("К списку проблем", "admin:problems:0")))
        else:
            await query.answer("Это действие больше недоступно.", show_alert=True)

    @router.message(F.chat.type == "private", is_review_reply)
    async def confirm_found(message: Message, event_update: Update) -> None:
        prompt = message.reply_to_message
        if not message.from_user or not authorized(message, message.from_user.id):
            await message.answer(ACCESS_DENIED)
            return
        if prompt.from_user.id != message.bot.id:
            return

        match = REVIEW_PROMPT.match(prompt.text)
        op_id, attempts = map(int, match.groups())
        values = (message.text or "").split()
        back = _keyboard(("К списку проблем", "admin:problems:0"))
        if not 0 < op_id <= 2**63 - 1 or not values or any(
            not re.fullmatch(r"[0-9]{1,19}", value) for value in values
        ):
            await message.answer("Ответьте на запрос сверки положительными числовыми ID через пробел.", reply_markup=back)
            return
        try:
            result = await resolve(settings, message.from_user.id, op_id, attempts, "ambiguous", list(map(int, values)), update_id=event_update.update_id)
        except ReconciliationError as error:
            await message.answer(str(error), reply_markup=back)
            return
        text = (
            "Результат записан. Бот продолжит доставку с первой незавершённой операции."
            if result == "pending" else
            "Результат записан. В заявке остались другие операции для проверки."
        )
        await message.answer(text, reply_markup=back)

    @router.callback_query(F.data == ADMIN_MENU_CALLBACK)
    @router.callback_query(F.data.startswith("admin:export:"))
    async def admin_callback(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message) or not authorized(message, query.from_user.id):
            await query.answer(ACCESS_DENIED, show_alert=True)
            return
        await query.answer()
        if query.data == ADMIN_MENU_CALLBACK:
            await message.answer(ADMIN_MENU_TEXT, reply_markup=_menu(can_export_contacts(message.chat.id)))
            return

        kind, *options = query.data.removeprefix("admin:export:").split(":")
        if kind not in TITLES:
            return
        prefix = f"admin:export:{kind}"
        if not options:
            await _show_modes(message, kind)
            return
        mode, *period = options
        if mode not in MODES:
            return
        if not period:
            await message.answer(
                f"{TITLES[kind]} · {MODES[mode]}",
                reply_markup=_keyboard(
                    ("За всё время", f"{prefix}:{mode}:any"),
                    ("За последние 7 дней", f"{prefix}:{mode}:7"),
                    ("За последние 30 дней", f"{prefix}:{mode}:30"),
                    ("Свой период", f"{prefix}:{mode}:custom"),
                    ("Назад", prefix),
                ),
            )
            return
        if period == ["custom"]:
            await message.answer(PROMPTS[f"{kind}:{mode}"], reply_markup=ForceReply(selective=True))
        elif period in (["any"], ["7"], ["30"]):
            today = datetime.now(settings.timezone).date()
            bounds = None if period == ["any"] else utc_bounds(
                today - timedelta(days=int(period[0]) - 1), today, settings.timezone,
            )
            await schedule(message, query.from_user.id, kind, mode, bounds)

    @router.message(F.chat.type == "private", is_period_reply)
    async def custom_period(message: Message) -> None:
        prompt = message.reply_to_message
        if not message.from_user or not authorized(message, message.from_user.id):
            await message.answer(ACCESS_DENIED)
            return
        if not prompt.from_user or prompt.from_user.id != message.bot.id:
            return
        try:
            values = (message.text or "").strip()
            if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}\s+[0-9]{2}\.[0-9]{2}\.[0-9]{4}", values):
                raise ValueError("Invalid date format")
            start, end = [datetime.strptime(value, "%d.%m.%Y").date() for value in values.split()]
            bounds = utc_bounds(start, end, settings.timezone)
        except (ValueError, OverflowError):
            await message.answer(
                "Укажите две даты ДД.ММ.ГГГГ по порядку, ответив на сообщение с запросом периода.",
                reply_markup=_menu(can_export_contacts(message.chat.id)),
            )
            return
        kind, mode = PROMPT_KEYS[prompt.text].split(":")
        await schedule(message, message.from_user.id, kind, mode, bounds)

    return router
