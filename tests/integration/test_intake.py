import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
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
    # Existing private users from before automatic audience enrollment.
    async with connect(settings.database_path) as db:
        await db.executemany("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(?,?,?)",
                             [(uid, NOW.isoformat(), NOW.isoformat()) for uid in [20]])
        await db.execute("INSERT INTO campaign_audience(user_id) SELECT telegram_id FROM users")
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
    assert "KRB-Н-0001" in opened.text
    material = event(2, text="Новость")
    assert (await capture(settings, material))[0]
    assert await capture(settings, material) == (False, None)
    assert await capture(settings, event(3, text="Новость", message_id=2)) == (True, None)
    photo = PhotoSize(file_id="photo", file_unique_id="photo-unique", width=10, height=10)
    await capture(settings, event(4, photo=[photo], media_group_id="album", caption="Подпись"))
    await migrate(settings.database_path)
    _, warning = await capture(settings, event(5, text="/start"))
    assert "будут удалены" in warning.text
    _, resumed = await capture(settings, event(11, data="draft:continue:1"))
    assert "Сообщений: 2" in resumed.text
    _, duplicate_draft = await capture(settings, event(6, data="draft:info"))
    assert "KRB-Н-0001" in duplicate_draft.text

    _, prompt = await capture(settings, event(7, text="/cancel"))
    assert "Выйти из черновика" in prompt.text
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
        offset=None, timeout=25, allowed_updates=["message", "callback_query", "my_chat_member"],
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


@pytest.mark.asyncio
async def test_reply_keyboard_controls_draft_without_adding_commands(settings):
    _, menu = await capture(settings, event(1, text="/start"))
    assert menu.keyboard.is_persistent
    assert menu.keyboard.keyboard[0][0].text == "📰 Отправить новость"
    _, opened = await capture(settings, event(2, text="📰 Отправить новость"))
    assert [button.text for row in opened.keyboard.keyboard for button in row] == [
        "Отправить", "Отменить", "В меню",
    ]
    await capture(settings, event(3, text="Тестовый материал"))
    for update_id, trigger in [(4, "/menu"), (5, "В меню")]:
        _, warning = await capture(settings, event(update_id, text=trigger))
        assert [button.callback_data for row in warning.keyboard.inline_keyboard for button in row] == [
            "draft:continue:1", "draft:confirm:1",
        ]
    _, resumed = await capture(settings, event(6, data="draft:continue:1"))
    assert "Сообщений: 1" in resumed.text
    _, submitted = await capture(settings, event(7, text="Отправить"))
    assert "принят в обработку" in submitted.text
    assert submitted.keyboard.keyboard[0][0].text == "📰 Отправить новость"

    await capture(settings, event(8, text="💡 Отправить инфоповод"))
    await capture(settings, event(9, text="Ещё один материал"))
    await capture(settings, event(10, text="В меню"))
    _, deleted = await capture(settings, event(11, data="draft:confirm:2"))
    assert deleted.text == "Черновик удалён."
    assert deleted.keyboard.is_persistent
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions ORDER BY id") == [
            ("pending",), ("cancelled",),
        ]
        assert await db.execute_fetchall("SELECT text_content FROM submission_items") == [
            ("Тестовый материал",),
        ]


@pytest.mark.asyncio
async def test_bank_link_requires_current_editorial_membership(settings):
    settings = replace(
        settings, admin_ids=frozenset({USER.id}), bank_materials_url="https://t.me/c/123/42",
    )
    bot = AsyncMock()
    bot.get_chat_member.side_effect = [
        SimpleNamespace(status="member"), SimpleNamespace(status="member"), SimpleNamespace(status="left"),
    ]
    bot.get_updates.side_effect = [[
        event(1, text="/start"), event(2, text="📂 Банк материалов"), event(3, text="📂 Банк материалов"),
    ], RuntimeError("stop polling")]

    with pytest.raises(RuntimeError, match="stop polling"):
        await poll(bot, create_dispatcher(settings), settings)
    menu, access, denial = bot.send_message.await_args_list
    assert "📂 Банк материалов" in {
        button.text for row in menu.kwargs["reply_markup"].keyboard for button in row
    }
    assert access.kwargs["reply_markup"].inline_keyboard[0][0].url == settings.bank_materials_url
    assert "доступен участникам" in denial.args[1]
    assert "📂 Банк материалов" not in {
        button.text for row in denial.kwargs["reply_markup"].keyboard for button in row
    }
    assert all(call.kwargs == {"chat_id": -100123, "user_id": USER.id} for call in bot.get_chat_member.await_args_list)


@pytest.mark.asyncio
async def test_krb_chats_shows_formatted_topics_and_keeps_start_keyboard(settings):
    _, menu = await capture(settings, event(1, text="/start"))
    assert any(button.text == "💬 Чаты Консорциума" for row in menu.keyboard.keyboard for button in row)
    _, wanted = await capture(settings, event(2, text="💬 Чаты Консорциума"))
    assert wanted.parse_mode == "HTML"
    assert wanted.text.startswith("<b>В чате созданы тематические ветки</b>")
    assert "<b>General</b>" in wanted.text
    assert "<b>Предложения от институтов развития</b>" in wanted.text
    assert wanted.keyboard == menu.keyboard
    _, legacy = await capture(settings, event(20, text="💬 Чаты КРБ"))
    assert legacy.text == wanted.text and legacy.keyboard == menu.keyboard
    _, draft = await capture(settings, event(3, text="📰 Отправить новость"))
    assert all(button.text != "💬 Чаты Консорциума" for row in draft.keyboard.keyboard for button in row)


@pytest.mark.asyncio
async def test_voluntary_onboarding_accepts_only_own_contact_and_supports_revocation(settings):
    settings = replace(
        settings, contacts_enabled=True, contact_consent_version="contact-test",
        ad_consent_version="ads-test", contact_consent_text="Тестовое согласие на обработку.",
        ad_consent_text="Тестовое согласие на предложения.", privacy_policy_url="https://example.test/privacy",
        contact_consent_url="https://example.test/contact?a=1&b=2", ad_consent_url="https://example.test/ads",
    )
    _, offer = await capture(settings, event(1, text="/start"))
    assert offer.keyboard.keyboard[0][0].request_contact is True
    assert [button.text for row in offer.keyboard.keyboard for button in row] == ["Хочу получать предложения Консорциума", "Пропустить"]
    assert "Нажимая кнопку «Хочу получать предложения Консорциума»" in offer.text
    assert offer.parse_mode == "HTML"
    assert '<a href="https://example.test/ads">получение информационных сообщений</a>' in offer.text
    assert '<a href="https://example.test/privacy">Политика конфиденциальности в отношении персональных данных</a>' in offer.text
    assert '<a href="https://example.test/contact?a=1&amp;b=2">обработку персональных данных</a>' in offer.text
    _, skipped = await capture(settings, event(2, text="Пропустить"))
    assert skipped.keyboard.is_persistent
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT count(*) FROM consent_events") == [(0,)]
    _, menu = await capture(settings, event(3, text="/start"))
    assert menu.keyboard.is_persistent
    _, draft = await capture(settings, event(4, text="📰 Отправить новость"))
    assert "KRB-Н-0001" in draft.text
    await capture(settings, event(41, data="draft:confirm:1"))
    _, requested = await capture(settings, event(5, text="/subscribe"))
    assert requested.keyboard.keyboard[0][0].request_contact is True
    await capture(settings, event(9, contact={
        "phone_number": "+10000000000", "first_name": "Другой", "user_id": 25,
    }))
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT count(*) FROM contacts") == [(0,)]
    _, accepted = await capture(settings, event(10, contact={
        "phone_number": "+1 (000) 000-0000", "first_name": "Тест", "user_id": USER.id,
    }))
    assert "Вы подписались" in accepted.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT phone,is_subscribed FROM contacts") == [("+10000000000", 1)]
    _, revoked = await capture(replace(settings, contacts_enabled=False), event(11, text="/unsubscribe"))
    assert "Номер удалён" in revoked.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT phone,is_subscribed FROM contacts") == [(None, 0)]
        assert await db.execute_fetchall("SELECT purpose,action FROM consent_events ORDER BY id") == [
            ("contact_processing", "granted"), ("advertising", "granted"),
            ("contact_processing", "revoked"), ("advertising", "revoked"),
        ]


@pytest.mark.asyncio
async def test_skipping_midway_revokes_partial_consent(settings):
    settings = replace(
        settings, contacts_enabled=True, contact_consent_version="contact-test",
        ad_consent_version="ads-test", contact_consent_text="Тест", ad_consent_text="Тест",
    )
    await capture(settings, event(1, text="/subscribe"))
    async with connect(settings.database_path) as db:
        await db.execute(
            """INSERT INTO consent_events (id,user_id,purpose,action,document_version,occurred_at)
               VALUES (1,?,'contact_processing','granted','contact-test','now')""",
            (USER.id,),
        )
        await db.execute(
            "UPDATE contact_onboarding SET stage='advertising',processing_event_id=1 WHERE user_id=?",
            (USER.id,),
        )
    _, form = await capture(settings, event(2, text="/start"))
    assert form.keyboard.keyboard[0][0].request_contact is True
    await capture(settings, event(3, text="Пропустить"))
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT action FROM consent_events ORDER BY id") == [
            ("granted",), ("revoked",),
        ]


def contact_settings(settings):
    return replace(
        settings, contacts_enabled=True, contact_consent_version="test-contact",
        ad_consent_version="test-ad", ad_contacts_topic_id=4,
        admin_ids=frozenset({USER.id}), contact_admin_ids=frozenset({USER.id}),
    )


async def subscribe(settings, start=1):
    _, offer = await capture(settings, event(start, text="🔔 Подписаться"))
    assert offer.keyboard.keyboard[0][0].request_contact
    assert "Редакторы пресс-службы" in offer.text
    assert "номером телефона" in offer.text
    update = event(start + 1, contact={"phone_number": "+10000000000", "first_name": "Тест", "user_id": USER.id})
    _, accepted = await capture(settings, update)
    assert await capture(settings, update) == (False, None)
    assert "🔕 Отписаться" in [b.text for row in accepted.keyboard.keyboard for b in row]


@pytest.mark.asyncio
async def test_contact_menu_card_export_and_withdrawal(settings, tmp_path):
    from openpyxl import load_workbook
    from app.services.contact_notifications import process_notice
    from app.services.export import build_contact_exports

    settings = contact_settings(settings)
    await subscribe(settings)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=51)
    assert await process_notice(bot, settings, NOW)
    card = bot.send_message.call_args.kwargs
    assert card["message_thread_id"] == 4 and card["chat_id"] == settings.storage_chat_id
    assert "+10000000000" in card["text"] and "Telegram ID: 20" in card["text"]
    assert not await process_notice(bot, settings, NOW)

    def workbook():
        path, = build_contact_exports(settings.database_path, tmp_path, settings.timezone, NOW.date())
        return load_workbook(path).active

    sheet = workbook()
    assert sheet.max_row == 2 and sheet["C2"].data_type == sheet["D2"].data_type == "s"
    assert sheet["D2"].value == "+10000000000" and sheet["H2"].value == "test-ad"
    _, confirm = await capture(settings, event(3, text="🔕 Отписаться"))
    yes, no = [row[0].callback_data for row in confirm.keyboard.inline_keyboard]
    await capture(settings, event(4, data=no))
    _, stale = await capture(settings, event(5, data=yes))
    assert "устарело" in stale.text
    disabled = replace(settings, contacts_enabled=False)
    _, menu = await capture(disabled, event(6, text="/menu"))
    assert "🔕 Отписаться" in [b.text for row in menu.keyboard.keyboard for b in row]
    _, confirm = await capture(settings, event(7, text="🔕 Отписаться"))
    yes = confirm.keyboard.inline_keyboard[0][0].callback_data
    _, revoked = await capture(settings, event(8, data=yes))
    assert "🔔 Подписаться" in [b.text for row in revoked.keyboard.keyboard for b in row]
    await capture(settings, event(9, text="/unsubscribe"))
    assert workbook().max_row == 1
    assert await process_notice(bot, settings, NOW)
    assert bot.edit_message_text.call_args.kwargs["message_id"] == 51
    assert "+10000000000" not in bot.edit_message_text.call_args.kwargs["text"]
    reply = bot.send_message.call_args.kwargs["reply_parameters"]
    assert reply.message_id == 51 and not reply.allow_sending_without_reply
    assert not await process_notice(bot, settings, NOW)
    await subscribe(settings, 10)
    await capture(settings, event(12, data=yes))
    assert workbook().max_row == 2
    await capture(settings, event(13, text="/unsubscribe"))
    assert not await process_notice(bot, settings, NOW)


@pytest.mark.asyncio
async def test_contact_notice_retry_and_deleted_card(settings):
    from datetime import timedelta
    from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
    from app.services.contact_notifications import process_notice

    settings = contact_settings(settings)
    await subscribe(settings)
    bot = AsyncMock()
    method = SendMessage(chat_id=-100123, text="test")
    bot.send_message.side_effect = [
        TelegramRetryAfter(method=method, message="limit", retry_after=5), SimpleNamespace(message_id=55),
    ]
    assert await process_notice(bot, settings, NOW)
    assert not await process_notice(bot, settings, NOW)
    assert await process_notice(bot, settings, NOW + timedelta(seconds=5))
    await capture(settings, event(3, text="/unsubscribe"))
    bot.edit_message_text.side_effect = TelegramBadRequest(method=method, message="message to edit not found")
    assert await process_notice(bot, settings, NOW)
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [True, False])
async def test_contact_admin_export_access(settings, authorized):
    from aiogram import Bot
    from aiogram.methods import SendDocument
    from app.handlers.admin import CONTACT_EXPORT

    settings = contact_settings(settings)
    if not authorized:
        settings = replace(settings, admin_ids=frozenset(), contact_admin_ids=frozenset())
    dispatcher = create_dispatcher(settings)
    async with Bot(settings.bot_token) as bot:
        bot.session.make_request = AsyncMock(return_value=True)
        await dispatcher.feed_update(bot, event(1, text="/admin"))
        menu = bot.session.make_request.call_args.args[1].reply_markup
        if authorized:
            assert CONTACT_EXPORT in [b.text for row in menu.keyboard for b in row]
        update = event(2, text=CONTACT_EXPORT)
        assert await capture(settings, update) == (True, None)
        await dispatcher.feed_update(bot, update)
        await dispatcher.emit_shutdown()
        method = bot.session.make_request.call_args.args[1]
        assert isinstance(method, SendDocument) == authorized
        if authorized:
            assert method.chat_id == USER.id and not method.document.path.exists()


def block_event(number):
    bot = {"id": 77, "is_bot": True, "first_name": "Бот"}
    return Update(update_id=number, my_chat_member={
        "chat": {"id": USER.id, "type": "private"}, "from": USER, "date": NOW,
        "old_chat_member": {"status": "member", "user": bot},
        "new_chat_member": {"status": "kicked", "user": bot, "until_date": 0},
    })


@pytest.mark.asyncio
async def test_block_return_card_and_workbook(settings, tmp_path):
    from openpyxl import load_workbook
    from app.database.mailings import audience, mark_blocked
    from app.services.contact_notifications import process_notice
    from app.services.export import build_contact_exports

    settings = contact_settings(settings)
    await subscribe(settings)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=55)
    assert await process_notice(bot, settings, NOW)
    await capture(settings, block_event(3))
    await capture(settings, block_event(4))
    async with connect(settings.database_path) as db:
        await mark_blocked(db, USER.id)
        assert not await audience(db, None, NOW.isoformat())
        assert await db.execute_fetchall("SELECT phone,is_subscribed FROM contacts") == [("+10000000000", 1)]
        assert await db.execute_fetchall("SELECT count(*) FROM consent_events") == [(2,)]

    def sheet():
        path, = build_contact_exports(settings.database_path, tmp_path, settings.timezone, NOW.date())
        return load_workbook(path).active

    blocked = sheet()
    assert blocked["I2"].value == "Активна" and "Заблокировал" in blocked["J2"].value
    assert blocked.auto_filter.ref == "A1:J2"
    assert await process_notice(bot, settings, NOW)
    reply = bot.send_message.await_args.kwargs
    assert "заблокировал" in reply["text"] and "Подписка не отозвана" in reply["text"]
    assert reply["reply_parameters"].message_id == 55 and not reply["reply_parameters"].allow_sending_without_reply
    assert not await process_notice(bot, settings, NOW)
    await capture(settings, event(5, text="/start"))
    await capture(settings, event(6, text="/start"))
    assert await process_notice(bot, settings, NOW)
    reply = bot.send_message.await_args.kwargs
    assert "снова доступен" in reply["text"] and reply["reply_parameters"].message_id == 55
    assert not await process_notice(bot, settings, NOW)
    bot.edit_message_text.assert_not_awaited()
    assert sheet()["J2"].value == "🟢 Доступен"
    await capture(settings, block_event(7))
    await capture(settings, event(8, text="/unsubscribe"))
    assert await process_notice(bot, settings, NOW)
    assert "отписался" in bot.send_message.await_args.kwargs["text"]
    assert bot.send_message.await_count == 4
    assert all(call.kwargs["protect_content"] is False for call in bot.send_message.await_args_list)
    assert not await process_notice(bot, settings, NOW)
    assert sheet().max_row == 1


@pytest.mark.asyncio
async def test_poll_recovers_without_logging_private_data(settings, monkeypatch, caplog):
    from aiogram.methods import GetUpdates
    from app.services.availability import TelegramAvailability

    gate = TelegramAvailability()
    bot = AsyncMock()
    api = AsyncMock(side_effect=[
        TelegramNetworkError(method=GetUpdates(), message="synthetic-secret-xyz"),
        TimeoutError("synthetic-secret-xyz"),
        [event(1, data="draft:news"), event(2, text="synthetic-private-text")],
        RuntimeError("stop polling"),
    ])

    async def get_updates(**kwargs):
        return await gate(api, bot, GetUpdates(**kwargs))

    bot.get_updates.side_effect = get_updates
    delays = []

    async def pause(seconds):
        assert not gate.ready.is_set()
        delays.append(seconds)

    monkeypatch.setattr("app.polling.asyncio.sleep", pause)
    with pytest.raises(RuntimeError, match="stop polling"):
        await poll(bot, create_dispatcher(settings), settings)
    assert delays == [5, 5]
    assert gate.ready.is_set()
    assert bot.get_updates.await_args.kwargs["offset"] == 3
    assert "synthetic-secret-xyz" not in caplog.text
    assert "synthetic-private-text" not in caplog.text
    assert settings.bot_token not in caplog.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT count(*) FROM submission_items") == [(1,)]


@pytest.mark.asyncio
async def test_other_user_cannot_discard_private_draft(settings):
    await capture(settings, event(1, data="draft:news"))
    await capture(settings, event(2, text="synthetic-private-material"))
    forged = event(3, data="draft:confirm:1")
    other = USER.model_copy(update={"id": 789})
    async with connect(settings.database_path) as db:
        await db.execute("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(789,'now','now')")
        await db.execute("INSERT INTO campaign_audience(user_id) VALUES(789)")
    callback = forged.callback_query
    message = callback.message.model_copy(update={"chat": Chat(id=789, type="private"), "from_user": other})
    forged = forged.model_copy(update={"callback_query": callback.model_copy(
        update={"from_user": other, "message": message})})
    _, reply = await capture(settings, forged)
    assert "synthetic-private-material" not in reply.text
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status,user_id FROM submissions") == [("draft", USER.id)]
        assert await db.execute_fetchall("SELECT count(*) FROM submission_items") == [(1,)]


@pytest.mark.asyncio
async def test_revoked_contact_after_restore(settings, tmp_path):
    from app.services.backup import backup, restore

    settings = contact_settings(settings)
    await subscribe(settings)
    await capture(settings, event(3, text="/unsubscribe"))
    snapshot = backup(settings.database_path, tmp_path / "backups", NOW)
    isolated = restore(snapshot, tmp_path / "isolated")
    async with connect(isolated) as db:
        assert await db.execute_fetchall("SELECT phone,is_subscribed FROM contacts") == [(None, 0)]
        assert await db.execute_fetchall(
            "SELECT purpose FROM consent_events WHERE action='revoked' ORDER BY purpose"
        ) == [("advertising",), ("contact_processing",)]


@pytest.mark.asyncio
async def test_material_help_button_and_command_preserve_draft(settings):
    _, guide = await capture(settings, event(1, text="❓ Помощь"))
    assert guide.parse_mode == "HTML"
    assert len(guide.text.encode("utf-16-le")) // 2 <= 4096
    assert "Отправить новость" in guide.text and "Отправить инфоповод" in guide.text
    assert "<blockquote>" in guide.text and "Если что-то пошло не так" in guide.text
    await capture(settings, event(2, data="draft:news"))
    await capture(settings, event(3, text="Тест"))
    _, command = await capture(settings, event(4, text="/help"))
    assert command.text == guide.text and command.parse_mode == "HTML"
    async with connect(settings.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM submissions") == [("draft",)]
        assert await db.execute_fetchall("SELECT text_content FROM submission_items") == [("Тест",)]


@pytest.mark.asyncio
async def test_bank_link_hidden_when_membership_api_fails(settings):
    settings = replace(settings, admin_ids=frozenset({USER.id}), bank_materials_url="https://t.me/c/123/42")
    bot = AsyncMock()
    bot.get_chat_member.side_effect = TelegramNetworkError(
        method=GetChatMember(chat_id=-100123, user_id=USER.id), message="offline",
    )
    bot.get_updates.side_effect = [[event(1, text="/start"), event(2, text="📂 Банк материалов")],
                                   RuntimeError("stop polling")]
    with pytest.raises(RuntimeError, match="stop polling"):
        await poll(bot, create_dispatcher(settings), settings)
    assert bot.get_chat_member.await_count == 2
    menu, denial = bot.send_message.await_args_list
    assert "доступен участникам" in denial.args[1]
    for reply in (menu, denial):
        assert settings.bank_materials_url not in str(reply)
        assert "📂 Банк материалов" not in str(reply.kwargs["reply_markup"])
