PRAGMA foreign_keys = ON;

CREATE TABLE users (
    telegram_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(telegram_id) ON DELETE SET NULL,
    author_name TEXT,
    author_username TEXT,
    type TEXT NOT NULL CHECK(type IN ('news','info')),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','pending','sending','sent',
                         'failed','needs_review','cancelled','expired')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,
    sent_at TEXT,
    target_chat_id INTEGER,
    target_thread_id INTEGER,
    header_message_id INTEGER,
    next_attempt_at TEXT,
    last_error_code TEXT
);
CREATE UNIQUE INDEX one_draft_per_user
ON submissions(user_id) WHERE status = 'draft' AND user_id IS NOT NULL;
CREATE INDEX submissions_export ON submissions(type,status,submitted_at,id);
CREATE INDEX submissions_queue ON submissions(status,next_attempt_at,id);
CREATE INDEX submissions_user_time ON submissions(user_id,submitted_at);

CREATE TABLE submission_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position > 0),
    source_chat_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    media_group_id TEXT,
    content_type TEXT NOT NULL,
    text_content TEXT,
    file_name TEXT,
    file_id TEXT,
    target_message_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(source_chat_id,source_message_id),
    UNIQUE(submission_id,position)
);

CREATE TABLE delivery_ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('header','single','album')),
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','in_flight','sent','failed','ambiguous')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    next_attempt_at TEXT,
    returned_message_ids_json TEXT,
    error_code TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(submission_id,position)
);
CREATE TABLE delivery_op_items (
    op_id INTEGER NOT NULL REFERENCES delivery_ops(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL UNIQUE REFERENCES submission_items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    PRIMARY KEY(op_id,item_id),
    UNIQUE(op_id,position)
);

CREATE TABLE chat_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'members'
       CHECK(visibility IN ('public','members')),
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    updated_at TEXT NOT NULL
);

CREATE TABLE consent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('contact_processing','advertising')),
    action TEXT NOT NULL CHECK(action IN ('granted','revoked')),
    document_version TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE INDEX consent_user_purpose ON consent_events(user_id,purpose,id);

CREATE TABLE contacts (
    user_id INTEGER PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    phone TEXT,
    contact_consent_event_id INTEGER REFERENCES consent_events(id),
    ad_consent_event_id INTEGER REFERENCES consent_events(id),
    is_subscribed INTEGER NOT NULL DEFAULT 0 CHECK(is_subscribed IN (0,1)),
    updated_at TEXT NOT NULL,
    revoked_at TEXT,
    CHECK(is_subscribed = 0 OR
        (phone IS NOT NULL AND contact_consent_event_id IS NOT NULL
         AND ad_consent_event_id IS NOT NULL AND revoked_at IS NULL))
);

CREATE TABLE processed_updates (
    update_id INTEGER PRIMARY KEY,
    processed_at TEXT NOT NULL
);
CREATE INDEX processed_updates_time ON processed_updates(processed_at);

CREATE TABLE admin_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    entity_id INTEGER,
    result TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
