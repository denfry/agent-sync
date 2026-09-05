-- The coordination schema exactly as shipped in agent-sync v0.2.0.
-- Copied verbatim from `git show v0.2.0:src/agent_sync/db.py`; do not
-- edit. tests/test_migrations.py opens a database built from each of
-- these and asserts the current client upgrades it without loss.

CREATE TABLE IF NOT EXISTS agents (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    role            TEXT,
    session_id      TEXT,
    cwd             TEXT,
    status          TEXT NOT NULL,
    current_task_id TEXT,
    created_at      TEXT NOT NULL,
    last_seen       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT,
    status        TEXT NOT NULL,
    owner_agent_id TEXT,
    priority      INTEGER DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    completed_at  TEXT
);

CREATE TABLE IF NOT EXISTS task_files (
    task_id   TEXT NOT NULL,
    file_path TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS locks (
    file_path      TEXT PRIMARY KEY,
    owner_agent_id TEXT NOT NULL,
    reason         TEXT,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    sender_agent_id TEXT NOT NULL,
    recipient       TEXT NOT NULL,
    body            TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    read_at         TEXT
);

-- Per-recipient push delivery. ``read_at`` on a message is a single global
-- acknowledgement flag, but a broadcast (recipient ``all``/a role) reaches many
-- agents, so "has this been pushed into *that* agent's context yet?" needs its
-- own per-(message, agent) record. The push hooks insert a row here once they
-- inject a message so the same message is never re-pushed to the same agent.
CREATE TABLE IF NOT EXISTS message_deliveries (
    message_id   TEXT NOT NULL,
    agent_id     TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (message_id, agent_id)
);

CREATE TABLE IF NOT EXISTS decisions (
    id         TEXT PRIMARY KEY,
    agent_id   TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity (
    id         TEXT PRIMARY KEY,
    agent_id   TEXT,
    event_type TEXT NOT NULL,
    body       TEXT NOT NULL,
    tool_name  TEXT,
    file_path  TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_files_task ON task_files(task_id);
CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity(created_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_agent ON message_deliveries(agent_id);
