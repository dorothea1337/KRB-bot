ALTER TABLE contacts ADD COLUMN withdrawal_token INTEGER;
ALTER TABLE contact_notifications ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0 CHECK(redacted IN (0,1));
