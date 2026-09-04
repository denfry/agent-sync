"""SQLite data layer: connection, schema, time helpers and agent records.

All writes go through short, explicit transactions. Timestamps are stored as
UTC ISO-8601 strings (``...+00:00``) so they sort lexicographically and parse
back with :func:`datetime.fromisoformat` on Python 3.10+.

Higher-level domain modules (:mod:`agent_sync.locks`, :mod:`agent_sync.tasks`,
:mod:`agent_sync.messages`) build on the primitives here. Agent records live in
this module because almost every other operation needs to read or refresh them.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import paths
from .errors import IncompatibleSchema
from .models import (
    AGENT_ACTIVE,
    AGENT_IDLE,
    AGENT_OFFLINE,
    AGENT_STALE,
    Agent,
)

# An agent that has not checked in for this long is considered stale; longer
# still and it is treated as offline. These thresholds drive conflict checks and
# the ``gc`` command. They are intentionally generous because Claude Code
# sessions can sit idle while a human reads output. They can be overridden per
# environment via ``AGENT_SYNC_STALE_MINUTES`` / ``AGENT_SYNC_OFFLINE_MINUTES``
# (read live by :func:`stale_after` / :func:`offline_after`).
STALE_AFTER = timedelta(minutes=15)
OFFLINE_AFTER = timedelta(minutes=120)

# Default time-to-live for a file lock.
DEFAULT_LOCK_TTL_MINUTES = 60


def _minutes_env(name: str, default: timedelta) -> timedelta:
    """Read a minutes-valued env override, falling back to *default*.

    A missing, empty, non-numeric or non-positive value leaves the default in
    place so a typo can never make every agent look permanently offline.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        minutes = int(raw)
    except ValueError:
        return default
    return timedelta(minutes=minutes) if minutes > 0 else default


def stale_after() -> timedelta:
    """How long without a check-in before an agent is treated as stale."""
    return _minutes_env("AGENT_SYNC_STALE_MINUTES", STALE_AFTER)


def offline_after() -> timedelta:
    """How long without a check-in before an agent is treated as offline."""
    return _minutes_env("AGENT_SYNC_OFFLINE_MINUTES", OFFLINE_AFTER)

# --- schema / protocol versions ---------------------------------------------
# ``SCHEMA_VERSION`` is stored in SQLite's ``PRAGMA user_version`` and is the
# fast gate that lets :func:`connect` skip DDL entirely on an already-current
# database (see :func:`init_db`). ``PROTOCOL_VERSION`` is the contract version
# of the *machine-readable* surfaces (``--json`` payloads, the event stream);
# both are reported by ``agent-sync doctor``.
#
# Compatibility rule (see docs/PROTOCOL.md): schema evolution is **additive
# only** - new tables, new nullable/defaulted columns, new indexes. That is what
# makes an older client safe against a database a newer client has upgraded: it
# never meets a column it cannot write, and its own ``CREATE TABLE IF NOT
# EXISTS`` pass is a no-op. Anything non-additive requires a major protocol bump
# and an explicit refusal path in :func:`check_compatibility`.
SCHEMA_VERSION = 2
PROTOCOL_VERSION = "1.1"

# Databases stamped newer than this client understands are refused rather than
# written to (fail safe). Stamped older, they are upgraded in place.
MIN_READABLE_SCHEMA = 0

SCHEMA = """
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

-- Task dependency edges: ``task_id`` cannot start until ``depends_on_id`` is
-- done. "Blocked by a dependency" is *computed* from this table plus the
-- dependency's status, not stored on the task, so completing a dependency
-- automatically unblocks its dependents with no extra write.
CREATE TABLE IF NOT EXISTS task_deps (
    task_id       TEXT NOT NULL,
    depends_on_id TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on_id)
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

-- The unified event stream (see docs/EVENTS.md). Every state transition worth
-- telling another process about is appended here with a monotonic ``seq``, which
-- doubles as the cursor for ``agent-sync events --since`` and
-- ``status --changes-since`` - that is what lets an agent sync *deltas* instead
-- of re-reading the whole board every turn.
CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    type       TEXT NOT NULL,
    agent_id   TEXT,
    subject    TEXT,
    data       TEXT
);

-- Key/value metadata that outlives any one process: the schema/protocol
-- versions actually written and which client wrote them. ``PRAGMA user_version``
-- is the fast gate; this is the readable record ``agent-sync doctor`` reports.
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_files_task ON task_files(task_id);
CREATE INDEX IF NOT EXISTS idx_task_files_path ON task_files(file_path);
CREATE INDEX IF NOT EXISTS idx_task_deps_task ON task_deps(task_id);
CREATE INDEX IF NOT EXISTS idx_task_deps_dep ON task_deps(depends_on_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS idx_locks_owner ON locks(owner_agent_id);
CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity(created_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_agent ON message_deliveries(agent_id);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
"""

# Additive columns introduced after the initial schema. Each is applied in place
# via ``ALTER TABLE ... ADD COLUMN`` when missing, so an existing database opened
# by a newer agent-sync upgrades itself with no data loss.
# Keep this list as the single source of truth for post-v1 column evolution.
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # locks: distinguish a file-path lock from an arbitrary named/resource lock.
    ("locks", "kind", "TEXT NOT NULL DEFAULT 'file'"),
    # messages: optional threading parent and an explicit sender-visible ack.
    ("messages", "reply_to", "TEXT"),
    ("messages", "acked_at", "TEXT"),
    # agents: self-declared capabilities (comma-separated), used by
    # ``claim-next --capability`` and the scheduler's requirement matching.
    ("agents", "capabilities", "TEXT"),
    # agents/locks: which checkout (main worktree or a linked one) the row
    # belongs to, so cross-worktree overlap is diagnosable rather than invisible.
    ("agents", "checkout", "TEXT"),
    ("locks", "checkout", "TEXT"),
    # tasks: optional capability requirement, a structured blocked reason, and
    # the creating agent - all previously smuggled into the description text.
    ("tasks", "requires", "TEXT"),
    ("tasks", "blocked_reason", "TEXT"),
    ("tasks", "created_by", "TEXT"),
)

TABLE_NAMES = (
    "agents",
    "tasks",
    "task_files",
    "task_deps",
    "locks",
    "messages",
    "message_deliveries",
    "decisions",
    "activity",
    "events",
    "meta",
)


# --- time helpers -----------------------------------------------------------
def now() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def now_iso() -> str:
    """Current UTC time as an ISO-8601 string, e.g. ``2026-06-14T12:00:00+00:00``."""
    return now().isoformat()


def parse_iso(value: str) -> datetime:
    """Parse an ISO timestamp, tolerating a trailing ``Z``."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iso_in(minutes: int, *, _from: datetime | None = None) -> str:
    """ISO timestamp *minutes* in the future from now (or *_from*)."""
    base = _from or now()
    return (base + timedelta(minutes=minutes)).isoformat()


def new_id(prefix: str) -> str:
    """Short unique id with a human-readable prefix, e.g. ``task-1a2b3c4d``."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# --- connection / schema ----------------------------------------------------
# How long to keep retrying a busy database before giving up, and how long a
# single ``PRAGMA journal_mode=WAL`` attempt may be retried. The journal-mode
# switch is special: SQLite needs a brief *exclusive* lock for it and does **not**
# route that through the busy handler, so a cold-start swarm of agents opening a
# brand-new database at the same instant would otherwise see hard
# ``database is locked`` failures (this was a real bug - see
# docs/ARCHITECTURE_AUDIT.md, P0-1).
BUSY_TIMEOUT_MS = 30_000
_WAL_RETRY_SECONDS = 5.0
_WAL_RETRY_SLEEP = 0.02


def _busy_timeout_ms() -> int:
    """Busy timeout in ms, overridable via ``AGENT_SYNC_BUSY_TIMEOUT_MS``."""
    raw = os.environ.get("AGENT_SYNC_BUSY_TIMEOUT_MS")
    if not raw:
        return BUSY_TIMEOUT_MS
    try:
        value = int(raw)
    except ValueError:
        return BUSY_TIMEOUT_MS
    return value if value > 0 else BUSY_TIMEOUT_MS


def _enable_wal(conn: sqlite3.Connection) -> str:
    """Switch the database to WAL journaling, retrying while it is contended.

    Returns the journal mode actually in force. WAL is *persistent* — once any
    process has set it, every later connection inherits it — so the retry only
    matters for the very first opens of a fresh database. If the deadline passes
    we keep the existing mode rather than failing the command: correctness still
    holds under the rollback journal, only concurrency is worse.
    """
    deadline = time.monotonic() + _WAL_RETRY_SECONDS
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            return (row[0] if row else "") or ""
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                try:
                    row = conn.execute("PRAGMA journal_mode").fetchone()
                    return (row[0] if row else "") or ""
                except sqlite3.OperationalError:
                    return "unknown"
            time.sleep(_WAL_RETRY_SLEEP)


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open a connection to the coordination database, creating its directory.

    The database file and schema are created on demand so every command can
    safely auto-init. Pragmas are applied in a deliberate order: the busy timeout
    **first**, so every statement that follows (including the WAL switch and the
    schema pass) can wait out a competing writer instead of failing.
    """
    db_file = Path(path) if path is not None else paths.db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=_busy_timeout_ms() / 1000.0,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={_busy_timeout_ms()}")
    _enable_wal(conn)
    # NORMAL is the documented companion of WAL: a *process* crash (the case
    # agent-sync actually recovers from) can still not corrupt or lose a
    # committed transaction; only an OS/power failure may drop the last few
    # commits, at which point every agent is gone anyway.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    init_db(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """The schema version stamped on this database (0 for pre-versioning)."""
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row else 0


def check_compatibility(conn: sqlite3.Connection) -> None:
    """Refuse to touch a database written by a *newer*, unknown client.

    Schema growth is additive, so a newer client's database is normally readable
    by an older one. This is the escape hatch for the day that stops being true:
    a database stamped beyond ``SCHEMA_VERSION`` is left strictly alone rather
    than half-migrated by a client that does not understand it.
    """
    found = schema_version(conn)
    if found > SCHEMA_VERSION:
        raise IncompatibleSchema(
            f"coordination database is at schema v{found} but this agent-sync "
            f"only understands v{SCHEMA_VERSION}. Upgrade agent-sync "
            f"(pip install -U claude-agent-sync) — refusing to write to it."
        )


def init_db(conn: sqlite3.Connection) -> None:
    """Bring the database up to :data:`SCHEMA_VERSION`, cheaply when possible.

    The common case — an already-current database — costs one ``PRAGMA
    user_version`` read and takes **no write lock at all**, which matters because
    every CLI invocation and every hook opens a connection. Only a database that
    is behind pays for the DDL pass, and that pass runs under ``BEGIN IMMEDIATE``
    with a re-check inside, so twenty agents starting at once still produce
    exactly one migration.
    """
    check_compatibility(conn)
    if schema_version(conn) == SCHEMA_VERSION:
        return
    _upgrade(conn)


def _upgrade(conn: sqlite3.Connection) -> None:
    """Create/migrate the schema under an exclusive write transaction."""
    # ``executescript`` issues an implicit COMMIT, so it cannot run inside our
    # explicit transaction; take the write lock with a plain marker statement
    # first, re-check, then run the idempotent DDL.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if schema_version(conn) == SCHEMA_VERSION:
            conn.execute("COMMIT")
            return
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.executescript(SCHEMA)
    _migrate(conn)
    ts = now_iso()
    with transaction(conn):
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        for key, value in (
            ("schema_version", str(SCHEMA_VERSION)),
            ("protocol_version", PROTOCOL_VERSION),
        ):
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, value, ts),
            )


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, decl: str
) -> bool:
    """Add ``column`` to ``table`` if it is not present. Returns True if added.

    ``table``/``column``/``decl`` come only from the in-process ``MIGRATIONS``
    constant, never user input, so interpolating them into the DDL is safe.
    """
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply additive column migrations idempotently (see ``MIGRATIONS``)."""
    for table, column, decl in MIGRATIONS:
        _ensure_column(conn, table, column, decl)


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside an explicit ``BEGIN IMMEDIATE`` transaction.

    ``isolation_level=None`` means we drive transactions by hand, which keeps the
    locking window small and explicit. ``BEGIN IMMEDIATE`` acquires the write
    lock up front so two racing agents serialize cleanly instead of one failing
    late with ``database is locked``.

    Nesting is a programming error (SQLite has no nested transactions and would
    raise a confusing "cannot start a transaction within a transaction"), so it
    is caught here with a message that names the real problem.
    """
    if conn.in_transaction:
        raise RuntimeError(
            "agent-sync bug: nested db.transaction() — the caller is already "
            "inside a write transaction"
        )
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:  # pragma: no cover - already rolled back
            pass
        raise
    else:
        conn.execute("COMMIT")


# --- event stream -----------------------------------------------------------
def record_event(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    agent_id: str | None = None,
    subject: str | None = None,
    data: dict | None = None,
) -> int:
    """Append one event and return its ``seq`` cursor.

    Must be called **inside** an open transaction so the event and the state
    change it describes commit together — an event that is visible while its
    state change is not (or vice versa) would make ``--changes-since`` lie.
    """
    conn.execute(
        "INSERT INTO events (created_at, type, agent_id, subject, data) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            now_iso(),
            event_type,
            agent_id,
            subject,
            json.dumps(data, default=str) if data else None,
        ),
    )
    row = conn.execute("SELECT last_insert_rowid() AS seq").fetchone()
    return int(row["seq"])


def latest_seq(conn: sqlite3.Connection) -> int:
    """The newest event cursor, or 0 when nothing has happened yet."""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM events").fetchone()
    return int(row["seq"])


def events_since(
    conn: sqlite3.Connection,
    since: int = 0,
    *,
    limit: int = 200,
    types: Sequence[str] | None = None,
) -> list[dict]:
    """Events with ``seq`` greater than *since*, oldest first.

    This is the delta primitive: an agent remembers the ``seq`` it last saw and
    asks only for what changed, instead of re-reading the whole board.
    """
    sql = "SELECT * FROM events WHERE seq > ?"
    params: list[object] = [since]
    if types:
        sql += " AND type IN (" + ",".join("?" for _ in types) + ")"
        params.extend(types)
    sql += " ORDER BY seq LIMIT ?"
    params.append(limit)
    out: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        payload = None
        if row["data"]:
            try:
                payload = json.loads(row["data"])
            except (ValueError, TypeError):  # pragma: no cover - defensive
                payload = None
        out.append(
            {
                "seq": row["seq"],
                "at": row["created_at"],
                "type": row["type"],
                "agent_id": row["agent_id"],
                "subject": row["subject"],
                "data": payload,
            }
        )
    return out


def gc_events(conn: sqlite3.Connection, *, keep: int = 5000) -> int:
    """Trim the event log to the newest *keep* rows. Returns rows removed.

    The log is a coordination buffer, not an audit archive: agents only ever ask
    for "what changed since my cursor", so unbounded growth buys nothing but a
    fatter database and slower opens.
    """
    with transaction(conn):
        cutoff = conn.execute(
            "SELECT seq FROM events ORDER BY seq DESC LIMIT 1 OFFSET ?", (keep,)
        ).fetchone()
        if cutoff is None:
            return 0
        cur = conn.execute("DELETE FROM events WHERE seq <= ?", (cutoff["seq"],))
        return cur.rowcount or 0


# --- agent identity ---------------------------------------------------------
def resolve_agent_id(
    session_id: str | None = None, cwd: str | None = None
) -> str:
    """Resolve the current agent's stable id.

    Order of precedence:

    1. ``AGENT_SYNC_ID`` environment variable (explicit override).
    2. A deterministic hash of the Claude Code **session id**, so every call made
       on behalf of one window maps to the same agent. The session id comes from
       the *session_id* argument (passed by hooks from their JSON payload) or,
       when called from the skill/CLI outside a hook, from the
       ``CLAUDE_CODE_SESSION_ID`` environment variable Claude Code exports into
       every shell it spawns (``CLAUDE_SESSION_ID`` is accepted as a legacy
       alias). This is what lets the skill auto-detect the active session: a hook
       and a skill CLI call in the *same* window resolve to the *same* agent id.

       The id is intentionally derived from the session id **alone**, not the
       cwd: session ids are globally unique and the coordination database is
       already scoped to one repo, so adding cwd would only let differing path
       spellings (``/tmp/x`` vs ``C:\\...\\x``, symlinks, trailing slashes)
       between a hook payload and ``os.getcwd()`` split one window into two
       agents — which would make a session block its *own* locked files.
    3. A persisted per-repo local id (``.claude/coordination/current-agent``).

    *cwd* is still accepted (and recorded elsewhere on the agent row) but no
    longer affects identity.
    """
    explicit = os.environ.get("AGENT_SYNC_ID")
    if explicit:
        return explicit.strip()

    sid = (
        session_id
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("CLAUDE_SESSION_ID")
    )
    if sid:
        digest = hashlib.sha1(sid.strip().encode("utf-8")).hexdigest()[:12]
        return f"agent-{digest}"

    return paths.read_or_create_local_agent_id()


def identity_source(session_id: str | None = None) -> str:
    """Describe *how* :func:`resolve_agent_id` would resolve identity right now.

    Mirrors the precedence in ``resolve_agent_id`` so ``agent-sync whoami`` can
    tell an agent whether it is acting under an explicit ``AGENT_SYNC_ID`` (the
    thing parallel subagents must set), the auto-detected session id, or the
    per-repo fallback file.
    """
    if os.environ.get("AGENT_SYNC_ID"):
        return "AGENT_SYNC_ID env var"
    if (
        session_id
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("CLAUDE_SESSION_ID")
    ):
        return "Claude Code session id"
    return "per-repo local file"


# --- agent records ----------------------------------------------------------
def get_agent(conn: sqlite3.Connection, agent_id: str) -> Agent | None:
    row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
    return Agent.from_row(row) if row else None


def list_agents(conn: sqlite3.Connection) -> list[Agent]:
    rows = conn.execute("SELECT * FROM agents ORDER BY last_seen DESC").fetchall()
    return [Agent.from_row(r) for r in rows]


def ensure_agent(
    conn: sqlite3.Connection,
    agent_id: str,
    *,
    name: str | None = None,
    role: str | None = None,
    session_id: str | None = None,
    cwd: str | None = None,
    status: str = AGENT_ACTIVE,
    capabilities: str | None = None,
    checkout: str | None = None,
) -> Agent:
    """Insert or update an agent and refresh ``last_seen``.

    Only non-``None`` fields overwrite existing values, so a bare heartbeat keeps
    a previously-registered name and role intact. A first insert emits
    ``agent.join``; a status transition emits ``agent.status`` — a plain
    heartbeat emits nothing, because a heartbeat per hook invocation would swamp
    the event stream with noise no other agent can act on.
    """
    ts = now_iso()
    with transaction(conn):
        existing = conn.execute(
            "SELECT * FROM agents WHERE id = ?", (agent_id,)
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO agents
                   (id, name, role, session_id, cwd, status, current_task_id,
                    created_at, last_seen, capabilities, checkout)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)""",
                (
                    agent_id,
                    name or _default_name(agent_id, cwd),
                    role,
                    session_id,
                    cwd,
                    status,
                    ts,
                    ts,
                    capabilities,
                    checkout,
                ),
            )
            record_event(
                conn,
                "agent.join",
                agent_id=agent_id,
                subject=agent_id,
                data={"name": name or _default_name(agent_id, cwd), "role": role},
            )
        else:
            conn.execute(
                """UPDATE agents
                   SET name = COALESCE(?, name),
                       role = COALESCE(?, role),
                       session_id = COALESCE(?, session_id),
                       cwd = COALESCE(?, cwd),
                       capabilities = COALESCE(?, capabilities),
                       checkout = COALESCE(?, checkout),
                       status = ?,
                       last_seen = ?
                   WHERE id = ?""",
                (
                    name,
                    role,
                    session_id,
                    cwd,
                    capabilities,
                    checkout,
                    status,
                    ts,
                    agent_id,
                ),
            )
            if existing["status"] != status:
                record_event(
                    conn,
                    "agent.status",
                    agent_id=agent_id,
                    subject=agent_id,
                    data={"from": existing["status"], "to": status},
                )
    agent = get_agent(conn, agent_id)
    assert agent is not None  # just upserted
    return agent


def heartbeat(conn: sqlite3.Connection, agent_id: str) -> Agent:
    """Touch ``last_seen`` and re-activate the agent (creating it if needed)."""
    return ensure_agent(conn, agent_id, status=AGENT_ACTIVE)


def set_agent_status(conn: sqlite3.Connection, agent_id: str, status: str) -> None:
    with transaction(conn):
        row = conn.execute(
            "SELECT status FROM agents WHERE id = ?", (agent_id,)
        ).fetchone()
        conn.execute(
            "UPDATE agents SET status = ?, last_seen = ? WHERE id = ?",
            (status, now_iso(), agent_id),
        )
        if row is not None and row["status"] != status:
            record_event(
                conn,
                "agent.status",
                agent_id=agent_id,
                subject=agent_id,
                data={"from": row["status"], "to": status},
            )


def set_current_task(
    conn: sqlite3.Connection, agent_id: str, task_id: str | None
) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE agents SET current_task_id = ?, last_seen = ? WHERE id = ?",
            (task_id, now_iso(), agent_id),
        )


def effective_status(agent: Agent, *, at: datetime | None = None) -> str:
    """Live status taking ``last_seen`` into account.

    A stored ``active``/``idle`` status decays to ``stale`` and then ``offline``
    based on how long ago the agent last checked in. This is what conflict checks
    use, so a crashed session never blocks others forever.
    """
    if agent.status == AGENT_OFFLINE:
        return AGENT_OFFLINE
    moment = at or now()
    age = moment - parse_iso(agent.last_seen)
    if age >= offline_after():
        return AGENT_OFFLINE
    if age >= stale_after():
        return AGENT_STALE
    return agent.status


def is_active(agent: Agent | None, *, at: datetime | None = None) -> bool:
    """True if *agent* exists and is currently working (``active``).

    This is a *liveness* question ("is anyone home right now?"), used for display
    and for choosing whom to talk to. It is deliberately **not** the question
    ownership asks — see :func:`holds_resources`.
    """
    return agent is not None and effective_status(agent, at=at) == AGENT_ACTIVE


def holds_resources(agent: Agent | None, *, at: datetime | None = None) -> bool:
    """True if *agent* still owns its locks and claimed tasks.

    Ownership must survive more than the ``active`` instant. Claude Code fires
    ``SessionEnd`` on ``/clear`` and on compaction, which parks the agent as
    ``idle`` while the same window is very much still working — under the old
    ``is_active`` rule that made every lock it held evaporate *immediately* and
    let another agent claim its task mid-flight (docs/ARCHITECTURE_AUDIT.md,
    P1-2). So ownership holds through ``idle`` too, and is released only by
    time: once the agent has not checked in for ``stale_after()`` it is presumed
    crashed and everything it held becomes reclaimable.

    ``offline`` — an explicit logout/exit, or a very long silence — never holds.
    """
    if agent is None:
        return False
    return effective_status(agent, at=at) in (AGENT_ACTIVE, AGENT_IDLE)


def gc_agents(conn: sqlite3.Connection) -> int:
    """Persist decayed statuses for stale/offline agents. Returns rows changed."""
    moment = now()
    changed = 0
    with transaction(conn):
        for row in conn.execute("SELECT * FROM agents").fetchall():
            agent = Agent.from_row(row)
            live = effective_status(agent, at=moment)
            if live in (AGENT_STALE, AGENT_OFFLINE) and live != agent.status:
                conn.execute(
                    "UPDATE agents SET status = ? WHERE id = ?", (live, agent.id)
                )
                record_event(
                    conn,
                    "agent.stale" if live == AGENT_STALE else "agent.offline",
                    agent_id=agent.id,
                    subject=agent.id,
                    data={"from": agent.status, "to": live},
                )
                changed += 1
    return changed


def agent_capabilities(agent: Agent | None) -> set[str]:
    """Normalized capability set declared by *agent* (role counts as one).

    Capabilities are a flat, comma-separated, lower-cased list — deliberately
    dumb, because their only job is to let ``claim-next`` skip work this session
    is not equipped for. The agent's ``role`` is folded in so an agent that only
    ever ran ``register --role backend`` still matches ``--requires backend``.
    """
    if agent is None:
        return set()
    raw = f"{agent.capabilities or ''},{agent.role or ''}"
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _default_name(agent_id: str, cwd: str | None) -> str:
    """Pick a friendly default name when an agent registers implicitly."""
    if cwd:
        base = Path(cwd).name
        if base:
            return base
    return agent_id
