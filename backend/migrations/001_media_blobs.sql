-- Applied idempotently by app.init_db() during backend startup.
CREATE TABLE IF NOT EXISTS media_blobs (
    key TEXT PRIMARY KEY,
    content BYTEA NOT NULL,
    updated_at TEXT NOT NULL
);
