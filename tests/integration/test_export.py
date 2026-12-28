from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from openpyxl import load_workbook

from app.config import load_settings
from app.database.connection import connect
from app.database.migrate import migrate
from app.main import create_dispatcher
from app.services.export import build_exports, utc_bounds

MOSCOW = ZoneInfo("Europe/Moscow")
DAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def database(tmp_path):
    path = tmp_path / "test.sqlite3"
    await migrate(path)
    async with connect(path) as db:
        await db.executemany(
            """INSERT INTO submissions (id,type,status,created_at,updated_at,submitted_at,
                      target_chat_id,target_thread_id,header_message_id,author_name)
               VALUES (?,?,?,'now','now',?,-100123,2,42,?)""",
            [
                (1, "news", "sent", "2026-12-21T21:00:00.000000Z", "=1+1"),
                (2, "info", "sent", "2026-12-22T12:00:00Z", "Редактор"),
                (3, "news", "failed", "2026-12-22T20:59:59.999999Z", "Редактор"),
                (4, "news", "sent", "2026-12-22T21:00:00.000000Z", "Редактор"),
                (5, "news", "draft", None, "Редактор"),
            ],
        )
        await db.execute(
            """INSERT INTO submission_items (
                   submission_id,position,source_chat_id,source_message_id,content_type,text_content,
                   created_at,target_message_id,forward_origin_type,forward_origin_name,
                   forward_origin_username,forward_origin_message_id
               ) VALUES (1,1,1,1,'text',?,'now',43,'channel','Канал','krb_source',123)""",
            ("=1+1" + "я" * 34_000 + "\x01",),
        )
    return path


@pytest.mark.asyncio
async def test_export_filters_and_preserves_long_text_as_text(database, tmp_path):
    bounds = utc_bounds(DAY, DAY, MOSCOW)
    path, = build_exports(database, tmp_path, "news", False, bounds, MOSCOW, -100123, DAY)
    assert path.name == "news_2026-12-22.xlsx"
    with path.open("rb") as stream:
        book = load_workbook(stream)
        materials = book["Материалы"]
        assert materials["A2"].value == "KRB-0001"
        assert materials["E2"].value == "=1+1"
        assert materials["E2"].data_type == "s"
        assert materials["G2"].data_type == "s"
        assert "".join(materials[f"G{i}"].value for i in range(2, 5)) == "=1+1" + "я" * 34_000 + "�"
        assert materials["K2"].hyperlink.target == "https://t.me/c/123/2/42"
        assert "https://t.me/krb_source/123" in materials["L2"].value
        assert materials["L2"].hyperlink is None
        assert book["Вложения"]["F2"].hyperlink.target == "https://t.me/c/123/2/43"
        book.close()

    path, = build_exports(database, tmp_path, "news", True, bounds, MOSCOW, -100123, DAY)
    book = load_workbook(path)
    assert book["Материалы"]["A5"].value == "KRB-0003"
    book.close()
    path, = build_exports(database, tmp_path, "info", False, bounds, MOSCOW, -100123, DAY)
    book = load_workbook(path)
    assert [row[0].value for row in book["Материалы"].iter_rows(min_row=2)] == ["KRB-0002"]
    book.close()


@pytest.mark.asyncio
async def test_export_part_limit_and_empty_file(database, tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.export.MAX_MATERIALS", 1)
    parts = build_exports(database, tmp_path, "news", True, None, MOSCOW, -100123, DAY)
    assert len(parts) == 3
    path, = build_exports(
        database, tmp_path, "info", False, utc_bounds(date(2025, 1, 1), date(2025, 1, 1), MOSCOW),
        MOSCOW, -100123, DAY,
    )
    book = load_workbook(path)
    assert book["Материалы"].max_row == 1
    assert book["Вложения"].max_row == 1
    book.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [True, False])
async def test_direct_export_callback_checks_role(database, admin):
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(database),
    })
    user_id = 10 if admin else 20
    user = User(id=user_id, is_bot=False, first_name="Тест")
    message = Message(
        message_id=1, date=NOW, chat=Chat(id=user_id, type="private"), from_user=user,
    )
    query = CallbackQuery(
        id="test", from_user=user, message=message, chat_instance="test", data="admin:export:news:sent:any",
    )
    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        dispatcher = create_dispatcher(settings)
        await dispatcher.feed_update(bot, Update(update_id=1, callback_query=query))
        await dispatcher.emit_shutdown()
        methods = [call.args[1] for call in request.await_args_list]
    assert isinstance(methods[0], AnswerCallbackQuery)
    assert [isinstance(method, SendDocument) for method in methods].count(True) == int(admin)
    if admin:
        document = next(method for method in methods if isinstance(method, SendDocument))
        assert document.reply_markup.is_persistent
        assert document.reply_markup.keyboard[-1][0].text == "В меню"
    else:
        assert methods[0].show_alert is True
    async with connect(database) as db:
        assert await db.execute_fetchall("SELECT result FROM admin_audit ORDER BY id") == (
            [("requested",), ("sent",)] if admin else []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_status,expected_url", [
    ("sent", "https://t.me/c/123/2/50"), ("ambiguous", None),
])
async def test_export_links_to_confirmed_album_without_individual_ids(
    database, tmp_path, operation_status, expected_url,
):
    async with connect(database) as db:
        await db.executemany(
            """INSERT INTO submission_items (
                   id,submission_id,position,source_chat_id,source_message_id,content_type,media_group_id,created_at
               ) VALUES (?,1,?,1,?,'photo','album','now')""",
            [(2, 2, 2), (3, 3, 3), (4, 4, 4)],
        )
        await db.execute(
            """INSERT INTO delivery_ops (
                   id,submission_id,position,kind,status,updated_at,returned_message_ids_json
               ) VALUES (1,1,1,'album',?,'now',?)""",
            (operation_status, "[50,51,52]" if expected_url else "[50]"),
        )
        await db.executemany(
            "INSERT INTO delivery_op_items (op_id,item_id,position) VALUES (1,?,?)",
            [(2, 1), (3, 2), (4, 3)],
        )
    path, = build_exports(
        database, tmp_path, "news", False, utc_bounds(DAY, DAY, MOSCOW), MOSCOW, -100123, DAY,
    )
    book = load_workbook(path)
    attachments = book["Вложения"]
    for row in (5, 6, 7):
        cell = attachments[f"F{row}"]
        assert (cell.hyperlink.target if cell.hyperlink else None) == expected_url
    book.close()


@pytest.mark.asyncio
async def test_admin_export_keyboard_and_period_have_navigation(database):
    settings = load_settings({
        "BOT_TOKEN": "123:synthetic_example", "ADMIN_IDS": "10", "ACCESS_MODE": "open",
        "STORAGE_CHAT_ID": "-100123", "NEWS_TOPIC_ID": "1", "INFO_TOPIC_ID": "2",
        "SYSTEM_TOPIC_ID": "3", "DATABASE_PATH": str(database),
    })
    user = User(id=10, is_bot=False, first_name="Тест")
    message = Message(
        message_id=1, date=NOW, chat=Chat(id=10, type="private"), from_user=user, text="⚙️ Админ-меню",
    )

    async with Bot(settings.bot_token) as bot:
        request = AsyncMock(return_value=True)
        bot.session.make_request = request
        dispatcher = create_dispatcher(settings)
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        await dispatcher.feed_update(bot, Update(update_id=2, message=message.model_copy(update={
            "text": "📥 Выгрузить инфоповоды",
        })))
        await dispatcher.feed_update(bot, Update(update_id=3, callback_query=CallbackQuery(
            id="test", from_user=user, message=message, chat_instance="test", data="admin:export:info:sent",
        )))
        methods = [call.args[1] for call in request.await_args_list if isinstance(call.args[1], SendMessage)]

    assert methods[0].reply_markup.keyboard[-1][0].text == "В меню"
    assert methods[1].reply_markup.inline_keyboard[-1][0].text == "Назад"
    assert methods[2].reply_markup.inline_keyboard[-1][0].text == "Назад"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["news", "info"])
async def test_moscow_midnight_export(database, tmp_path, kind):
    moments = [
        "2026-12-21T20:59:59.999999Z", "2026-12-21T21:00:00.000000Z",
        "2026-12-22T20:59:59.999999Z", "2026-12-22T21:00:00.000000Z",
    ]
    async with connect(database) as db:
        await db.executemany(
            """INSERT INTO submissions(id,type,status,created_at,updated_at,submitted_at,
                target_chat_id,target_thread_id,header_message_id,author_name)
                VALUES(?,?,?,'now','now',?,-100123,2,42,?)""",
            [(i, kind, "failed" if i == 13 else "sent", moment, f"edge-{i}")
             for i, moment in enumerate(moments, 11)],
        )
    for include_errors in (False, True):
        path, = build_exports(database, tmp_path, kind, include_errors, utc_bounds(DAY, DAY, MOSCOW),
                              MOSCOW, -100123, DAY)
        assert path.name.startswith(kind + "_")
        book = load_workbook(path)
        sheet = book["Материалы"]
        rows = [r for r in sheet.iter_rows(min_row=2) if str(r[4].value).startswith("edge-")]
        assert [r[4].value for r in rows] == (["edge-12", "edge-13"] if include_errors else ["edge-12"])
        assert rows[0][2].value == datetime(2026, 12, 22)
        assert rows[0][10].hyperlink.target == "https://t.me/c/123/2/42"
        if include_errors:
            assert rows[0][9].value != rows[1][9].value
        book.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r", "\x00", "\x01"])
async def test_xlsx_user_prefixes(database, tmp_path, prefix):
    value = prefix + "1+1"
    async with connect(database) as db:
        await db.execute("UPDATE submissions SET author_name=? WHERE id=1", (value,))
        await db.execute("UPDATE submission_items SET text_content=?,file_name=? WHERE submission_id=1",
                         (value, value))
    path, = build_exports(database, tmp_path, "news", False, None, MOSCOW, -100123, DAY)
    book = load_workbook(path)
    expected = "�1+1" if prefix in ("\x00", "\x01") else value
    # При разборе XML одиночный CR может нормализоваться в LF.
    for cell in (book["Материалы"]["E2"], book["Материалы"]["G2"],
                 book["Вложения"]["D2"], book["Вложения"]["E2"]):
        assert cell.data_type == "s"
        if prefix == "\r":
            assert cell.value in ("\r1+1", "\n1+1")
        else:
            assert cell.value == expected
        assert cell.hyperlink is None
    assert all(c.data_type != "f" for sheet in book for row in sheet for c in row)
    book.close()
