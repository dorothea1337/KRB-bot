"""Administrative counts from a single snapshot of the submissions table."""

from collections import Counter
from datetime import datetime, timedelta

from app.config import Settings
from app.database.connection import connect
from app.services.export import utc_bounds


async def summary_text(settings: Settings, now: datetime | None = None) -> str:
    local_now = (now or datetime.now(settings.timezone)).astimezone(settings.timezone)
    today = local_now.date()
    week, tomorrow = utc_bounds(today - timedelta(days=6), today, settings.timezone)
    month, _ = utc_bounds(today - timedelta(days=29), today, settings.timezone)
    async with connect(settings.database_path) as db:
        rows = await db.execute_fetchall(
            """SELECT type, status, count(*),
                      sum(CASE WHEN sent_at >= ? AND sent_at < ? THEN 1 ELSE 0 END),
                      sum(CASE WHEN sent_at >= ? AND sent_at < ? THEN 1 ELSE 0 END),
                      max(sent_at)
               FROM submissions
               WHERE status IN ('pending', 'sending', 'failed', 'needs_review', 'sent')
               GROUP BY type, status""",
            (week, tomorrow, month, tomorrow),
        )
    counts = Counter()
    delivered = {}
    last = None
    for kind, status, count, last_week, last_month, sent_at in rows:
        counts[status] += count
        if status == "sent":
            delivered[kind] = last_week, last_month
            if sent_at:
                when = datetime.fromisoformat(sent_at)
                last = when if last is None else max(last, when)
    news_7, news_30 = delivered.get("news", (0, 0))
    info_7, info_30 = delivered.get("info", (0, 0))
    last_text = f"{last.astimezone(settings.timezone):%d.%m.%Y %H:%M} МСК" if last else "Пока нет"
    return (
        "📊 Сводка доставки\n\n"
        "Доставлено за 7 / 30 календарных дней\n"
        f"Новости: {news_7} / {news_30}\n"
        f"Инфоповоды: {info_7} / {info_30}\n\n"
        f"В очереди: {counts['pending']}\n"
        f"В доставке: {counts['sending']}\n"
        f"С ошибкой: {counts['failed']}\n"
        f"Требуют проверки: {counts['needs_review']}\n\n"
        f"Последняя успешная доставка: {last_text}"
    )
