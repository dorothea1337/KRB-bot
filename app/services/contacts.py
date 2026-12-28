"""Persist the voluntary contact flow in the intake transaction."""

import re
from dataclasses import dataclass

import aiosqlite
from aiogram.types import Contact, User

from app.config import Settings

SUBSCRIBE_LABEL = "🔔 Подписаться"
UNSUBSCRIBE_LABEL = "🔕 Отписаться"
SKIP_LABEL = "Пропустить"
PREFIX = "contact:"
PURPOSES = ("contact_processing", "advertising")


@dataclass(frozen=True)
class Step:
    stage: str
    note: str = ""
    confirmation: str = ""


async def _load(db: aiosqlite.Connection, user_id: int):
    async with db.execute(
        """SELECT stage, token, processing_version, advertising_version,
                  processing_event_id, advertising_event_id
           FROM contact_onboarding WHERE user_id = ?""",
        (user_id,),
    ) as cursor:
        return await cursor.fetchone()


async def _prepare(
    db: aiosqlite.Connection, settings: Settings, user: User, token: int, now: str
) -> Step:
    await db.execute(
        """INSERT INTO users (telegram_id,username,full_name,created_at,updated_at)
           VALUES (?,?,?,?,?) ON CONFLICT(telegram_id) DO NOTHING""",
        (user.id, user.username, user.full_name, now, now),
    )
    await db.execute(
        """INSERT INTO contact_onboarding (user_id,stage,token,processing_version,advertising_version)
           VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
               stage=excluded.stage, token=excluded.token,
               processing_version=excluded.processing_version, advertising_version=excluded.advertising_version,
               processing_event_id=NULL, advertising_event_id=NULL""",
        (user.id, "contact", token, settings.contact_consent_version, settings.ad_consent_version),
    )
    return Step("contact")


async def _event(db, user_id, purpose, action, version, now) -> int:
    async with db.execute(
        """INSERT INTO consent_events (user_id,purpose,action,document_version,occurred_at)
           VALUES (?,?,?,?,?) RETURNING id""",
        (user_id, purpose, action, version, now),
    ) as cursor:
        return (await cursor.fetchone())[0]


async def _close(db, user_id, now) -> None:
    await db.execute("UPDATE contact_onboarding SET stage='done' WHERE user_id=?", (user_id,))
    # Revoke any grants from a flow that never stored a contact.
    await db.execute(
        """INSERT INTO consent_events (user_id,purpose,action,document_version,occurred_at)
           SELECT user_id,purpose,'revoked',document_version,?
           FROM consent_events
           WHERE id IN (SELECT processing_event_id FROM contact_onboarding WHERE user_id=?
                        UNION SELECT advertising_event_id FROM contact_onboarding WHERE user_id=?)
             AND action='granted' AND NOT EXISTS (
                 SELECT 1 FROM contacts WHERE user_id=? AND is_subscribed=1
             ) AND id = (SELECT max(e.id) FROM consent_events e
                         WHERE e.user_id=consent_events.user_id AND e.purpose=consent_events.purpose)""",
        (now, user_id, user_id, user_id),
    )


async def handle(
    db: aiosqlite.Connection, settings: Settings, user: User, *, command: str | None,
    data: str, contact: Contact | None, token: int, now: str, has_draft: bool,
) -> Step | None:
    if command == "/ask_unsubscribe":
        async with db.execute(
            """UPDATE contacts SET withdrawal_token=? WHERE user_id=? AND is_subscribed=1
               RETURNING ad_consent_event_id""", (token, user.id),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return Step("done", "У вас нет активной подписки.")
        return Step("confirm", "Вы действительно хотите отписаться от информационных сообщений Консорциума?",
                    f"{row[0]}:{token}")
    if data.startswith(("contact:yes:", "contact:no:")):
        async with db.execute(
            """SELECT ad_consent_event_id,withdrawal_token FROM contacts
               WHERE user_id=? AND is_subscribed=1 AND withdrawal_token IS NOT NULL""", (user.id,),
        ) as cursor:
            row = await cursor.fetchone()
        if not row or data.split(":", 2)[2] != f"{row[0]}:{row[1]}":
            return Step("done", "Подтверждение устарело. Подписка не изменена.")
        await db.execute("UPDATE contacts SET withdrawal_token=NULL WHERE user_id=?", (user.id,))
        if data.startswith("contact:no:"):
            return Step("done", "Подписка сохранена.")
        command = "/unsubscribe"
    if command == "/unsubscribe":
        await db.execute(
            """UPDATE contact_notifications SET status='skipped'
               WHERE subscription_id=(SELECT ad_consent_event_id FROM contacts WHERE user_id=?)
                 AND kind='subscribed' AND status='pending'""", (user.id,),
        )
        await db.execute(
            """INSERT INTO contact_notifications (subscription_id,kind,chat_id,thread_id)
               SELECT n.subscription_id,'unsubscribed',n.chat_id,n.thread_id
               FROM contacts c JOIN contact_notifications n ON n.subscription_id=c.ad_consent_event_id
               WHERE c.user_id=? AND c.is_subscribed=1 AND n.kind='subscribed' AND n.status IN ('sent','in_flight','unknown')
               ON CONFLICT(subscription_id,kind) DO NOTHING""",
            (user.id,),
        )
        for purpose in PURPOSES:
            async with db.execute(
                """SELECT action,document_version FROM consent_events
                   WHERE user_id=? AND purpose=? ORDER BY id DESC LIMIT 1""",
                (user.id, purpose),
            ) as cursor:
                row = await cursor.fetchone()
            if row and row[0] == "granted":
                await _event(db, user.id, purpose, "revoked", row[1], now)
        await db.execute(
            "UPDATE contacts SET phone=NULL,is_subscribed=0,withdrawal_token=NULL,revoked_at=?,updated_at=? WHERE user_id=?",
            (now, now, user.id),
        )
        await _close(db, user.id, now)
        return Step("done", "Подписка отключена. Номер удалён из рабочей базы.")

    if not settings.contacts_enabled:
        if data.startswith(PREFIX) or command in ("/subscribe", "/skip_contact") or contact:
            return Step("done", "Сбор контактов сейчас отключён.")
        return None

    wants_draft = command in ("draft:news", "draft:info") or data in ("draft:news", "draft:info")
    if not (command in ("/start", "/menu", "/cancel", "/subscribe", "/skip_contact")
            or wants_draft or contact or data.startswith(PREFIX)):
        return None
    flow = await _load(db, user.id)
    if wants_draft and flow and flow[0] in ("processing", "advertising", "contact"):
        await _close(db, user.id, now)
        return None
    if command in ("/menu", "/cancel") and flow and flow[0] in ("processing", "advertising", "contact"):
        await _close(db, user.id, now)
        return Step("done", "Подписка пропущена.")
    if command == "/skip_contact":
        await _close(db, user.id, now)
        return Step("done", "Подписка пропущена.")
    if command == "/start" and not has_draft and (flow is None or flow[0] != "done"):
        if flow:
            await _close(db, user.id, now)
        return await _prepare(db, settings, user, token, now)
    if command == "/subscribe":
        if has_draft:
            return Step("notice", "Сначала отправьте или отмените текущий черновик.")
        async with db.execute("SELECT is_subscribed FROM contacts WHERE user_id=?", (user.id,)) as cursor:
            current = await cursor.fetchone()
        if current and current[0]:
            return Step("done", "Подписка уже активна. Для отзыва отправьте /unsubscribe.")
        if flow and flow[0] != "done":
            await _close(db, user.id, now)
        return await _prepare(db, settings, user, token, now)

    if not data.startswith(PREFIX) and not contact:
        return None
    if not flow:
        return Step("notice", "Сначала откройте «🔔 Подписаться».")
    stage, _, processing_version, advertising_version, processing_id, advertising_id = flow
    if stage == "done":
        return Step("notice", "Это действие больше недоступно.")
    if (processing_version, advertising_version) != (
        settings.contact_consent_version, settings.ad_consent_version,
    ):
        await _close(db, user.id, now)
        return Step("done", "Документы обновились. Начните подписку заново.")

    if contact:
        if stage != "contact" or processing_id is not None or advertising_id is not None:
            await _close(db, user.id, now)
            return Step("done", "Форма обновилась. Откройте «🔔 Подписаться» заново.")
        phone = re.sub(r"[() .-]", "", contact.phone_number)
        if contact.user_id != user.id or not re.fullmatch(r"\+?[0-9]{7,15}", phone):
            return Step("contact", "Нажмите кнопку и поделитесь своим контактом.")
        await db.execute(
            "UPDATE users SET username=?,full_name=?,updated_at=? WHERE telegram_id=?",
            (user.username, user.full_name, now, user.id),
        )
        processing_id = await _event(db, user.id, "contact_processing", "granted", processing_version, now)
        advertising_id = await _event(db, user.id, "advertising", "granted", advertising_version, now)
        await db.execute(
            """INSERT INTO contacts (user_id,phone,contact_consent_event_id,ad_consent_event_id,is_subscribed,updated_at)
               VALUES (?,?,?,?,1,?) ON CONFLICT(user_id) DO UPDATE SET
                   phone=excluded.phone,contact_consent_event_id=excluded.contact_consent_event_id,
                   ad_consent_event_id=excluded.ad_consent_event_id,is_subscribed=1,
                   updated_at=excluded.updated_at,revoked_at=NULL""",
            (user.id, phone, processing_id, advertising_id, now),
        )
        if settings.ad_contacts_topic_id is not None:
            await db.execute(
                """INSERT INTO contact_notifications (subscription_id,kind,chat_id,thread_id)
                   VALUES (?,'subscribed',?,?)""",
                (advertising_id, settings.storage_chat_id, settings.ad_contacts_topic_id),
            )
        await _close(db, user.id, now)
        return Step("done", "Вы подписались на предложения КРБ. Отозвать согласия можно командой /unsubscribe.")

    return Step("notice", "Форма обновилась. Откройте «🔔 Подписаться» заново.")
