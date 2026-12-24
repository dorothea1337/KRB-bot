CREATE TABLE campaign_audience (
    user_id INTEGER PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1))
);

-- Prior versions stored evidence of private dialogs but no /start marker.
INSERT INTO campaign_audience(user_id)
SELECT telegram_id FROM users WHERE telegram_id IN (
    SELECT user_id FROM contact_onboarding
    UNION SELECT user_id FROM submissions
    UNION SELECT user_id FROM campaign_recipients
);
