CREATE TABLE config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE cameras (
    id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    present INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT '',
    chat_id TEXT,
    topic_id INTEGER,
    activation INTEGER,
    cursor_day TEXT,
    last_poll INTEGER,
    status TEXT NOT NULL DEFAULT 'discovered',
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE observations (
    camera_id INTEGER NOT NULL REFERENCES cameras(id),
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    day TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    PRIMARY KEY (camera_id, start)
) WITHOUT ROWID;
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER NOT NULL REFERENCES cameras(id),
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    video_type INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL,
    error TEXT,
    bytes INTEGER,
    sent_at INTEGER,
    chat_id TEXT,
    topic_id INTEGER,
    UNIQUE (camera_id, start)
);
CREATE INDEX jobs_queue ON jobs(state, next_at, start);
CREATE INDEX jobs_retention ON jobs(updated);
CREATE TABLE parts (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    message_id INTEGER,
    state TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (job_id, number)
) WITHOUT ROWID;
CREATE TABLE delivered (
    camera_id INTEGER NOT NULL REFERENCES cameras(id),
    start INTEGER NOT NULL,
    PRIMARY KEY (camera_id, start)
) WITHOUT ROWID;
CREATE TABLE backfill (
    camera_id INTEGER PRIMARY KEY REFERENCES cameras(id),
    day TEXT NOT NULL,
    end_day TEXT NOT NULL
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    level TEXT NOT NULL,
    code TEXT NOT NULL,
    camera_id INTEGER,
    job_id INTEGER
);
CREATE INDEX events_at ON events(at);
