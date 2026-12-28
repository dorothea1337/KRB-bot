"""Private campaign editor with a separate confirmation for real delivery."""

import json
from datetime import datetime, timedelta

import aiosqlite
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup

from app.database import campaigns as repo, mailings
from app.services.replies import Preview, Reply

OPEN = "📢 Запустить рассылку"
SHOW = "👁 Предпросмотр"
CANCEL = "❌ Отменить"
PREFIX = "ad:"
STATUS = "📊 Мои рассылки"
KEYS = {STATUS: "/mailings", OPEN: "/campaign", SHOW: "/preview", CANCEL: "/cancel"}
STALE = "Эта кнопка устарела. Откройте актуальный предпросмотр командой /preview."
DENIED = "Рассылки доступны только участникам редакционного чата. Не удалось подтвердить членство."
CONTROLS = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=SHOW), KeyboardButton(text=CANCEL)]],
    resize_keyboard=True, is_persistent=True,
)


def buttons(draft: repo.Draft, *rows: tuple[tuple[str, str], ...]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=f"ad:{draft.id}:{draft.revision}:{action}")
         for text, action in row] for row in rows
    ])


async def handle(
    db: aiosqlite.Connection, draft: repo.Draft | None, user_id: int, message: Message,
    cmd: str | None, data: str, member: bool, menu: ReplyKeyboardMarkup, now: str,
    recipients: frozenset[int] | None = frozenset(),
) -> Reply | None:
    auto = recipients is None
    live = auto or bool(recipients)
    confirm_action = "sendall" if auto else "send" if live else "test"
    audience_label = "аудитории бота" if auto else "тестовой группе"
    if not draft and (data or cmd != "/campaign"):
        return Reply("Черновик недоступен или уже закрыт.")
    if not member:
        if draft and draft.state != "paused":
            await repo.save(db, draft, "paused", now)
        return Reply(DENIED, menu)
    if draft and draft.state == "paused":
        if data:
            return Reply(STALE)
        await repo.save(db, draft, "compose", now)
        return Reply("Черновик восстановлен. Для проверки нажмите «👁 Предпросмотр».", CONTROLS)
    if not draft:
        await repo.create(db, user_id, now)
        return Reply(
            "📢 Создание рассылки · тестовый режим\n\n"
            "Пришлите текст и до 10 вложений — фото, видео или документы. Файлы будут показаны после фото и видео. "
            "Можно начать с любого сообщения. Текст с медиа — до 1024 символов, без медиа — до 4096.\n\n"
            "Нажмите «👁 Предпросмотр», чтобы проверить и изменить публикацию. "
            + (f"Отправка {audience_label} только после подтверждения." if live else "Подписчикам ничего не отправится."), CONTROLS,
        )

    action = ""
    if data:
        prefix = f"ad:{draft.id}:{draft.revision}:"
        if not data.startswith(prefix):
            return Reply(STALE)
        action = data[len(prefix):]
        allowed = {
            "manage": {"add", "edit", "remove", "show", "launch", "cancel"},
            "remove": {"show"}, "confirm": {confirm_action, "show", "cancel"}, "cancel": {"discard", "show"},
            "edit": {"show", "clear"},
        }
        if action not in allowed.get(draft.state, set()) and not (
            draft.state == "remove" and action.startswith("drop")
        ):
            return Reply(STALE)
    elif cmd in ("/start", "/menu", "/campaign", "/preview"):
        action = "show"
    elif cmd == "/cancel":
        action = "cancel"
    elif cmd:
        return Reply("Сначала завершите редактирование рассылки или нажмите «❌ Отменить».", CONTROLS)

    items = await repo.media(db, draft)
    if action == "cancel":
        await repo.save(db, draft, "cancel", now)
        return Reply("Удалить черновик рассылки? Подписчикам ничего не отправится.", buttons(
            draft, (("Да, отменить", "discard"),), (("Продолжить редактирование", "show"),),
        ))
    if action == "discard":
        await repo.discard(db, draft)
        return Reply("Черновик удалён. Рассылка отменена.", menu)
    if action == "add":
        await repo.save(db, draft, "compose", now)
        return Reply(f"Пришлите ещё фото, видео или документы. Свободных мест — {10-len(items)}. "
                     "Затем нажмите «👁 Предпросмотр».", CONTROLS)
    if action == "edit":
        await repo.save(db, draft, "edit", now)
        return Reply("Пришлите новый текст одним сообщением. Все вложения сохранятся.",
                     buttons(draft, (("Убрать текст", "clear"), ("Назад", "show"))),
                     preview=Preview(draft.body, draft.entities, []) if draft.body else None)
    if action == "clear":
        draft.body, draft.entities = "", "[]"
    if action == "remove":
        await repo.save(db, draft, "remove", now)
        rows = []
        labels = {"photo": "Фото", "video": "Видео", "document": "Файл"}
        for index, item in enumerate(items, 1):
            label = f"🗑 {labels[item.kind]} №{index}"
            if item.name:
                label += " · " + " ".join(item.name.split())[:36]
            rows.append(((label, item.removal_key),))
        return Reply("Выберите вложение для удаления. Номера идут в порядке предпросмотра.",
                     buttons(draft, *rows, (("Назад", "show"),)))
    if action.startswith("drop"):
        match = next((item for item in items if action == item.removal_key), None)
        if not match:
            return Reply(STALE)
        await repo.remove(db, draft, match)
        items.remove(match)

    if not action:
        if data:
            return Reply(STALE)
        if draft.state in ("confirm", "cancel"):
            return Reply("Сначала вернитесь к редактированию через /preview.")
        if message.has_protected_content or message.content_type not in ("text", "photo", "video", "document"):
            return Reply("Нужен текст, фотография, видео или документ без защиты от копирования.", CONTROLS)
        if message.text:
            if draft.body and draft.state != "edit":
                return Reply("Текст уже добавлен. Откройте предпросмотр и нажмите «✏️ Изменить текст».", CONTROLS)
            text, entities = message.text, message.entities
        else:
            if draft.state == "edit":
                return Reply("Для замены текста пришлите текстовое сообщение или нажмите «Назад».")
            if len(items) >= 10:
                return Reply("Уже 10 вложений. Удалите одно через предпросмотр.", CONTROLS)
            text, entities = message.caption, message.caption_entities
        limit = 1024 if items or not message.text else 4096
        if len(text if message.text else (draft.body or text or "")) > limit:
            return Reply(f"Сократите текст до {limit} символов. Черновик не изменён.", CONTROLS)
        ignored = bool(not message.text and draft.body and text)
        if not message.text:
            file = message.photo[-1] if message.photo else message.video or message.document
            name = message.document.file_name if message.document else None
            if not await repo.add(db, draft, message.message_id, message.content_type.value, file.file_id, name):
                return None
            if message.media_group_id:
                draft.last_album_at = now
            items = await repo.media(db, draft)
        if text and not ignored:
            draft.body = text
            draft.entities = json.dumps([e.model_dump(mode="json", exclude_none=True) for e in entities or []])
        if draft.state != "edit":
            await repo.save(db, draft, "compose", now)
            if message.media_group_id and not ignored:
                return None
            note = " Сохранён прежний текст, новая подпись пропущена." if ignored else ""
            return Reply(f"Сохранено. Вложений — {len(items)} из 10.{note}", CONTROLS)

    if not items and not draft.body.strip():
        await repo.save(db, draft, "compose", now)
        return Reply("Черновик пуст. Добавьте текст, фото, видео или документ.", CONTROLS)
    if draft.last_album_at and datetime.fromisoformat(now) - datetime.fromisoformat(draft.last_album_at) < timedelta(seconds=2):
        await repo.save(db, draft, "compose", now)
        return Reply("Альбом ещё поступает. Повторите предпросмотр через пару секунд.", CONTROLS)

    if action in ("send", "sendall"):
        await repo.save(db, draft, "tested", now)
        size = await mailings.launch(db, draft.id, recipients, now)
        return Reply(
            f"📢 Рассылка №{draft.id} поставлена в очередь. Получателей — {size}.\n"
            "Статус и остановка — «📊 Мои рассылки» или /mailings.", menu,
        )
    if action == "test":
        await repo.save(db, draft, "tested", now)
        return Reply("✅ Тестовое подтверждение принято. Рассылка не запускалась. Отправлено 0 сообщений.", menu)
    audience = await mailings.audience(db, recipients, now) if live else []
    count = sum(bool(row[1]) for row in audience) if live else await repo.subscribers(db)
    if action == "launch":
        await repo.save(db, draft, "confirm", now)
        if live:
            return Reply(
                f"📢 Отправка {audience_label} · {len(audience)} чел.\n"
                f"Реклама — {count}\nПредложение подписаться — {len(audience)-count}\n"
                f"Из них заняты или на паузе — {sum(row[2] for row in audience)}\n\n"
                "Числа указаны на момент предпросмотра. При запуске бот заново проверит состав "
                "аудитории и статус подписки каждого получателя.\n\n"
                "Сообщения действительно уйдут пользователям. После диалога ждём минуту. "
                "Через 24 часа отправку прекратим.",
                buttons(draft, (("✅ Да, запустить", confirm_action),), (("↩️ К редактору", "show"),),
                        ((CANCEL, "cancel"),)),
            )
        return Reply(
            f"Подтверждение · тестовый режим\nАктивных подписчиков — {count}.\n"
            "Реклама и приглашения не отправятся. Завершить тест?",
            buttons(draft, (("✅ Подтвердить тест", "test"),), (("↩️ Вернуться к редактору", "show"),)),
        )
    await repo.save(db, draft, "manage", now)
    photos = sum(item.kind == "photo" for item in items)
    files = sum(item.kind == "document" for item in items)
    rows = [(("➕ Добавить медиа", "add"), ("✏️ Изменить текст", "edit"))]
    if items:
        rows.append((("🗑 Удалить медиа", "remove"), (SHOW, "show")))
    else:
        rows.append(((SHOW, "show"),))
    label = "🚀 Запустить рассылку" if live else "🚀 Запустить рассылку · тест"
    rows.extend([((label, "launch"),), ((CANCEL, "cancel"),)])
    return Reply(
        f"📢 Управление рассылкой · тест\nТекст — {len(draft.body)} симв.\n"
        f"Фото — {photos} · Видео — {len(items)-photos-files} · Файлы — {files}\nАктивных подписчиков — {count}\n"
        "Предпросмотр видите только вы.",
        buttons(draft, *rows), preview=Preview(draft.body, draft.entities, items),
    )


def recovery_keyboard(keyboard):
    """Allow fixing an invalid file without offering to confirm an unseen preview."""
    if not isinstance(keyboard, InlineKeyboardMarkup):
        return CONTROLS
    rows = [row for row in keyboard.inline_keyboard
            if not any((b.callback_data or "").endswith(":launch") for b in row)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def progress(db, editor, data, now):
    """Only the initiating editor can inspect or stop a run."""
    await mailings.expire(db, now)
    if not data:
        rows = await db.execute_fetchall("""SELECT r.campaign_id FROM campaign_runs r
            JOIN campaigns c ON c.id=r.campaign_id WHERE c.editor_id=?
            AND (r.expires_at>? OR r.campaign_id IN
            (SELECT campaign_id FROM campaign_runs ORDER BY campaign_id DESC LIMIT 10))
            ORDER BY r.campaign_id DESC LIMIT 90""", (editor, now))
        if not rows:
            return Reply("У вас пока нет запущенных рассылок.")
        return Reply("Выберите рассылку для просмотра или остановки.", InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=f"Рассылка №{cid}", callback_data=f"run:view:{cid}")]
                             for cid, in rows],
        ))
    _, action, number = (data.split(":") + ["", ""])[:3]
    if not number.isascii() or not number.isdecimal() or len(number) > 18:
        return Reply("Рассылка недоступна.")
    cid = int(number)
    if action == "stop":
        await mailings.stop(db, cid, editor, now)
    result = await mailings.stats(db, cid, editor, now)
    if not result:
        return Reply("Рассылка недоступна.")
    text, can_stop = result
    rows = [[InlineKeyboardButton(text="Обновить", callback_data=f"run:view:{cid}")]]
    if can_stop:
        if action == "ask":
            text += "\n\nОстановить оставшиеся отправки, включая рекламу после подписки?"
            rows.append([InlineKeyboardButton(text="Да, остановить", callback_data=f"run:stop:{cid}")])
        else:
            rows.append([InlineKeyboardButton(text="Остановить", callback_data=f"run:ask:{cid}")])
    return Reply(text, InlineKeyboardMarkup(inline_keyboard=rows))
