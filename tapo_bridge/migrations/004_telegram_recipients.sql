-- A physical recording and its parts remain unique. Each snapshotted Telegram
-- destination has its own durable per-part delivery intent and confirmation.
CREATE TABLE job_recipients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    chat_id TEXT NOT NULL,
    topic_id INTEGER NOT NULL DEFAULT 0,
    token_digest TEXT,
    held INTEGER NOT NULL DEFAULT 0,
    UNIQUE(job_id, chat_id, topic_id)
);
CREATE INDEX job_recipient_jobs ON job_recipients(job_id);
CREATE TABLE recipient_parts (
    recipient_id INTEGER NOT NULL REFERENCES job_recipients(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    message_id INTEGER,
    PRIMARY KEY(recipient_id, number)
) WITHOUT ROWID;
CREATE TABLE alert_recipients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES camera_alerts(id) ON DELETE CASCADE,
    chat_id TEXT NOT NULL,
    topic_id INTEGER NOT NULL DEFAULT 0,
    token_digest TEXT,
    held INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    message_id INTEGER,
    UNIQUE(alert_id, chat_id, topic_id)
);
CREATE INDEX alert_recipient_alerts ON alert_recipients(alert_id);

-- The old queue pins the single destination on delivery intent. Preserve it,
-- including partial confirmations, ambiguity, attempts and retry deadline.
-- Prepared/queued jobs without a pinned destination have never been sent and
-- will snapshot the authorized route before their first delivery instead.
INSERT INTO job_recipients(job_id,chat_id,topic_id)
    SELECT id,chat_id,coalesce(topic_id,0) FROM jobs WHERE chat_id IS NOT NULL;
INSERT INTO recipient_parts(recipient_id,number,state,attempts,next_at,error,message_id)
    SELECT r.id,p.number,
           CASE WHEN p.state='sent' THEN 'sent'
                WHEN p.state='sending' THEN 'uncertain'
                WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent')
                     AND j.state IN ('retry','failed','oversize') THEN j.state
                ELSE 'pending' END,
           CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.attempts ELSE 0 END,
           CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.next_at ELSE 0 END,
           CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.error END,
           p.message_id
    FROM job_recipients r JOIN jobs j ON j.id=r.job_id JOIN parts p ON p.job_id=j.id;
-- Historical alert rows have no recipient identity. Never replay a sent,
-- failed or ambiguous legacy alert to a guessed destination. Pending rows
-- (including definite transient failures) can snapshot the current route.
