CREATE TABLE contact_availability (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES contact_notifications(id) ON DELETE CASCADE,
    blocked INTEGER NOT NULL CHECK(blocked IN (0,1)),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','in_flight','sent','failed','unknown','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    message_id INTEGER
);
CREATE INDEX availability_queue ON contact_availability(status,card_id,id);

CREATE TRIGGER queue_contact_availability AFTER UPDATE OF blocked ON campaign_audience
WHEN OLD.blocked <> NEW.blocked
BEGIN
    INSERT INTO contact_availability(card_id,blocked)
    SELECT n.id,NEW.blocked FROM contacts c
    JOIN contact_notifications n ON n.subscription_id=c.ad_consent_event_id
    WHERE c.user_id=NEW.user_id AND c.is_subscribed=1 AND c.revoked_at IS NULL
      AND n.kind='subscribed' AND n.status IN ('pending','in_flight','sent');
END;
