CREATE TABLE campaign_runs (
    campaign_id INTEGER PRIMARY KEY REFERENCES campaigns(id),
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    stopped_at TEXT,
    report_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(report_status IN ('pending','sending','sent','failed')),
    report_after TEXT
);
CREATE TABLE campaign_recipients (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaign_runs(campaign_id),
    user_id INTEGER NOT NULL REFERENCES users(telegram_id),
    kind TEXT NOT NULL CHECK(kind IN ('invite','ad')),
    consent_id INTEGER REFERENCES consent_events(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN
        ('pending','sending','sent','blocked','failed','unknown','skipped','cancelled','expired')),
    part INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    message_ids TEXT NOT NULL DEFAULT '[]',
    UNIQUE(campaign_id,user_id,kind)
);
CREATE INDEX campaign_pending ON campaign_recipients(status,retry_at,id);
CREATE TABLE campaign_dialogs (
    user_id INTEGER PRIMARY KEY,
    admin_open INTEGER NOT NULL DEFAULT 0,
    available_at TEXT,
    invitation_id INTEGER REFERENCES campaign_recipients(id)
);
