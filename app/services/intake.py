"""Persist an incoming action before returning its Telegram reply."""

from dataclasses import dataclass
from datetime import datetime, timezone

import aiosqlite
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, Update,
)

from app.config import Settings
from app.database import drafts, queue
from app.database.connection import connect
from app.handlers.admin import EXPORT_BUTTONS, SUMMARY_LABEL, is_period_reply, is_review_reply

KINDS = {"draft:news": "news", "draft:info": "info"}
FORMATS = {"text", "photo", "video", "document", "audio", "voice", "video_note", "animation", "sticker"}
PROMPT = (
    "Пришлите материал одним или несколькими сообщениями. Можно добавить текст, фото, видео "
    "и файлы. Когда закончите, нажмите «Отправить» внизу."
)
KRB_CHATS_TEXT = "Здесь будет информация о чатах КРБ."
KEY_ACTIONS = {
    "📰 Отправить новость": "draft:news",
    "💡 Отправить инфоповод": "draft:info",
    "❓ Помощь": "/help",
    "💬 Чаты КРБ": "/chats",
    "📂 Банк материалов": "/bank",
    "⚙️ Админ-меню": "/admin",
    "Отправить": "/submit",
    "Отменить": "/cancel",
    "В меню": "/menu",
}
ACCESS_DENIED = "Приём материалов доступен участникам КРБ. Если проверка недоступна, попробуйте позже."


@dataclass(frozen=True)
class Reply:
    text: str
    keyboard: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None


def timestamp(now: datetime) -> str:
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data)] for text, data in buttons
    ])


def _reply_keyboard(*rows: tuple[str, ...]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in rows],
        resize_keyboard=True,
        is_persistent=True,
    )


def _main_keyboard(allowed: bool, is_admin: bool, bank_member: bool) -> ReplyKeyboardMarkup:
    rows = []
    if allowed:
        rows.append(("📰 Отправить новость", "💡 Отправить инфоповод"))
    rows.append(("💬 Чаты КРБ", "❓ Помощь"))
    rows.append(("В меню",))
    if bank_member:
        rows.append(("📂 Банк материалов",))
    if is_admin:
        rows.append(("⚙️ Админ-меню",))
    return _reply_keyboard(*rows)


def _draft_reply(draft_id: int, kind: str, count: int, text: str = PROMPT) -> Reply:
    title = "Новость" if kind == "news" else "Инфоповод"
    return Reply(
        f"{title} · KRB-{draft_id:04d}\n{text}\nСообщений: {count}",
        _reply_keyboard(("Отправить", "Отменить"), ("В меню",)),
    )


def _confirm_exit(draft_id: int) -> Reply:
    return Reply(
        f"Выйти из черновика KRB-{draft_id:04d}? "
        "Если выйти, добавленные сообщения будут удалены из черновика.",
        _keyboard(("Продолжить черновик", f"draft:continue:{draft_id}"),
                  ("Выйти и удалить черновик", f"draft:confirm:{draft_id}")),
    )


def key_action(message: Message) -> str | None:
    if message.forward_origin is None:
        return KEY_ACTIONS.get(message.text or "")
    return None


def command(message: Message) -> str | None:
    if message.forward_origin is None and message.text and message.text.startswith("/"):
        return message.text.split(maxsplit=1)[0].split("@", 1)[0]
    return None


async def persist_update(
    settings: Settings, update: Update, *, allowed: bool, bank_member: bool = False,
    now: datetime | None = None
) -> tuple[bool, Reply | None]:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        recorded_at = timestamp(now or datetime.now(timezone.utc))
        async with db.execute(
            """INSERT INTO processed_updates (update_id, processed_at) VALUES (?, ?)
               ON CONFLICT(update_id) DO NOTHING""",
            (update.update_id, recorded_at),
        ) as cursor:
            if cursor.rowcount == 0:
                await db.rollback()
                return False, None
        reply = await _apply(db, settings, update, allowed, bank_member, recorded_at)
        await db.commit()
        return True, reply


async def _apply(
    db: aiosqlite.Connection, settings: Settings, update: Update, allowed: bool, bank_member: bool, now: str
) -> Reply | None:
    query = update.callback_query
    message = query.message if query else update.message
    if not isinstance(message, Message) or message.chat.type != "private":
        return None
    user = query.from_user if query else message.from_user
    if user is None:
        return None
    data = (query.data or "") if query else ""
    if query and not data.startswith("draft:"):
        return None

    action = None if query else key_action(message)
    cmd = None if query else (action or command(message))
    draft = await drafts.find_draft(db, user.id)
    main_keyboard = _main_keyboard(
        allowed, user.id in settings.admin_ids, bank_member and bool(settings.bank_materials_url)
    )
    if cmd in ("/start", "/menu", "/cancel") or (draft and data == f"draft:cancel:{draft[0]}"):
        if draft:
            return _confirm_exit(draft[0])
        if cmd == "/cancel":
            return Reply("У вас нет активного черновика.", main_keyboard)
        return Reply("Привет! Это КРБ бот." if allowed else ACCESS_DENIED, main_keyboard)
    if cmd == "/chats" and action:
        return Reply(KRB_CHATS_TEXT)
    if cmd == "/help":
        return Reply("Выберите тип материала на клавиатуре. Чтобы выйти из черновика, нажмите «Отменить».")
    if cmd == "/bank":
        if not bank_member or not settings.bank_materials_url:
            return Reply("Банк материалов доступен участникам редакционного чата.",
                         main_keyboard if not draft else None)
        return Reply("Банк материалов", InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть редакционный чат", url=settings.bank_materials_url)
        ]]))
    if not query and (
        is_period_reply(message) or is_review_reply(message) or (message.forward_origin is None and (message.text in EXPORT_BUTTONS or message.text == SUMMARY_LABEL))
    ):
        return None
    if draft and data == f"draft:confirm:{draft[0]}":
        await drafts.close_draft(db, draft[0], "cancelled", now)
        return Reply("Черновик удалён.", main_keyboard)
    if cmd == "/submit":
        if not draft:
            return Reply("У вас нет активного черновика.", main_keyboard)
        data = f"draft:submit:{draft[0]}"
    elif action in KINDS:
        data = action
    elif cmd:
        return None
    if not allowed:
        return Reply(ACCESS_DENIED, main_keyboard)
    if data.startswith("draft:submit:"):
        value = data.removeprefix("draft:submit:")
        if not value.isascii() or not value.isdecimal() or len(value) > 18:
            return Reply("Эта кнопка устарела. Откройте /menu.")
        draft_id = int(value)
        status = await queue.submit(db, settings, draft_id, user.id, now)
        if status == "missing":
            return Reply("Этот черновик недоступен. Откройте /menu.")
        if status == "empty":
            return Reply("Добавьте хотя бы одно сообщение.")
        if status == "album_receiving":
            return _draft_reply(*draft, text="Альбом ещё поступает. Подождите пару секунд и снова нажмите «Отправить».")
        number = f"KRB-{draft_id:04d}"
        texts = {
            "accepted": "принят в обработку.",
            "pending": "ожидает передачи редакции.",
            "sending": "передаётся редакции.",
            "sent": "передан редакции.",
            "failed": "не удалось передать редакции.",
            "needs_review": "ожидает проверки доставки.",
            "cancelled": "был отменён.",
            "expired": "устарел.",
        }
        return Reply(f"Материал № {number} {texts[status]}", main_keyboard if status == "accepted" or not draft else None)
    if data in KINDS:
        if draft:
            return _draft_reply(*draft, text="У вас уже есть активный черновик.")
        kind = KINDS[data]
        return _draft_reply(await drafts.create_draft(db, user, kind, now), kind, 0)
    if query:
        if draft and data == f"draft:continue:{draft[0]}":
            return _draft_reply(*draft)
        return Reply("Эта кнопка устарела. Откройте /menu.")
    if message.media_group_id and await drafts.album_submitted(db, message):
        return Reply("Этот альбом уже отправлен в обработку. Поздний элемент не вошёл в заявку. "
                     "При необходимости отправьте его отдельно как новый материал.")
    if not draft:
        return Reply("Выберите тип материала на клавиатуре или откройте /menu.")
    if message.content_type not in FORMATS or message.has_protected_content:
        return Reply("Этот материал нельзя принять. Пришлите текст или доступный исходный файл.")
    draft_id, kind, count = draft
    if count >= settings.max_items_per_submission:
        return Reply(f"В черновике уже {count} сообщений. Лимит достигнут.")
    added = await drafts.append_message(db, draft_id, message, now)
    if not added or (message.media_group_id and count):
        return None
    return _draft_reply(draft_id, kind, count + 1, text="Сообщение добавлено.")
