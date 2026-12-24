"""One eligibility rule for private exports and subscription cards."""

ACTIVE_CONTACTS = """
SELECT u.full_name,u.username,c.user_id,c.phone,p.occurred_at,p.document_version,
       a.occurred_at,a.document_version
FROM contacts c
JOIN users u ON u.telegram_id=c.user_id
JOIN consent_events p ON p.id=c.contact_consent_event_id AND p.user_id=c.user_id
JOIN consent_events a ON a.id=c.ad_consent_event_id AND a.user_id=c.user_id
WHERE c.is_subscribed=1 AND c.revoked_at IS NULL AND c.phone IS NOT NULL
  AND p.purpose='contact_processing' AND p.action='granted'
  AND a.purpose='advertising' AND a.action='granted'
  AND NOT EXISTS (SELECT 1 FROM consent_events e WHERE e.user_id=c.user_id
                  AND e.purpose=p.purpose AND e.id>p.id)
  AND NOT EXISTS (SELECT 1 FROM consent_events e WHERE e.user_id=c.user_id
                  AND e.purpose=a.purpose AND e.id>a.id)
"""
