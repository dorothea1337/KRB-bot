CREATE TABLE contact_onboarding (
    user_id INTEGER PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('offered','processing','advertising','contact','done')),
    token INTEGER NOT NULL,
    processing_version TEXT,
    advertising_version TEXT,
    processing_event_id INTEGER REFERENCES consent_events(id),
    advertising_event_id INTEGER REFERENCES consent_events(id)
);
