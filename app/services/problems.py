"""Read-only views of failed or ambiguous editorial deliveries."""

from dataclasses import dataclass
from datetime import datetime

from app.config import Settings
from app.database.connection import connect
from app.services.telegram_links import editorial_message_url

PAGE_SIZE = 8
LABELS = {"news": "Новость", "info": "Инфоповод"}
PROBLEMS = {"failed": "Ошибка", "needs_review": "Требуется проверка"}
OP_KINDS = {"header": "Карточка", "single": "Сообщение", "album": "Альбом"}
OP_STATUSES = {
    "pending": "Ожидает", "in_flight": "В процессе", "sent": "Доставлено",
    "failed": "Ошибка", "ambiguous": "Результат неизвестен",
}
REASONS = {
    "TelegramBadRequest": "Telegram отклонил запрос",
    "TelegramForbiddenError": "Telegram запретил отправку",
    "TelegramNotFound": "Чат или сообщение недоступны",
    "TelegramRetryAfter": "Исчерпан лимит повторов после ограничения Telegram",
    "TelegramNetworkError": "Ответ Telegram не получен",
    "TelegramServerError": "Ошибка сервера Telegram, результат неизвестен",
    "incomplete_response": "Telegram вернул неполный или некорректный результат",
    "interrupted": "Процесс прервался до подтверждения результата",
    "invalid_operation": "Не хватает данных для операции доставки",
}


@dataclass(frozen=True)
class ProblemPage:
    entries: list[tuple[int, str]]
    more: bool


@dataclass(frozen=True)
class ProblemDetail:
    text: str
    editorial_url: str
    more: bool
    reviewable: list[tuple[int, int, str]]


async def list_problems(settings: Settings, page: int) -> ProblemPage:
    async with connect(settings.database_path) as db:
        rows = await db.execute_fetchall(
            """SELECT id, type, status, display_number FROM submissions
               WHERE status IN ('failed', 'needs_review')
               ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?""",
            (PAGE_SIZE + 1, page * PAGE_SIZE),
        )
    return ProblemPage(
        [(number, f"{display_number} · {LABELS[kind]} · {PROBLEMS[status]}")
         for number, kind, status, display_number in rows[:PAGE_SIZE]],
        len(rows) > PAGE_SIZE,
    )


async def problem_detail(settings: Settings, submission_id: int, page: int) -> ProblemDetail | None:
    async with connect(settings.database_path) as db:
        await db.execute("BEGIN")
        async with db.execute(
            """SELECT type, status, last_error_code, updated_at, target_chat_id,
                      target_thread_id, header_message_id, display_number
               FROM submissions WHERE id = ? AND status IN ('failed', 'needs_review')""",
            (submission_id,),
        ) as cursor:
            problem = await cursor.fetchone()
        if problem is None:
            return None
        operations = await db.execute_fetchall(
            """SELECT id, kind, status, attempts, error_code FROM delivery_ops
               WHERE submission_id = ? ORDER BY position LIMIT ? OFFSET ?""",
            (submission_id, PAGE_SIZE + 1, page * PAGE_SIZE),
        )

    kind, status, code, updated, chat, thread, header, display_number = problem
    local = datetime.fromisoformat(updated).astimezone(settings.timezone)
    reason = REASONS.get(code, code or "Причина не записана")
    rows = []
    for op_id, op_kind, op_status, attempts, op_code in operations[:PAGE_SIZE]:
        line = f"#{op_id} · {OP_KINDS[op_kind]} · {OP_STATUSES[op_status]} · попыток: {attempts}"
        if op_code:
            line += f"\n{REASONS.get(op_code, op_code)}"
        rows.append(line)
    header_text = (
        f"{LABELS[kind]} · {display_number}\n{PROBLEMS[status]}\n"
        f"Причина: {reason}\nОбновлено: {local:%d.%m.%Y %H:%M} {local:%Z}"
    )
    details = "\n\n".join(rows) if rows else "На этой странице нет операций."
    return ProblemDetail(
        f"{header_text}\n\nОперации доставки · страница {page + 1}\n{details}",
        editorial_message_url(chat, thread, header, settings.storage_chat_id),
        len(operations) > PAGE_SIZE,
        [(op_id, attempts, op_status) for op_id, _, op_status, attempts, _ in operations[:PAGE_SIZE]
         if op_status in {"failed", "ambiguous"}],
    )
