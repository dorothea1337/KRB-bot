"""Persist an incoming action before returning its Telegram reply."""

from datetime import datetime, timezone
from html import escape
from math import ceil

import aiosqlite
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, Update,
)

from app.config import Settings
from app.database import campaigns, drafts, mailings, queue
from app.database.connection import connect
from app.services import campaign_editor, contacts
from app.services.material_help import MATERIAL_HELP
from app.services.replies import Reply
from app.handlers.admin import CONTACT_EXPORT, EXPORT_BUTTONS, SUMMARY_LABEL, is_period_reply, is_review_reply

KINDS = {"draft:news": "news", "draft:info": "info"}
FORMATS = {"text", "photo", "video", "document", "audio", "voice", "video_note", "animation", "sticker"}
PROMPT = (
    "Пришлите материал одним или несколькими сообщениями. Можно добавить текст, фото, видео "
    "и файлы. Когда закончите, нажмите «Отправить» внизу."
)
CHATS_LABEL = "💬 Чаты Консорциума"
KEY_ACTIONS = {
    "📰 Отправить новость": "draft:news",
    "💡 Отправить инфоповод": "draft:info",
    "❓ Помощь": "/help",
    CHATS_LABEL: "/chats",
    "💬 Чаты КРБ": "/chats",  # Старая клавиатура Telegram
    "📂 Банк материалов": "/bank",
    "⚙️ Админ-меню": "/admin",
    "Отправить": "/submit",
    "Отменить": "/cancel",
    "В меню": "/menu",
    contacts.SUBSCRIBE_LABEL: "/subscribe",
    contacts.UNSUBSCRIBE_LABEL: "/ask_unsubscribe",
    contacts.SKIP_LABEL: "/skip_contact",
}
ACCESS_DENIED = "Приём материалов доступен участникам КРБ. Если проверка недоступна, попробуйте позже."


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


def _main_keyboard(
    allowed: bool, is_admin: bool, bank_member: bool, subscription_button: str | None = None,
    editor: bool = False, delivery: bool = False,
) -> ReplyKeyboardMarkup:
    rows = []
    if allowed:
        rows.append(("📰 Отправить новость", "💡 Отправить инфоповод"))
    rows.append((CHATS_LABEL, "❓ Помощь"))
    rows.append(("В меню",))
    if editor:
        rows.append((campaign_editor.OPEN,))
        if delivery:
            rows.append((campaign_editor.STATUS,))
    if bank_member:
        rows.append(("📂 Банк материалов",))
    if subscription_button:
        rows.append((subscription_button,))
    if is_admin:
        rows.append(("⚙️ Админ-меню",))
    return _reply_keyboard(*rows)


def _draft_reply(draft_id: int, kind: str, number: str, count: int, text: str = PROMPT) -> Reply:
    title = "Новость" if kind == "news" else "Инфоповод"
    return Reply(
        f"{title} · {number}\n{text}\nСообщений: {count}",
        _reply_keyboard(("Отправить", "Отменить"), ("В меню",)),
    )


def _confirm_exit(draft_id: int, number: str) -> Reply:
    return Reply(
        f"Выйти из черновика {number}? "
        "Если выйти, добавленные сообщения будут удалены из черновика.",
        _keyboard(("Продолжить черновик", f"draft:continue:{draft_id}"),
                  ("Выйти и удалить черновик", f"draft:confirm:{draft_id}")),
    )


CONTACT_REQUEST_LABEL = "Хочу получать предложения Консорциума"


def _contact_reply(step: contacts.Step, settings: Settings, menu: ReplyKeyboardMarkup | None) -> Reply:
    def link(label: str, url: str | None) -> str:
        return f'<a href="{escape(url, quote=True)}">{label}</a>' if url else label

    documents = (
        link("получение информационных сообщений", settings.ad_consent_url)
        + " и " + link("обработку персональных данных", settings.contact_consent_url)
    )
    if step.stage == "confirm":
        return Reply(step.note, _keyboard(
            ("Да, отписаться", f"contact:yes:{step.confirmation}"),
            ("Отмена", f"contact:no:{step.confirmation}"),
        ))
    if step.stage == "contact":
        warning = ""
        if settings.ad_contacts_topic_id is not None:
            warning = (
                "Редакторы пресс-службы Консорциума Робототехники смогут видеть и хранить карточку "
                "с вашим именем, номером телефона, Telegram ID и именем пользователя. "
                "Администраторы с доступом к выгрузке увидят эти данные в Excel.\n\n"
            )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=CONTACT_REQUEST_LABEL, request_contact=True)],
                      [KeyboardButton(text=contacts.SKIP_LABEL)]],
            resize_keyboard=True,
            is_persistent=True,
        )
        return Reply(
            f"{escape(step.note) if step.note else 'Хотите получать информационные сообщения и предложения Конморциума?'}\n\n"
            f"Нажимая кнопку «{CONTACT_REQUEST_LABEL}», вы даёте своё согласие на {documents}.\n\n"
            + link("Политика конфиденциальности в отношении персональных данных", settings.privacy_policy_url) + f"\n\n{warning}",
            keyboard,
            parse_mode="HTML",
        )
    return Reply(step.note, menu if step.stage == "done" else None)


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
        change = update.my_chat_member
        if change:
            if change.chat.type == "private" and change.new_chat_member.status == "kicked":
                await mailings.mark_blocked(db, change.chat.id)
            await db.commit()
            return True, None
        query = update.callback_query
        message = query.message if query else update.message
        user = query.from_user if query else getattr(message, "from_user", None)
        private = (user is not None and not user.is_bot and isinstance(message, Message)
                   and message.chat.type == "private" and message.chat.id == user.id)
        if (query or update.message) and not private:
            await db.commit()
            return False, None
        if private and not query and command(message) == "/start":
            await mailings.register_start(db, user, recorded_at)
        elif private and not await mailings.one(db, """
                SELECT 1 FROM campaign_audience WHERE user_id=?1
                UNION ALL SELECT 1 FROM submissions WHERE user_id=?1
                UNION ALL SELECT 1 FROM contacts WHERE user_id=?1
                UNION ALL SELECT 1 FROM campaigns WHERE editor_id=?1 LIMIT 1""", (user.id,)):
            await db.commit()
            return True, Reply("👋 Для начала работы с ботом нажмите /start")
        track = private and settings.campaign_access(user.id)
        if track:
            was_busy = await mailings.busy(db, user.id)
            previous = await mailings.one(db, "SELECT invitation_id FROM campaign_dialogs WHERE user_id=?", (user.id,))
        reply = await _apply(db, settings, update, allowed, bank_member, recorded_at)
        if track:
            admin = None
            cmd = None if query else key_action(message) or command(message)
            if user.id in settings.admin_ids and (
                (query and (query.data or "").startswith("admin:")) or cmd == "/admin"
                or message.text in (*EXPORT_BUTTONS, SUMMARY_LABEL, CONTACT_EXPORT)
            ) and not await campaigns.find(db, user.id):
                admin = True
            if cmd in ("/start", "/menu", "/cancel", "/campaign", "/subscribe", "/unsubscribe") or (
                not query and message.text == campaign_editor.OPEN
            ):
                admin = False
            await mailings.finish_dialog(db, user.id, recorded_at, was_busy, admin, previous[0] if previous else None)
        # Решение и отметку о приёме запишет resolve в одной транзакции.
        if reply is None and private and user.id in settings.admin_ids and (
            (query and (query.data or "").endswith(":retry_ok"))
            or (not query and is_review_reply(message))
        ):
            await db.execute("DELETE FROM processed_updates WHERE update_id=?", (update.update_id,))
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

    action = None if query else key_action(message)
    cmd = None if query else (action or command(message))
    if cmd in ("/start", "/menu", "/cancel"):
        await db.execute("UPDATE contacts SET withdrawal_token=NULL WHERE user_id=? AND withdrawal_token IS NOT NULL",
                         (user.id,))
    draft = await drafts.find_draft(db, user.id)
    campaign = await campaigns.find(db, user.id)
    if data.startswith("run:") or cmd == "/mailings" or (not query and not message.forward_origin
                                                        and message.text == campaign_editor.STATUS):
        if not bank_member:
            return Reply(campaign_editor.DENIED)
        return await campaign_editor.progress(db, user.id, data, now)
    if query and not data.startswith(("draft:", contacts.PREFIX, campaign_editor.PREFIX)):
        if campaign and campaign.state != "paused":
            return Reply("Сначала завершите редактирование рассылки или откройте /preview.")
        return None
    if not query and not message.forward_origin:
        if campaign or message.text == campaign_editor.OPEN:
            cmd = campaign_editor.KEYS.get(message.text, cmd)
    editor_action = cmd == "/campaign" or data.startswith(campaign_editor.PREFIX)
    if campaign and campaign.state == "paused" and not editor_action:
        campaign = None
    if editor_action and draft:
        return _draft_reply(*draft, text="Сначала завершите текущий материал.")
    if campaign and data.startswith("draft:"):
        return Reply("Сначала завершите редактирование рассылки или откройте /preview.")
    if campaign and (is_period_reply(message) or is_review_reply(message) or
                     message.text in (*EXPORT_BUTTONS, SUMMARY_LABEL, CONTACT_EXPORT)):
        return Reply("Сначала завершите редактирование рассылки или откройте /preview.")
    if campaign and cmd not in ("/unsubscribe", "/ask_unsubscribe") and not data.startswith(contacts.PREFIX):
        contact_step = None
    else:
        contact_step = await contacts.handle(
            db, settings, user, command=cmd, data=data,
            contact=message.contact if not query and message.forward_origin is None else None,
            token=update.update_id, now=now,
            has_draft=draft is not None,
        )
    active = await db.execute_fetchall(
        "SELECT 1 FROM contacts WHERE user_id=? AND is_subscribed=1", (user.id,),
    )
    subscription_button = contacts.SUBSCRIBE_LABEL if settings.contacts_enabled else None
    main_keyboard = _main_keyboard(
        allowed, user.id in settings.admin_ids, bank_member and bool(settings.bank_materials_url),
        contacts.UNSUBSCRIBE_LABEL if active else subscription_button, editor=bank_member,
        delivery=settings.delivery_enabled,
    )
    if contact_step:
        keyboard = _draft_reply(*draft).keyboard if draft else main_keyboard
        return _contact_reply(contact_step, settings, campaign_editor.CONTROLS if campaign else keyboard)
    if campaign or editor_action:
        if editor_action and not campaign and bank_member:
            await contacts.handle(db, settings, user, command="/cancel", data="", contact=None,
                                  token=update.update_id, now=now, has_draft=False)
        return await campaign_editor.handle(
            db, campaign, user.id, message, cmd, data, bank_member, main_keyboard, now,
            None if settings.campaign_auto_audience else settings.campaign_test_ids,
        )
    if cmd in ("/start", "/menu", "/cancel") or (draft and data == f"draft:cancel:{draft[0]}"):
        if draft:
            return _confirm_exit(draft[0], draft[2])
        if cmd == "/cancel":
            return Reply("У вас нет активного черновика.", main_keyboard)
        return Reply(
            '<b>Добро пожаловать в чат-бот Консорциума робототехники</b> <tg-emoji emoji-id="5463018389842724460">🦾</tg-emoji>\n\nОн создан для оперативной информационной поддержки деятельности участников Консорциума.\n\n<tg-emoji emoji-id="5775973900580031963">✉️</tg-emoji> Здесь <b>вы можете поделиться новостями вашей компании:</b> рассказать о новых разработках, реализованных проектах, достижениях, предстоящих мероприятиях и других значимых событиях.\n\n<tg-emoji emoji-id="4969807937825407652">📢</tg-emoji> Направленные вами материалы <b>будут рассмотрены для подготовки публикаций</b> на сайте и в социальных сетях Консорцима робототехники.\n\nБудем рады вашим новостям и интересным инфоповодам! Давайте вместе расширять новостную повестку российской робототехники<tg-emoji emoji-id="5379994142275288201">🦾</tg-emoji>'
            if allowed else ACCESS_DENIED,
            main_keyboard,
            parse_mode="HTML",
        )
    if cmd == "/chats" and action:
        return Reply(
            '<b>В чате созданы тематические ветки</b> <tg-emoji emoji-id="5463249278694621716">⬇️</tg-emoji>\n\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>General</b> — общие объявления, важная информация и организационные вопросы деятельности Консорциума.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Участники группы</b> — знакомство с участниками Консорциума, представление компаний и установление деловых контактов.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Компетенции и продукция</b> — обмен информацией о компетенциях, технологических возможностях, разработках, продукции и услугах компаний-участников.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>GR и запросы/предложения</b> — обсуждение вопросов взаимодействия с органами государственной власти, сбор отраслевых инициатив и предложений.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Мероприятия</b> — информация о предстоящих отраслевых выставках, форумах, конференциях и других профессиональных мероприятиях.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Дискуссии на любые темы</b> — открытая площадка для профессионального общения, обмена мнениями и обсуждения актуальных вопросов отрасли.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Стандартизация</b> — обсуждение вопросов нормативно-технического регулирования и разработки стандартов в сфере робототехники.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Пресс-центр</b> — сбор новостей, инфоповодов и материалов о деятельности компаний-участников для подготовки публикаций на информационных ресурсах Консорциума.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Запросы заказчиков</b> — размещение запросов на роботизацию, поиск разработчиков, производителей и интеграторов робототехнических решений.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Меры поддержки</b> — информация о действующих и перспективных инструментах государственной поддержки предприятий отрасли.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Кадровый резерв — вакансии</b> — размещение вакансий и резюме, поиск специалистов и обмен информацией о кадровых потребностях компаний.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Досуг</b> — неформальное общение, организация совместного досуга и праздничных мероприятий.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Аналитика</b> — обмен отраслевыми исследованиями, статистическими данными, экспертными оценками и аналитическими материалами.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Кооперация</b> — поиск партнёров, обсуждение возможностей технологического и производственного сотрудничества, реализации совместных проектов.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Годовое собрание и документы</b> — информация о подготовке и проведении годового общего собрания участников Консорциума, материалы и документы по его итогам.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Документы Консорциума</b> — доступ к официальным документам, регламентам и другим материалам, связанным с деятельностью ассоциации.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>ФОРУМ РИММ-2026</b> — информация о форуме РИММ-2026, материалы мероприятия и обсуждение его итогов.\n<tg-emoji emoji-id="5463175177623864045">✅</tg-emoji> <b>Предложения от институтов развития</b> — информация о программах, инициативах и возможностях сотрудничества с институтами развития.\n'
            if allowed else ACCESS_DENIED,
            main_keyboard,
            parse_mode="HTML",
        )
    if cmd == "/help":
        return Reply(MATERIAL_HELP, parse_mode="HTML")
    if cmd == "/bank":
        if not bank_member or not settings.bank_materials_url:
            return Reply("Банк материалов доступен участникам редакционного чата.",
                         main_keyboard if not draft else None)
        return Reply("Банк материалов", InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть редакционный чат", url=settings.bank_materials_url)
        ]]))
    if not query and (
        is_period_reply(message) or is_review_reply(message) or (message.forward_origin is None and (message.text in EXPORT_BUTTONS or message.text in (SUMMARY_LABEL, CONTACT_EXPORT)))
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
        if isinstance(status, queue.SubmissionLimit):
            hours, seconds = divmod(ceil(status.wait.total_seconds()), 3600)
            minutes, seconds = divmod(seconds, 60)
            wait = " ".join(f"{n} {unit}" for n, unit in (
                (hours, "ч"), (minutes, "мин"), (seconds, "с"),
            ) if n)
            return _draft_reply(*draft, text=(
                f"Достигнут лимит отправки новостей и инфоповодов. Черновик сохранён. "
                f"Нажмите «Отправить» ещё раз через {wait}."
            ))
        if status == "missing":
            return Reply("Этот черновик недоступен. Откройте /menu.")
        if status == "empty":
            return Reply("Добавьте хотя бы одно сообщение.")
        if status == "album_receiving":
            return _draft_reply(*draft, text="Альбом ещё поступает. Подождите пару секунд и снова нажмите «Отправить».")
        async with db.execute("SELECT display_number FROM submissions WHERE id=? AND user_id=?",
                              (draft_id, user.id)) as cursor:
            (number,) = await cursor.fetchone()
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
        draft_id, number = await drafts.create_draft(db, user, kind, now)
        return _draft_reply(draft_id, kind, number, 0)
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
    draft_id, kind, number, count = draft
    if count >= settings.max_items_per_submission:
        return Reply(f"В черновике уже {count} сообщений. Лимит достигнут.")
    added = await drafts.append_message(db, draft_id, message, now)
    if not added or (message.media_group_id and count):
        return None
    return _draft_reply(draft_id, kind, number, count + 1, text="Сообщение добавлено.")
