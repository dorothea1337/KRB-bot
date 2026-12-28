from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.config import load_settings
from app.database.connection import connect
from app.database.migrate import migrate
from app.main import create_dispatcher
from app.polling import poll
from app.services.campaign_editor import OPEN, SHOW, CANCEL, DENIED
from app.services.intake import persist_update

NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)
PHOTO = [dict(file_id="pic", file_unique_id="p", width=12, height=12)]
VIDEO = dict(file_id="mov", file_unique_id="v", width=12, height=12, duration=1)


@pytest_asyncio.fixture
async def cfg(tmp_path):
    settings = load_settings({
        "BOT_TOKEN": "123:fake", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
    })
    await migrate(settings.database_path)
    # Existing private users from before automatic audience enrollment.
    async with connect(settings.database_path) as db:
        await db.executemany("INSERT INTO users(telegram_id,created_at,updated_at) VALUES(?,?,?)",
                             [(uid, NOW.isoformat(), NOW.isoformat()) for uid in [10, 20, 30]])
        await db.execute("""INSERT INTO submissions(id,user_id,type,status,created_at,updated_at)
            SELECT -telegram_id,telegram_id,'news','sent',created_at,updated_at FROM users""")
    return settings


def event(n, text=None, *, uid=20, data=None, **kwargs):
    user = User(id=uid, first_name="Тест", is_bot=False)
    msg = Message(message_id=n, date=NOW, chat=Chat(id=uid, type="private"),
                  from_user=user, text=text, **kwargs)
    if data:
        return Update(update_id=n, callback_query=CallbackQuery(
            id=str(n), from_user=user, message=msg, chat_instance="test", data=data,
        ))
    return Update(update_id=n, message=msg)


async def step(cfg, n, text=None, *, member=True, **kwargs):
    _, reply = await persist_update(cfg, event(n, text, **kwargs), allowed=True,
                                    bank_member=member, now=NOW + timedelta(seconds=n))
    return reply


def button(reply, action):
    return next(b.callback_data for row in reply.keyboard.inline_keyboard
                for b in row if b.callback_data.endswith(":" + action))


@pytest.mark.asyncio
async def test_edit_reopen_and_confirm_without_recipients(cfg):
    await step(cfg, 1, OPEN)
    assert "пуст" in (await step(cfg, 2, SHOW)).text
    await step(cfg, 3, "Привет", entities=[dict(type="bold", offset=0, length=6)])
    await step(cfg, 4, photo=PHOTO, media_group_id="album")
    await step(cfg, 5, video=VIDEO, media_group_id="album")
    assert "поступает" in (await step(cfg, 6, SHOW)).text
    await migrate(cfg.database_path)
    preview = await step(cfg, 7, SHOW)
    bot = AsyncMock()
    await preview.preview.send(bot, 20)
    album = bot.send_media_group.await_args.kwargs["media"]
    assert [m.media for m in album] == ["pic", "mov"]
    assert album[0].caption == "Привет" and album[0].caption_entities[0].type == "bold"
    assert album[1].caption is None
    await step(cfg, 8, data=button(preview, "edit"))
    changed = await step(cfg, 9, "Новый текст")
    assert changed.preview.text == "Новый текст" and len(changed.preview.items) == 2
    assert "устарела" in (await step(cfg, 10, data=button(preview, "launch"))).text
    removal = await step(cfg, 11, data=button(changed, "remove"))
    removed = await step(cfg, 12, data=button(removal, "drop1"))
    await removed.preview.send(bot, 20)
    assert bot.send_video.await_args.kwargs["caption"] == "Новый текст"
    await step(cfg, 13, data=button(removed, "add"))
    await step(cfg, 14, photo=PHOTO)
    updated = await step(cfg, 15, SHOW)
    assert [item[2] for item in updated.preview.items] == ["mov", "pic"]
    confirm = await step(cfg, 16, data=button(updated, "launch"))
    test = button(confirm, "test")
    assert "0 сообщений" in (await step(cfg, 17, data=test)).text
    assert "закрыт" in (await step(cfg, 18, data=test)).text
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT state FROM campaigns") == [("tested",)]
        assert await db.execute_fetchall("SELECT count(*) FROM submissions WHERE id>0") == [(0,)]


@pytest.mark.asyncio
async def test_members_only_isolation_and_cancel(cfg):
    assert (await step(cfg, 1, OPEN, member=False, uid=10)).text == DENIED
    await step(cfg, 2, OPEN)
    await step(cfg, 3, "Текст")
    preview = await step(cfg, 4, SHOW)
    await step(cfg, 5, OPEN, uid=30)
    assert "устарела" in (await step(cfg, 6, data=button(preview, "edit"), uid=30)).text
    confirm = await step(cfg, 7, data=button(preview, "launch"))
    assert (await step(cfg, 8, data=button(confirm, "test"), member=False)).text == DENIED
    menu = await step(cfg, 9, "/menu", member=False)
    assert menu.text.startswith("<b>Добро пожаловать в чат-бот Консорциума робототехники</b>")
    assert menu.parse_mode == "HTML"
    assert OPEN not in {button.text for row in menu.keyboard.keyboard for button in row}
    await step(cfg, 10, OPEN)
    cancel = await step(cfg, 11, CANCEL)
    resumed = await step(cfg, 12, data=button(cancel, "show"))
    assert resumed.preview.text == "Текст"
    cancel = await step(cfg, 13, data=button(resumed, "cancel"))
    await step(cfg, 14, data=button(cancel, "discard"))
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT editor_id FROM campaigns") == [(30,)]


@pytest.mark.asyncio
async def test_limits_and_material_draft(cfg):
    await step(cfg, 1, "📰 Отправить новость")
    assert "текущий материал" in (await step(cfg, 2, OPEN)).text
    await step(cfg, 3, data="draft:confirm:1")
    await step(cfg, 4, OPEN)
    assert "4096" in (await step(cfg, 5, "a"*4097)).text
    await step(cfg, 6, "a"*1025)
    assert "1024" in (await step(cfg, 7, photo=PHOTO)).text
    preview = await step(cfg, 8, SHOW)
    await step(cfg, 9, data=button(preview, "edit"))
    await step(cfg, 10, "a"*1024)
    for n in range(11, 21):
        await step(cfg, n, photo=PHOTO)
    assert "Уже 10" in (await step(cfg, 21, video=VIDEO)).text
    assert len((await step(cfg, 22, SHOW)).preview.items) == 10


@pytest.mark.asyncio
async def test_poll_checks_membership_without_bank_url(cfg):
    bot = AsyncMock()
    bot.get_chat_member.side_effect = [SimpleNamespace(status=s) for s in ("left", "member", "member", "member", "member")]
    bot.get_updates.side_effect = [[event(1, "/menu", uid=10), event(2, "/menu"),
                                   event(3, OPEN), event(4, photo=PHOTO), event(5, SHOW)], RuntimeError("stop")]
    with pytest.raises(RuntimeError, match="stop"):
        await poll(bot, create_dispatcher(cfg), cfg)
    assert bot.get_chat_member.await_count == 5
    for call, access in zip(bot.send_message.await_args_list[:2], (False, True)):
        buttons = call.kwargs["reply_markup"].keyboard
        assert (OPEN in [b.text for row in buttons for b in row]) == access
    assert bot.send_photo.await_args.args == (20, "pic")
    assert all(c.args[0] in (10, 20) for c in bot.send_message.await_args_list)


PDF = dict(file_id="pdf", file_unique_id="doc1", file_name="План.pdf", mime_type="application/pdf")
PNG = dict(file_id="png", file_unique_id="doc2", file_name="Лого.png", mime_type="image/png")


@pytest.mark.asyncio
async def test_mixed_documents_preview_and_removal(cfg):
    await step(cfg, 1, OPEN)
    await step(cfg, 2, document=PDF, caption="План")
    await step(cfg, 3, photo=PHOTO)
    await step(cfg, 4, video=VIDEO)
    await step(cfg, 5, document=PNG)
    await migrate(cfg.database_path)
    preview = await step(cfg, 6, SHOW)
    bot = AsyncMock()
    await preview.preview.send(bot, 20)
    visual, documents = [call.kwargs["media"] for call in bot.send_media_group.await_args_list]
    assert [i.media for i in visual] == ["pic", "mov"]
    assert [i.media for i in documents] == ["pdf", "png"]
    assert all(i.type == "document" for i in documents)
    assert [i.caption for i in visual + documents] == ["План", None, None, None]
    choices = await step(cfg, 7, data=button(preview, "remove"))
    assert "№3 · План.pdf" in choices.keyboard.inline_keyboard[2][0].text
    reduced = await step(cfg, 8, data=button(choices, "dropdoc1"))
    assert [i.file_id for i in reduced.preview.items] == ["pic", "mov", "png"]
    await reduced.preview.send(bot, 20)
    bot.send_document.assert_awaited_once_with(20, "png")
    await step(cfg, 9, data=button(reduced, "edit"))
    edited = await step(cfg, 10, "Новый план")
    assert edited.preview.text == "Новый план" and edited.preview.items == reduced.preview.items
    cancel = await step(cfg, 11, CANCEL)
    await step(cfg, 12, data=button(cancel, "discard"))
    async with connect(cfg.database_path) as db:
        assert not await db.execute_fetchall("SELECT id FROM campaign_documents")


@pytest.mark.asyncio
async def test_document_only_and_shared_limit(cfg):
    await step(cfg, 1, OPEN)
    await step(cfg, 2, document=PNG, caption="Оригинал")
    preview = await step(cfg, 3, SHOW)
    bot = AsyncMock()
    await preview.preview.send(bot, 20)
    assert bot.send_document.await_args.args == (20, "png")
    assert bot.send_document.await_args.kwargs["caption"] == "Оригинал"
    bot.send_photo.assert_not_awaited()
    await step(cfg, 4, data=button(preview, "add"))
    for n in range(5, 14):
        await step(cfg, n, document=PDF, media_group_id="docs")
    assert "Уже 10" in (await step(cfg, 14, photo=PHOTO)).text
    group = await step(cfg, 15, SHOW)
    await group.preview.send(bot, 20)
    album = bot.send_media_group.await_args.kwargs["media"]
    assert len(album) == 10 and album[0].caption == "Оригинал"


def live_settings(cfg, ids=(30, 40)):
    from dataclasses import replace
    return replace(cfg, campaign_auto_audience=False, campaign_test_ids=frozenset(ids), contacts_enabled=True,
                   contact_consent_version="test-a", ad_consent_version="test-b")


async def register(cfg, uid, n):
    await step(cfg, n, "/start", uid=uid)
    await step(cfg, n+1, "Пропустить", uid=uid)


async def subscribe(cfg, uid, n):
    await step(cfg, n, "/subscribe", uid=uid)
    await step(cfg, n+1, uid=uid, contact=dict(phone_number="+10000000000", user_id=uid, first_name="Тест"))


async def launch(cfg, n, mixed=False):
    await step(cfg, n, OPEN)
    await step(cfg, n+1, "Материал")
    if mixed:
        await step(cfg, n+2, photo=PHOTO)
        await step(cfg, n+3, document=PDF)
    preview = await step(cfg, n+4, SHOW)
    confirm = await step(cfg, n+5, data=button(preview, "launch"))
    assert "24 часа" in confirm.text
    data = button(confirm, "send")
    assert "очередь" in (await step(cfg, n+6, data=data)).text
    assert "закрыт" in (await step(cfg, n+7, data=data)).text
    return confirm.text


def fake_bot():
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=30)
    bot.send_document.return_value = SimpleNamespace(message_id=31)
    bot.send_photo.return_value = SimpleNamespace(message_id=32)
    bot.get_chat_member.return_value = SimpleNamespace(status="member")
    return bot


async def tick(bot, cfg, n):
    import asyncio
    from app.services.intake import timestamp
    from app.services.mailings import process_one
    return await process_one(bot, cfg, timestamp(NOW + timedelta(seconds=n)), asyncio.Lock())


@pytest.mark.asyncio
async def test_real_test_audience_repeat_skip_and_conversion(cfg):
    cfg = live_settings(cfg, (20, 30, 40))
    await subscribe(cfg, 20, 1)
    await register(cfg, 30, 3)
    await register(cfg, 50, 5)
    result = await launch(cfg, 70)
    assert "Реклама — 1" in result and "подписаться — 1" in result
    bot = fake_bot()
    assert await tick(bot, cfg, 78)
    call = bot.send_message.await_args
    assert call.args[0] == 30 and "Материал" not in call.args[1]
    assert [row[0].text for row in call.kwargs["reply_markup"].keyboard] == [
        "Хочу получать предложения Консорциума", "Пропустить"]
    await step(cfg, 79, "Пропустить", uid=30)
    assert not await tick(bot, cfg, 135)
    assert await tick(bot, cfg, 136)
    assert bot.send_message.await_args.args == (20, "Материал")
    await tick(bot, cfg, 137)
    assert "Завершена" in bot.send_message.await_args.args[1]
    await launch(cfg, 140)
    await tick(bot, cfg, 148)
    assert bot.send_message.await_args.args[0] == 30
    await step(cfg, 149, uid=30, contact=dict(phone_number="+10000000000", user_id=30, first_name="Тест"))
    await tick(bot, cfg, 206)
    assert not await tick(bot, cfg, 208)
    assert await tick(bot, cfg, 209)
    assert bot.send_message.await_args.args == (30, "Материал")
    assert not any(c.args[0] == 50 for c in bot.send_message.await_args_list)
    assert sum(c.args == (30, "Материал") for c in bot.send_message.await_args_list) == 1


@pytest.mark.asyncio
async def test_busy_revoked_cancel_expire(cfg):
    cfg = live_settings(cfg)
    await subscribe(cfg, 30, 1)
    await step(cfg, 3, "📰 Отправить новость", uid=30)
    await launch(cfg, 70)
    bot = fake_bot()
    assert not await tick(bot, cfg, 100)
    await step(cfg, 101, data="draft:confirm:1", uid=30)
    assert not await tick(bot, cfg, 160)
    await step(cfg, 161, "/unsubscribe", uid=30)
    await tick(bot, cfg, 162)
    assert not any(c.args[0] == 30 for c in bot.send_message.await_args_list)
    await launch(cfg, 170)
    await tick(bot, cfg, 180)
    assert bot.send_message.await_args.args[0] == 30
    await step(cfg, 181, "Пропустить", uid=30)
    await launch(cfg, 182)
    denied = await step(cfg, 190, data="run:stop:3", uid=30)
    assert "недоступна" in denied.text
    stopped = await step(cfg, 191, data="run:stop:3")
    assert "Остановлена" in stopped.text
    await launch(cfg, 200)
    await tick(bot, cfg, 86606)
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM campaign_recipients ORDER BY id") == [
            ("skipped",), ("sent",), ("cancelled",), ("expired",)]


@pytest.mark.asyncio
async def test_campaign_mixed_retry_recovery_and_timeout(cfg):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage
    from app.database.mailings import recover

    cfg = live_settings(cfg)
    await subscribe(cfg, 30, 1)
    await launch(cfg, 70, mixed=True)
    bot = fake_bot()
    bot.send_document.side_effect = [
        TelegramRetryAfter(method=SendMessage(chat_id=30, text="x"), message="test", retry_after=5),
        SimpleNamespace(message_id=42),
    ]
    await tick(bot, cfg, 80)
    await tick(bot, cfg, 81)
    assert not await tick(bot, cfg, 85)
    await tick(bot, cfg, 86)
    assert bot.send_photo.await_count == 1 and bot.send_document.await_count == 2
    assert not bot.send_document.await_args.kwargs["caption"]
    await launch(cfg, 90)
    bot.send_message.side_effect = TimeoutError()
    await tick(bot, cfg, 98)
    await launch(cfg, 100)
    async with connect(cfg.database_path) as db:
        await db.execute("UPDATE campaign_recipients SET status='sending' WHERE campaign_id=3")
        await recover(db)
        assert await db.execute_fetchall("SELECT status FROM campaign_recipients ORDER BY id") == [
            ("sent",), ("unknown",), ("unknown",)]


@pytest.mark.asyncio
async def test_editor_dialog_and_one_minute_after_exit(cfg):
    cfg = live_settings(cfg, (20, 30, 40))
    await register(cfg, 20, 1)
    await register(cfg, 30, 4)
    await step(cfg, 6, "/admin", uid=10)
    await step(cfg, 7, OPEN, uid=30)
    await launch(cfg, 70)
    bot = fake_bot()
    await tick(bot, cfg, 136)
    assert bot.send_message.await_args.args[0] == 20
    assert not await tick(bot, cfg, 137)
    cancel = await step(cfg, 138, CANCEL, uid=30)
    await step(cfg, 139, data=button(cancel, "discard"), uid=30)
    assert not await tick(bot, cfg, 198)
    await tick(bot, cfg, 199)
    assert bot.send_message.await_args.args[0] == 30


@pytest.mark.asyncio
async def test_admin_in_menu_waits_until_return(cfg):
    from dataclasses import replace
    cfg = replace(live_settings(cfg), admin_ids=frozenset({30}))
    await subscribe(cfg, 30, 1)
    await step(cfg, 5, "/admin", uid=30)
    await launch(cfg, 70)
    bot = fake_bot()
    assert not await tick(bot, cfg, 99)
    await step(cfg, 100, "В меню", uid=30)
    assert not await tick(bot, cfg, 159)
    assert await tick(bot, cfg, 160)
    assert bot.send_message.await_args.args == (30, "Материал")


@pytest.mark.asyncio
async def test_unanswered_offer_replaced_and_late_signup(cfg):
    cfg = live_settings(cfg)
    await register(cfg, 30, 1)
    bot = fake_bot()
    await launch(cfg, 70)
    await tick(bot, cfg, 80)
    await launch(cfg, 81)
    await tick(bot, cfg, 90)
    assert bot.send_message.await_count == 2
    assert all(c.args[0] == 30 for c in bot.send_message.await_args_list)
    await step(cfg, 86500, uid=30, contact=dict(phone_number="+10000000000", user_id=30, first_name="Тест"))
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT is_subscribed FROM contacts") == [(1,)]
        assert not await db.execute_fetchall("SELECT 1 FROM campaign_recipients WHERE kind='ad'")


@pytest.mark.asyncio
async def test_forbidden_offer_does_not_leave_form_open(cfg):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage
    cfg = live_settings(cfg)
    await register(cfg, 30, 1)
    await launch(cfg, 70)
    bot = fake_bot()
    bot.send_message.side_effect = TelegramForbiddenError(method=SendMessage(chat_id=30, text="x"), message="Forbidden: bot was blocked by the user")
    await tick(bot, cfg, 80)
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM campaign_recipients") == [("blocked",)]
        assert await db.execute_fetchall("SELECT stage FROM contact_onboarding") == [("done",)]


@pytest.mark.asyncio
async def test_auto_audience_private_start_and_launch_snapshot(cfg):
    from dataclasses import replace
    cfg = replace(live_settings(cfg), campaign_auto_audience=True, campaign_test_ids=frozenset())
    await register(cfg, 30, 1)
    await step(cfg, 3, "/start", uid=30)
    await register(cfg, 50, 4)
    await subscribe(cfg, 50, 6)
    group = event(8, "/start", uid=70)
    group = Update(update_id=8, message=group.message.model_copy(update={"chat": Chat(id=-100123, type="supergroup")}))
    await persist_update(cfg, group, allowed=True, now=NOW)
    await step(cfg, 70, OPEN)
    await step(cfg, 71, "Материал")
    preview = await step(cfg, 72, SHOW)
    confirm = await step(cfg, 73, data=button(preview, "launch"))
    assert "Реклама — 1" in confirm.text and "подписаться — 1" in confirm.text
    await step(cfg, 74, data=button(confirm, "sendall"))
    await register(cfg, 60, 75)
    bot = fake_bot()
    await tick(bot, cfg, 77)
    await tick(bot, cfg, 78)
    assert bot.send_message.await_args_list[0].args[0] == 30
    assert "Материал" not in bot.send_message.await_args_list[0].args[1]
    assert bot.send_message.await_args_list[1].args == (50, "Материал")
    await step(cfg, 79, "/unsubscribe", uid=50)
    await step(cfg, 80, OPEN)
    await step(cfg, 81, "Второй материал")
    preview = await step(cfg, 82, SHOW)
    confirm = await step(cfg, 83, data=button(preview, "launch"))
    assert "подписаться — 3" in confirm.text
    await step(cfg, 84, data=button(confirm, "sendall"))
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall(
            "SELECT campaign_id,user_id,kind FROM campaign_recipients ORDER BY id"
        ) == [(1, 30, "invite"), (1, 50, "ad"), (2, 30, "invite"), (2, 50, "invite"), (2, 60, "invite")]


@pytest.mark.asyncio
async def test_auto_audience_block_and_return(cfg):
    from dataclasses import replace
    from app.database.mailings import audience
    from app.services.intake import timestamp
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    cfg = replace(live_settings(cfg), campaign_auto_audience=True, campaign_test_ids=frozenset())
    await register(cfg, 90, 1)
    await step(cfg, 70, OPEN)
    await step(cfg, 71, "Тест")
    preview = await step(cfg, 72, SHOW)
    confirm = await step(cfg, 73, data=button(preview, "launch"))
    await step(cfg, 74, data=button(confirm, "sendall"))
    bot = fake_bot()
    bot.send_message.side_effect = TelegramForbiddenError(method=SendMessage(chat_id=90, text="x"), message="Forbidden: bot was blocked by the user")
    await tick(bot, cfg, 75)
    async with connect(cfg.database_path) as db:
        assert not await audience(db, None, timestamp(NOW))
    await step(cfg, 76, "/start", uid=90)
    async with connect(cfg.database_path) as db:
        assert len(await audience(db, None, timestamp(NOW))) == 1


@pytest.mark.asyncio
async def test_launch_refreshes_audience_and_reports_actual_counts(cfg):
    from dataclasses import replace
    cfg = replace(live_settings(cfg), campaign_auto_audience=True, campaign_test_ids=frozenset())
    await register(cfg, 30, 1)
    await step(cfg, 70, OPEN)
    await step(cfg, 71, "Материал")
    preview = await step(cfg, 72, SHOW)
    confirm = await step(cfg, 73, data=button(preview, "launch"))
    assert "момент предпросмотра" in confirm.text and "1 чел." in confirm.text
    await subscribe(cfg, 30, 74)
    await register(cfg, 50, 76)
    result = await step(cfg, 78, data=button(confirm, "sendall"))
    assert "Получателей — 2" in result.text
    await register(cfg, 60, 79)
    bot = fake_bot()
    for n in (140, 141, 142):
        await tick(bot, cfg, n)
    status = await step(cfg, 143, data="run:view:1")
    assert "Аудитория при запуске — 2" in status.text
    assert "Реклама доставлена — 1" in status.text
    assert "Приглашений отправлено — 1" in status.text
    assert bot.send_message.await_args_list[0].args == (30, "Материал")
    assert bot.send_message.await_args_list[1].args[0] == 50


@pytest.mark.asyncio
async def test_first_start_required(cfg):
    for n, command in enumerate(("/subscribe", "/menu", OPEN, "/admin"), 1):
        assert "/start" in (await step(cfg, n, command, uid=80)).text
    async with connect(cfg.database_path) as db:
        assert not await db.execute_fetchall("SELECT 1 FROM users WHERE telegram_id=80")
    await register(cfg, 80, 10)
    assert "Для начала работы" not in (await step(cfg, 12, "/menu", uid=80)).text


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_command", ["/start", "/menu", "/cancel"])
async def test_exit_withdrawal(cfg, exit_command):
    cfg = live_settings(cfg)
    await subscribe(cfg, 30, 1)
    prompt = await step(cfg, 5, "/ask_unsubscribe", uid=30)
    confirm = next(b.callback_data for row in prompt.keyboard.inline_keyboard
                   for b in row if b.callback_data.startswith("contact:yes:"))
    await step(cfg, 6, exit_command, uid=30)
    reply = await step(cfg, 7, data=confirm, uid=30)
    assert "устарело" in reply.text
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT is_subscribed,withdrawal_token FROM contacts") == [(1, None)]


@pytest.mark.asyncio
async def test_second_invite_timeout(cfg):
    cfg = live_settings(cfg)
    await register(cfg, 30, 1)
    bot = fake_bot()
    await launch(cfg, 70)
    await tick(bot, cfg, 80)
    await launch(cfg, 81)
    bot.send_message.side_effect = TimeoutError()
    await tick(bot, cfg, 90)
    await step(cfg, 91, uid=30, contact=dict(phone_number="+10000000000", user_id=30, first_name="Тест"))
    async with connect(cfg.database_path) as db:
        assert await db.execute_fetchall("SELECT status FROM campaign_recipients ORDER BY id") == [
            ("sent",), ("unknown",)]


@pytest.mark.asyncio
async def test_partial_delivery_report(cfg):
    cfg = live_settings(cfg)
    await subscribe(cfg, 30, 1)
    await launch(cfg, 70, mixed=True)
    bot = fake_bot()
    bot.send_document.side_effect = TimeoutError()
    await tick(bot, cfg, 80)
    await tick(bot, cfg, 81)
    status = await step(cfg, 82, data="run:view:1")
    assert "Частично доставлено — 1" in status.text
    assert "Реклама доставлена — 0" in status.text
    assert bot.send_photo.await_count == 1
