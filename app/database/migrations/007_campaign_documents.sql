CREATE TABLE campaign_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    source_message_id INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    file_name TEXT,
    UNIQUE(campaign_id, source_message_id)
);
