CREATE TABLE camera_alarms (
    camera_id INTEGER NOT NULL REFERENCES cameras(id),
    occurred_at INTEGER NOT NULL,
    raw_type TEXT NOT NULL,
    clip_start INTEGER,
    clip_end INTEGER,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (camera_id, occurred_at, raw_type)
) WITHOUT ROWID;
