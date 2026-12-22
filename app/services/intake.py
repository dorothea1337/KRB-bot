"""Persist an incoming action before returning its Telegram reply."""

from dataclasses import dataclass
from datetime import datetime, timezone

import aiosqlite
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update

from app.config import Settings
from app.database import drafts, queue
from app.database.connection import connect
from app.handlers.admin import ADMIN_MENU_CALLBACK

KINDS = {"draft:news": "news", "draft:info": "info"}
FORMATS = {"text", "photo", "video", "document", "audio", "voice", "video_note", "animation", "sticker"}
PROMPT = "Пришлите материал: текст, ссылку, фотографии, видео или файлы."
ACCESS_DENIED = "Приём материалов доступен участникам КРБ. Если проверка недоступна, попробуйте позже."


@dataclass(frozen=True)
class Reply:
    text: str
    keyboard: InlineKeyboardMarkup | None = None


def timestamp(now: datetime) -> str:
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data)] for text, data in buttons
    ])


def _draft_reply(draft_id: int, kind: str, count: int, text: str = PROMPT) -> Reply:
    title = "Новость" if kind == "news" else "Инфоповод"
    buttons = [("Продолжить", f"draft:continue:{draft_id}"),
               ("Отменить", f"draft:cancel:{draft_id}")]
    if count:
        buttons.insert(0, ("Отправить", f"draft:submit:{draft_id}"))
    return Reply(
        f"{title} · KRB-{draft_id:04d}\n{text}\nСообщений: {count}",
        _keyboard(*buttons),
    )


def command(message: Message) -> str | None:
    if message.text and message.text.startswith("/"):
        return message.text.split(maxsplit=1)[0].split("@", 1)[0]
    return None


async def persist_update(
    settings: Settings, update: Update, *, allowed: bool, now: datetime | None = None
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
        reply = await _apply(db, settings, update, allowed, recorded_at)
        await db.commit()
        return True, reply


async def _apply(
    db: aiosqlite.Connection, settings: Settings, update: Update, allowed: bool, now: str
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

    cmd = None if query else command(message)
    draft = await drafts.find_draft(db, user.id)
    if cmd in ("/start", "/menu"):
        if draft:
            return _draft_reply(*draft, text="Можно продолжить или отменить черновик.")
        buttons = []
        if allowed:
            buttons.extend([("💡 Отправить инфоповод", "draft:info"),
                            ("📰 Отправить новость", "draft:news")])
        if user.id in settings.admin_ids:
            buttons.append(("⚙️ Админ-меню", ADMIN_MENU_CALLBACK))
        text = "Привет! Это КРБ бот." if allowed else ACCESS_DENIED
        return Reply(text, _keyboard(*buttons) if buttons else None)
    if cmd == "/help":
        return Reply("Откройте /menu, выберите тип материала. Для отмены используйте /cancel.")
    if cmd == "/cancel" or (draft and data == f"draft:cancel:{draft[0]}"):
        if not draft:
            return Reply("У вас нет активного черновика.")
        return Reply(
            f"Отменить черновик KRB-{draft[0]:04d}?",
            _keyboard(("Да, отменить", f"draft:confirm:{draft[0]}"),
                      ("Продолжить", f"draft:continue:{draft[0]}")),
        )
    if draft and data == f"draft:confirm:{draft[0]}":
        await drafts.close_draft(db, draft[0], "cancelled", now)
        return Reply("Черновик отменён. Чтобы начать снова, откройте /menu.")
    if cmd:
        return None
    if not allowed:
        return Reply(ACCESS_DENIED)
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
        return Reply(f"Материал № {number} {texts[status]}")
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
        return Reply("Выберите тип материала через /menu.")
    if message.content_type not in FORMATS or message.has_protected_content:
        return Reply("Этот материал нельзя принять. Пришлите текст или доступный исходный файл.")
    draft_id, kind, count = draft
    if count >= settings.max_items_per_submission:
        return Reply(f"В черновике уже {count} сообщений. Лимит достигнут.")
    added = await drafts.append_message(db, draft_id, message, now)
    if not added or (message.media_group_id and count):
        return None
    return _draft_reply(draft_id, kind, count + 1, text="Сообщение добавлено.")
