CREATE TABLE contact_notifications (
    id INTEGER PRIMARY KEY,
    subscription_id INTEGER NOT NULL REFERENCES consent_events(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('subscribed','unsubscribed')),
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL CHECK (thread_id > 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','in_flight','sent','failed','unknown','skipped')),
    message_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    UNIQUE (subscription_id, kind)
);
CREATE INDEX contact_notifications_queue ON contact_notifications(chat_id,status,next_attempt_at,id);
