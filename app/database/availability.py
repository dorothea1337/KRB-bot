"""Replies to confirmed subscription cards, in transition order."""

import aiosqlite


async def claim(db: aiosqlite.Connection, chat_id: int, thread_id: int, now: str):
    await db.execute("""UPDATE contact_availability AS e SET status='skipped'
        WHERE e.status='pending' AND NOT EXISTS (
            SELECT 1 FROM contact_notifications n JOIN contacts c
            ON c.ad_consent_event_id=n.subscription_id
            WHERE n.id=e.card_id AND c.is_subscribed=1 AND c.revoked_at IS NULL
              AND n.status IN ('pending','in_flight','sent'))""")
    async with db.execute(
        """SELECT e.id,n.subscription_id,
                  CASE WHEN e.blocked=1 THEN 'blocked' ELSE 'returned' END,
                  n.chat_id,n.thread_id,e.attempts,n.message_id,0
           FROM contact_availability e JOIN contact_notifications n ON n.id=e.card_id
           WHERE e.status='pending' AND n.status='sent' AND n.message_id>0
             AND n.chat_id=? AND n.thread_id=? AND (e.next_attempt_at IS NULL OR e.next_attempt_at<=?)
             AND NOT EXISTS (SELECT 1 FROM contact_availability earlier WHERE earlier.card_id=e.card_id
                 AND earlier.id<e.id AND earlier.status IN ('pending','in_flight'))
           ORDER BY e.id LIMIT 1""", (chat_id, thread_id, now),
    ) as cursor:
        row = await cursor.fetchone()
    if row:
        await db.execute("""UPDATE contact_availability SET status='in_flight',attempts=attempts+1
            WHERE id=? AND status='pending'""", (row[0],))
    return row


async def finish(db, notice_id, status, message_id, retry_at):
    await db.execute("""UPDATE contact_availability SET status=?,message_id=?,next_attempt_at=?
        WHERE id=? AND status='in_flight'""", (status, message_id, retry_at, notice_id))


async def recover(db, chat_id):
    await db.execute("""UPDATE contact_availability SET status='unknown' WHERE status='in_flight'
        AND card_id IN (SELECT id FROM contact_notifications WHERE chat_id=?)""", (chat_id,))
