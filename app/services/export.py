"""Read a consistent SQLite snapshot and write bounded XLSX parts."""

import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.cell_range import CellRange

from app.database.subscribers import ACTIVE_CONTACTS
from app.services.telegram_links import editorial_message_url

MAX_MATERIALS = 10_000
MAX_ITEMS = 100_000
MAX_BYTES = 20 * 1024 * 1024
CELL_TEXT = 16_000
INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
TITLES = {"news": "Новость", "info": "Инфоповод"}
STATUSES = {
    "pending": "В очереди", "sending": "Доставляется", "sent": "Доставлен",
    "failed": "Ошибка", "needs_review": "Требуется проверка",
}
MATERIAL_COLUMNS = (
    "Номер", "Тип", "Дата подачи (МСК)", "Дата доставки (МСК)", "Автор", "Telegram username",
    "Текст / подписи", "Количество сообщений", "Типы вложений", "Статус доставки",
    "Материал в Telegram", "Источники",
)
ITEM_COLUMNS = (
    "Номер заявки", "Порядок", "Тип", "Текст / подпись", "Имя файла",
    "Сообщение или альбом в Telegram", "Источник",
)


def utc_bounds(start: date, end: date, zone: ZoneInfo) -> tuple[str, str]:
    if start > end:
        raise ValueError("Начало периода должно быть раньше окончания или совпадать с ним.")

    def boundary(day: date) -> str:
        return datetime.combine(day, datetime.min.time(), zone).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    return boundary(start), boundary(end + timedelta(days=1))


def _local(value: str | None, zone: ZoneInfo) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(zone).replace(tzinfo=None)


def _source(item: sqlite3.Row) -> str:
    values = [item["forward_origin_name"], item["forward_origin_username"]]
    if item["forward_origin_type"] == "channel" and values[1] and item["forward_origin_message_id"]:
        values.append(f"https://t.me/{values[1]}/{item['forward_origin_message_id']}")
    return " · ".join(value for value in dict.fromkeys(values) if value)


def _cell(sheet, value, *, link=False, bold=False):
    cell = WriteOnlyCell(sheet)
    if isinstance(value, str):
        clean = INVALID_XML.sub("�", value)
        cell.value = clean
        cell.data_type = "s"
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        if link and clean:
            cell.hyperlink = clean
            cell.style = "Hyperlink"
    else:
        cell.value = value
        if isinstance(value, datetime):
            cell.number_format = "dd.mm.yyyy hh:mm:ss"
    if bold:
        cell.font = Font(bold=True)
    return cell


def _sheet(book, title, columns, widths):
    sheet = book.create_sheet(title)
    sheet.freeze_panes = "A2"
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.append([_cell(sheet, value, bold=True) for value in columns])
    return sheet


def _append(sheet, values, link_index):
    sheet.append([_cell(sheet, value, link=index == link_index) for index, value in enumerate(values)])


def _chunks(value: str):
    return [value[index:index + CELL_TEXT] for index in range(0, len(value), CELL_TEXT)] or [""]


def _write_book(db, path, ids, zone, bank_id) -> bool:
    book = Workbook(write_only=True)
    material = _sheet(book, "Материалы", MATERIAL_COLUMNS, (14, 14, 22, 22, 24, 21, 65, 17, 26, 22, 38, 40))
    attachments = _sheet(book, "Вложения", ITEM_COLUMNS, (14, 12, 16, 65, 30, 38, 40))
    material_count = attachment_count = 1
    for submission_id in ids:
        row = db.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        items = db.execute(
            """SELECT i.*,
                      CASE WHEN o.kind = 'album' AND o.status = 'sent'
                            AND json_valid(o.returned_message_ids_json)
                           THEN json_extract(o.returned_message_ids_json, '$[0]')
                      END AS album_message_id
               FROM submission_items i
               LEFT JOIN delivery_op_items l ON l.item_id = i.id
               LEFT JOIN delivery_ops o ON o.id = l.op_id AND o.submission_id = i.submission_id
               WHERE i.submission_id = ? ORDER BY i.position""",
            (submission_id,),
        ).fetchall()
        number = f"KRB-{submission_id:04d}"
        texts = _chunks("\n\n".join(item["text_content"] for item in items if item["text_content"]))
        sources = _chunks("\n".join(dict.fromkeys(source for item in items if (source := _source(item)))))
        for index in range(max(len(texts), len(sources))):
            if index:
                prefix = (f"{number} · часть {index + 1}", None, None, None, None, None)
                suffix = (None, None, None, None)
            else:
                prefix = (
                    number, TITLES[row["type"]], _local(row["submitted_at"], zone), _local(row["sent_at"], zone),
                    row["author_name"], f"@{row['author_username']}" if row["author_username"] else None,
                )
                suffix = (
                    len(items), ", ".join(dict.fromkeys(item["content_type"] for item in items)),
                    STATUSES[row["status"]],
                    editorial_message_url(row["target_chat_id"], row["target_thread_id"], row["header_message_id"], bank_id),
                )
            text = texts[index] if index < len(texts) else ""
            if index == 0 and not text and items:
                text = "Вложения: " + suffix[1]
            _append(material, (*prefix, text, *suffix, sources[index] if index < len(sources) else ""), 10)
            material_count += 1
        for item in items:
            for index, part in enumerate(_chunks(item["text_content"] or "")):
                position = item["position"] if not index else f"{item['position']} · часть {index + 1}"
                _append(attachments, (
                    number, position, item["content_type"], part, item["file_name"] if not index else None,
                    editorial_message_url(
                        row["target_chat_id"], row["target_thread_id"],
                        item["target_message_id"] or item["album_message_id"], bank_id,
                    ) if not index else "", _source(item) if not index else "",
                ), 5)
                attachment_count += 1
    material.auto_filter.ref = CellRange(min_col=1, min_row=1, max_col=len(MATERIAL_COLUMNS), max_row=material_count).coord
    attachments.auto_filter.ref = CellRange(min_col=1, min_row=1, max_col=len(ITEM_COLUMNS), max_row=attachment_count).coord
    book.save(path)
    return path.stat().st_size <= MAX_BYTES and attachment_count - 1 <= MAX_ITEMS


def build_exports(
    database: Path, folder: Path, kind: str, include_errors: bool, bounds: tuple[str, str] | None,
    zone: ZoneInfo, bank_id: int, today: date,
) -> list[Path]:
    if kind not in TITLES:
        raise ValueError("Неизвестный вид выгрузки.")
    prefix = f"{kind}_{today.isoformat()}"
    files = []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        statuses = tuple(STATUSES) if include_errors else ("sent",)
        placeholders = ",".join("?" for _ in statuses)
        period = "AND submitted_at >= ? AND submitted_at < ?" if bounds else ""
        rows = db.execute(
            f"""SELECT id, (SELECT count(*) FROM submission_items WHERE submission_id = s.id) AS item_count
               FROM submissions s WHERE type = ? AND status IN ({placeholders}) {period}
               ORDER BY submitted_at, id""",
            (kind, *statuses, *(bounds or ())),
        )

        def write_parts(ids: list[int]) -> None:
            path = folder / f"{prefix}_part{len(files) + 1:02d}.xlsx"
            if _write_book(db, path, ids, zone, bank_id):
                files.append(path)
                return
            path.unlink()
            if len(ids) <= 1:
                raise ValueError("Один материал превышает лимит части XLSX.")
            midpoint = len(ids) // 2
            write_parts(ids[:midpoint])
            write_parts(ids[midpoint:])

        ids = []
        items = 0
        for row in rows:
            if ids and (len(ids) >= MAX_MATERIALS or items + row["item_count"] > MAX_ITEMS):
                write_parts(ids)
                ids, items = [], 0
            ids.append(row["id"])
            items += row["item_count"]
        if ids or not files:
            write_parts(ids)
    if len(files) == 1:
        files[0] = files[0].rename(folder / f"{prefix}.xlsx")
    return files


def build_contact_exports(database: Path, folder: Path, zone: ZoneInfo, today: date) -> list[Path]:
    columns = (
        "Имя", "Username", "Telegram ID", "Телефон", "Обработка данных (МСК)",
        "Версия согласия на обработку", "Подписка на рекламу (МСК)", "Версия согласия на рекламу",
        "Статус подписки", "Статус Telegram",
    )
    files = []

    def write_part(rows):
        book = Workbook(write_only=True)
        sheet = _sheet(book, "Рекламные контакты", columns, (32, 24, 22, 22, 30, 34, 32, 34, 24, 32))
        for name, username, user_id, phone, processed, processing, signed, advertising, blocked in rows:
            _append(sheet, (
                name, f"@{username}" if username else "", str(user_id), phone,
                _local(processed, zone), processing, _local(signed, zone), advertising,
                "Активна", "🔴 Заблокировал бота" if blocked else "🟢 Доступен",
            ), None)
        sheet.auto_filter.ref = f"A1:J{len(rows) + 1}"
        path = folder / f"contacts_{today.isoformat()}_{len(files)+1:02d}.xlsx"
        book.save(path)
        if path.stat().st_size <= MAX_BYTES:
            files.append(path)
            return
        path.unlink()
        if len(rows) <= 1:
            raise ValueError("Превышен лимит размера XLSX")
        middle = len(rows) // 2
        write_part(rows[:middle])
        write_part(rows[middle:])

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("BEGIN")
        cursor = db.execute(
            "WITH active AS (" + ACTIVE_CONTACTS + """)
            SELECT active.*,coalesce(r.blocked,0)
            FROM active LEFT JOIN campaign_audience r ON r.user_id=active.user_id
            ORDER BY active.user_id"""
        )
        while rows := cursor.fetchmany(MAX_MATERIALS):
            write_part(rows)
        if not files:
            write_part([])
    return files
