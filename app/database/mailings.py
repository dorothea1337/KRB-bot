"""Campaign snapshots, dialog gates and delivery checkpoints."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.database.campaigns import Attachment, Draft, media
from app.database.subscribers import ACTIVE_CONTACTS


@dataclass(frozen=True)
class Job:
    id: int
    campaign_id: int
    user_id: int
    kind: str
    part: int
    attempts: int
    draft: Draft
    items: list[Attachment]


def after(now: str, seconds: int) -> str:
    value = datetime.fromisoformat(now) + timedelta(seconds=seconds)
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


async def one(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return await cursor.fetchone()


async def busy(db, uid: int) -> bool:
    # An unanswered automatic offer can be superseded by the next campaign.
    row = await one(db, """SELECT
        EXISTS(SELECT 1 FROM submissions WHERE user_id=?1 AND status='draft') OR
        EXISTS(SELECT 1 FROM campaigns WHERE editor_id=?1 AND state NOT IN ('paused','tested')) OR
        EXISTS(SELECT 1 FROM contact_onboarding WHERE user_id=?1 AND stage<>'done' AND token>=0) OR
        EXISTS(SELECT 1 FROM contacts WHERE user_id=?1 AND withdrawal_token IS NOT NULL) OR
        EXISTS(SELECT 1 FROM campaign_dialogs WHERE user_id=?1 AND admin_open=1)""", (uid,))
    return bool(row[0])


async def waiting(db, uid: int, now: str) -> bool:
    return await busy(db, uid) or bool(await one(
        db, "SELECT 1 FROM campaign_dialogs WHERE user_id=? AND available_at>?", (uid, now),
    ))


async def consent(db, uid: int) -> int | None:
    row = await one(db, """SELECT ad_consent_event_id FROM contacts WHERE user_id=?
        AND EXISTS (""" + ACTIVE_CONTACTS + " AND c.user_id=?)", (uid, uid))
    return row[0] if row else None


async def mark_blocked(db, uid: int) -> None:
    # Для прежних подписчиков запись аудитории могла отсутствовать.
    await db.execute("""INSERT INTO campaign_audience(user_id)
        SELECT user_id FROM contacts WHERE user_id=? AND is_subscribed=1
        ON CONFLICT DO NOTHING""", (uid,))
    await db.execute("UPDATE campaign_audience SET blocked=1 WHERE user_id=? AND blocked=0", (uid,))


async def register_start(db, user, now):
    await db.execute("""INSERT INTO users(telegram_id,username,full_name,created_at,updated_at)
        VALUES(?,?,?,?,?) ON CONFLICT(telegram_id) DO NOTHING""",
        (user.id, user.username, user.full_name, now, now))
    await db.execute("""INSERT INTO campaign_audience(user_id) VALUES(?)
        ON CONFLICT(user_id) DO UPDATE SET blocked=0""", (user.id,))


async def audience(db, ids, now):
    # None selects automatic enrollment. An empty set never means "everyone".
    if ids is None:
        return await db.execute_fetchall(
            """WITH active AS (""" + ACTIVE_CONTACTS + """)
            SELECT r.user_id, CASE WHEN a.user_id IS NOT NULL THEN c.ad_consent_event_id END,
                (coalesce(d.admin_open,0)=1 OR coalesce(d.available_at>?,0)
                 OR c.withdrawal_token IS NOT NULL
                 OR EXISTS(SELECT 1 FROM submissions WHERE user_id=r.user_id AND status='draft')
                 OR EXISTS(SELECT 1 FROM campaigns WHERE editor_id=r.user_id AND state NOT IN ('paused','tested'))
                 OR EXISTS(SELECT 1 FROM contact_onboarding WHERE user_id=r.user_id AND stage<>'done' AND token>=0))
            FROM campaign_audience r
            LEFT JOIN active a ON a.user_id=r.user_id
            LEFT JOIN contacts c ON c.user_id=r.user_id
            LEFT JOIN campaign_dialogs d ON d.user_id=r.user_id
            WHERE r.blocked=0 ORDER BY r.user_id""", (now,),
        )
    rows = []
    for uid in sorted(ids):
        if await one(db, """SELECT 1 FROM users u LEFT JOIN campaign_audience r ON r.user_id=u.telegram_id
            WHERE u.telegram_id=? AND coalesce(r.blocked,0)=0""", (uid,)):
            rows.append((uid, await consent(db, uid), await waiting(db, uid, now)))
    return rows


async def launch(db, campaign_id, ids, now):
    await db.execute("INSERT INTO campaign_runs(campaign_id,started_at,expires_at) VALUES(?,?,?)",
                     (campaign_id, now, after(now, 86400)))
    rows = await audience(db, ids, now)
    await db.executemany(
        "INSERT INTO campaign_recipients(campaign_id,user_id,kind,consent_id) VALUES(?,?,?,?)",
        [(campaign_id, uid, "ad" if grant else "invite", grant) for uid, grant, _ in rows],
    )
    return len(rows)


async def finish_dialog(db, uid, now, was_busy, admin, previous_invite):
    if admin is not None:
        await db.execute("""INSERT INTO campaign_dialogs(user_id,admin_open) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET admin_open=excluded.admin_open""", (uid, admin))
    still_open = previous_invite and await one(
        db, "SELECT 1 FROM contact_onboarding WHERE user_id=? AND stage='contact' AND token=?",
        (uid, -previous_invite),
    )
    if (was_busy or (previous_invite and not still_open)) and not await busy(db, uid):
        await db.execute("""INSERT INTO campaign_dialogs(user_id,available_at) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET available_at=excluded.available_at""", (uid, after(now, 60)))
    if not previous_invite or still_open:
        return
    await db.execute("UPDATE campaign_dialogs SET invitation_id=NULL WHERE user_id=?", (uid,))
    grant = await consent(db, uid)
    if grant:
        await db.execute("""INSERT INTO campaign_recipients(campaign_id,user_id,kind,consent_id)
            SELECT i.campaign_id,i.user_id,'ad',? FROM campaign_recipients i
            JOIN campaign_runs r ON r.campaign_id=i.campaign_id
            WHERE i.id=? AND i.user_id=? AND i.kind='invite' AND i.status='sent'
              AND r.stopped_at IS NULL AND r.expires_at>?
            ON CONFLICT DO NOTHING""", (grant, previous_invite, uid, now))
        await db.execute("""UPDATE campaign_runs SET report_status='pending',report_after=NULL
            WHERE campaign_id=(SELECT campaign_id FROM campaign_recipients WHERE id=?)
              AND stopped_at IS NULL AND expires_at>?""", (previous_invite, now))


async def remember_offer(db, job, settings):
    await db.execute("""INSERT INTO contact_onboarding(user_id,stage,token,processing_version,advertising_version)
        VALUES(?,'contact',?,?,?) ON CONFLICT(user_id) DO UPDATE SET
        stage='contact',token=excluded.token,processing_version=excluded.processing_version,
        advertising_version=excluded.advertising_version,processing_event_id=NULL,advertising_event_id=NULL""",
        (job.user_id, -job.id, settings.contact_consent_version, settings.ad_consent_version))
    await db.execute("""INSERT INTO campaign_dialogs(user_id,invitation_id) VALUES(?,?)
        ON CONFLICT(user_id) DO UPDATE SET invitation_id=excluded.invitation_id""", (job.user_id, job.id))


async def expire(db, now):
    await db.execute("""UPDATE campaign_recipients SET status='expired' WHERE status='pending'
        AND campaign_id IN (SELECT campaign_id FROM campaign_runs WHERE expires_at<=?)""", (now,))


async def stop(db, cid, editor, now):
    result = await db.execute("""UPDATE campaign_runs SET stopped_at=? WHERE campaign_id=?
        AND stopped_at IS NULL AND expires_at>? AND campaign_id IN
        (SELECT id FROM campaigns WHERE editor_id=?)""", (now, cid, now, editor))
    if result.rowcount:
        await db.execute("""UPDATE campaign_recipients SET status='cancelled'
            WHERE campaign_id=? AND status='pending'""", (cid,))


async def stats(db, cid, editor, now):
    run = await one(db, """SELECT r.stopped_at,r.expires_at FROM campaign_runs r
        JOIN campaigns c ON c.id=r.campaign_id WHERE c.editor_id=? AND c.id=?""", (editor, cid))
    if not run:
        return None
    rows = await db.execute_fetchall("""SELECT kind,status,count(*) FROM campaign_recipients
        WHERE campaign_id=? GROUP BY kind,status""", (cid,))
    counts = {(kind, status): n for kind, status, n in rows}

    def total(*states):
        return sum(n for (_, status), n in counts.items() if status in states)

    new = await one(db, """SELECT count(*) FROM campaign_recipients a JOIN campaign_recipients i
        ON a.campaign_id=i.campaign_id AND a.user_id=i.user_id
        WHERE a.kind='ad' AND i.kind='invite' AND a.campaign_id=?""", (cid,))
    partial = await one(db, """SELECT count(*) FROM campaign_recipients
        WHERE campaign_id=? AND part>0 AND status NOT IN ('sent','pending','sending')""", (cid,))
    pending = total("pending", "sending")
    state = "Остановлена" if run[0] else "Выполняется" if pending else "Завершена"
    recipients = await one(db, "SELECT count(DISTINCT user_id) FROM campaign_recipients WHERE campaign_id=?", (cid,))
    text = (f"📢 Рассылка №{cid} · {state}\n"
            f"Аудитория при запуске — {recipients[0]} чел.\n"
            f"Реклама доставлена — {counts.get(('ad','sent'), 0)}\n"
            f"Частично доставлено — {partial[0]}\n"
            f"Приглашений отправлено — {counts.get(('invite','sent'), 0)}\n"
            f"Подписок через приглашение — {new[0]}\nОжидают отправки — {pending}\n"
            f"Пропущено — {total('cancelled','skipped','expired')}\n"
            f"Блокировки — {total('blocked')} · Ошибки — {total('failed')}\n"
            f"Нужна сверка — {total('unknown')}")
    return text, bool(not run[0] and run[1] > now)


async def recover(db):
    await db.execute("""UPDATE campaign_dialogs SET invitation_id=NULL WHERE invitation_id IN
        (SELECT id FROM campaign_recipients WHERE kind='invite' AND status='sending')""")
    await db.execute("UPDATE campaign_recipients SET status='unknown' WHERE status='sending'")
    await db.execute("UPDATE campaign_runs SET report_status='failed' WHERE report_status='sending'")


async def claim(db, settings, now):

    await expire(db, now)
    rows = await db.execute_fetchall("""SELECT p.id,p.campaign_id,p.user_id,p.kind,p.consent_id,
        p.part,p.attempts,c.editor_id,c.state,c.revision,c.body,c.entities,c.last_album_at
        FROM campaign_recipients p JOIN campaign_runs r ON r.campaign_id=p.campaign_id
        JOIN campaigns c ON c.id=p.campaign_id WHERE p.status='pending' AND r.stopped_at IS NULL
        AND (p.retry_at IS NULL OR p.retry_at<=?) AND NOT EXISTS (SELECT 1 FROM campaign_dialogs d WHERE d.user_id=p.user_id
            AND (d.admin_open=1 OR d.available_at>?))
        AND NOT EXISTS (SELECT 1 FROM contacts t WHERE t.user_id=p.user_id AND t.withdrawal_token IS NOT NULL)
        AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.user_id=p.user_id AND s.status='draft')
        AND NOT EXISTS (SELECT 1 FROM campaigns e WHERE e.editor_id=p.user_id AND e.state NOT IN ('paused','tested'))
        AND NOT EXISTS (SELECT 1 FROM contact_onboarding o WHERE o.user_id=p.user_id AND o.stage<>'done' AND o.token>=0)
        ORDER BY p.id LIMIT 64""", (now, now))
    for row in rows:
        key, cid, uid, kind, grant, part, attempts, *_ = row
        current = await consent(db, uid)
        eligible = settings.campaign_access(uid)
        if settings.campaign_auto_audience:
            eligible = eligible and await one(db,
                "SELECT 1 FROM campaign_audience WHERE user_id=? AND blocked=0", (uid,))
        elif eligible:
            eligible = not await one(db, "SELECT 1 FROM campaign_audience WHERE user_id=? AND blocked=1", (uid,))
        if not eligible or current != grant:
            await db.execute("UPDATE campaign_recipients SET status='skipped' WHERE id=?", (key,))
            continue
        draft = Draft(cid, *row[7:])
        items = await media(db, draft) if kind == "ad" else []
        await db.execute("""UPDATE campaign_recipients SET status='sending',attempts=attempts+1
            WHERE id=? AND status='pending'""", (key,))
        job = Job(key, cid, uid, kind, part, attempts, draft, items)
        if kind == "invite":
            await remember_offer(db, job, settings)
        return job
    return None


async def record(db, job, status, ids, retry_at, more):
    if status == "blocked":
        await mark_blocked(db, job.user_id)
    if job.kind == "invite" and status != "sent":
        if status != "unknown":
            await db.execute("""UPDATE contact_onboarding SET stage='done'
            WHERE user_id=? AND token=? AND stage='contact'""", (job.user_id, -job.id))
        await db.execute("UPDATE campaign_dialogs SET invitation_id=NULL WHERE invitation_id=?", (job.id,))
    await db.execute("""UPDATE campaign_recipients SET status=?,retry_at=?,
        message_ids=json_insert(message_ids,'$[#]',json(?)),part=part+?,
        attempts=CASE WHEN ? THEN 0 ELSE attempts END WHERE id=? AND status='sending'""",
        (status, retry_at, json.dumps(ids), int(more), more, job.id))


async def take_report(db, now):
    row = await one(db, """SELECT r.campaign_id,c.editor_id FROM campaign_runs r
        JOIN campaigns c ON c.id=r.campaign_id WHERE r.report_status='pending'
        AND (r.report_after IS NULL OR r.report_after<=?)
        AND NOT EXISTS (SELECT 1 FROM campaign_recipients p WHERE p.campaign_id=r.campaign_id
                        AND p.status IN ('sending','pending')) ORDER BY r.campaign_id LIMIT 1""", (now,))
    if row:
        await db.execute("UPDATE campaign_runs SET report_status='sending' WHERE campaign_id=?", (row[0],))
    return row
