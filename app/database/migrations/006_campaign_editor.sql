CREATE TABLE campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    editor_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('compose','edit','manage','remove','confirm','cancel','paused','tested')),
    revision INTEGER NOT NULL DEFAULT 1,
    body TEXT NOT NULL DEFAULT '',
    entities TEXT NOT NULL DEFAULT '[]',
    last_album_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX active_campaign_editor ON campaigns(editor_id) WHERE state <> 'tested';

CREATE TABLE campaign_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    source_message_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('photo','video')),
    file_id TEXT NOT NULL,
    UNIQUE(campaign_id,source_message_id)
);
