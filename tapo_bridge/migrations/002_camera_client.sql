ALTER TABLE jobs ADD COLUMN manual INTEGER NOT NULL DEFAULT 0;
CREATE TABLE camera_features (
    camera_id INTEGER PRIMARY KEY REFERENCES cameras(id),
    surveyed INTEGER NOT NULL,
    info_at INTEGER,
    firmware TEXT,
    data TEXT NOT NULL
);
CREATE TABLE camera_monitor (
    camera_id INTEGER PRIMARY KEY REFERENCES cameras(id),
    observed INTEGER NOT NULL DEFAULT 0,
    connection TEXT,
    failures INTEGER NOT NULL DEFAULT 0,
    storage TEXT
);
CREATE TABLE camera_alerts (
    id INTEGER PRIMARY KEY,
    camera_id INTEGER NOT NULL REFERENCES cameras(id),
    code TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL DEFAULT 0,
    at INTEGER NOT NULL
);
