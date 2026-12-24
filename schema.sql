CREATE TABLE IF NOT EXISTS app_lock (
    id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL
);
INSERT INTO app_lock (id, revision) VALUES (1, 0) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    filename TEXT NOT NULL,
    title TEXT NOT NULL,
    created BIGINT NOT NULL,
    updated BIGINT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_bytes BIGINT NOT NULL,
    duration DOUBLE PRECISION,
    audio_bytes BIGINT NOT NULL DEFAULT 0,
    audio_status TEXT NOT NULL DEFAULT 'pending',
    transcript TEXT,
    summary TEXT,
    warning TEXT,
    error TEXT,
    retryable INTEGER NOT NULL DEFAULT 0,
    lease_until BIGINT NOT NULL DEFAULT 0,
    lease_token TEXT
);
CREATE INDEX IF NOT EXISTS meeting_digest ON meetings (digest, status);
CREATE INDEX IF NOT EXISTS meeting_status ON meetings (status, updated);

CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    meeting_id TEXT,
    stage TEXT NOT NULL,
    model TEXT NOT NULL,
    day TEXT NOT NULL,
    state TEXT NOT NULL,
    reserved BIGINT NOT NULL,
    cost BIGINT,
    estimated INTEGER NOT NULL DEFAULT 1,
    provider_id TEXT,
    created BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_day ON attempts (day);
CREATE INDEX IF NOT EXISTS attempts_meeting ON attempts (meeting_id, stage);

CREATE TABLE IF NOT EXISTS media_cleanup (
    path TEXT NOT NULL,
    due BIGINT NOT NULL,
    PRIMARY KEY (path, due)
);

CREATE TABLE IF NOT EXISTS login_attempts (
    client TEXT PRIMARY KEY,
    count INTEGER NOT NULL,
    reset_at BIGINT NOT NULL
);
