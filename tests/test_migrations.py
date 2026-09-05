"""Opening a database an older agent-sync wrote — and refusing a newer one.

agent-sync is installed per machine, not per repository, so two agents in one
repo can easily be running two different versions. The compatibility rule that
makes that safe is **additive-only schema evolution**: new tables, new nullable
or defaulted columns, new indexes — never a rename, a drop or a type change. An
older client then never meets a column it cannot write, and its own
``CREATE TABLE IF NOT EXISTS`` pass over a newer database is a no-op.

That rule has a limit, and the limit needs an escape hatch. A database stamped
*beyond* what this client understands is refused outright rather than
half-migrated by code that does not know what the new version means. Losing the
board is recoverable; silently corrupting it is not.

The schemas in ``tests/legacy_schemas/`` are copied verbatim out of the release
tags, so these tests migrate from what agent-sync **actually shipped**, not from
a reconstruction that might quietly agree with today's code. Every release since
v0.1.0 is covered; when a release changes the schema, add its file here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_sync import db, locks, messages, paths, tasks
from agent_sync.errors import IncompatibleSchema

SCHEMA_DIR = Path(__file__).parent / "legacy_schemas"
RELEASES = sorted(p.stem for p in SCHEMA_DIR.glob("v*.sql"))


def _seed(path: Path, schema_sql: str) -> None:
    """Build a pre-versioning database and fill it with a working board."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(path)
    try:
        raw.executescript(schema_sql)
        now = db.now_iso()
        raw.execute(
            "INSERT INTO agents (id, name, role, status, current_task_id, "
            "created_at, last_seen) VALUES "
            "('old-agent', 'veteran', 'backend', 'active', 'task-old', ?, ?)",
            (now, now),
        )
        raw.execute(
            "INSERT INTO tasks (id, title, description, status, owner_agent_id, "
            "priority, created_at, updated_at) VALUES ('task-old', 'legacy work', "
            "'from an older client', 'in_progress', 'old-agent', 3, ?, ?)",
            (now, now),
        )
        raw.execute(
            "INSERT INTO task_files (task_id, file_path) "
            "VALUES ('task-old', 'src/old.py')"
        )
        raw.execute(
            "INSERT INTO locks (file_path, owner_agent_id, reason, created_at, "
            "expires_at) VALUES ('src/old.py', 'old-agent', 'legacy lock', ?, ?)",
            (now, db.iso_in(60)),
        )
        raw.execute(
            "INSERT INTO messages (id, sender_agent_id, recipient, body, created_at) "
            "VALUES ('msg-old', 'old-agent', 'all', 'still here', ?)",
            (now,),
        )
        raw.execute(
            "INSERT INTO decisions (id, agent_id, body, created_at) "
            "VALUES ('dec-old', 'old-agent', 'we use SQLite', ?)",
            (now,),
        )
        raw.execute(
            "INSERT INTO activity (id, agent_id, event_type, body, tool_name, "
            "file_path, created_at) VALUES ('act-old', 'old-agent', 'edit', "
            "'Edit src/old.py', 'Edit', 'src/old.py', ?)",
            (now,),
        )
        raw.commit()
    finally:
        raw.close()


@pytest.fixture(params=RELEASES, ids=RELEASES)
def legacy_db(request, repo):
    """A populated database in the exact shape one released version wrote."""
    schema_sql = (SCHEMA_DIR / f"{request.param}.sql").read_text(encoding="utf-8")
    path = paths.db_path()
    _seed(path, schema_sql)
    return request.param, path


def test_the_released_schemas_are_all_present():
    """A guard against the fixture list silently emptying."""
    assert RELEASES, "no legacy schema fixtures found"
    assert "v0.1.0" in RELEASES, "the first release must stay covered"


def test_a_released_database_upgrades_in_place(legacy_db):
    _release, path = legacy_db
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 0

    conn = db.connect()
    try:
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        assert db.get_meta(conn, "protocol_version") == db.PROTOCOL_VERSION
    finally:
        conn.close()


def test_nothing_written_by_the_old_client_is_lost(legacy_db):
    conn = db.connect()
    try:
        agent = db.get_agent(conn, "old-agent")
        assert agent.role == "backend" and agent.current_task_id == "task-old"
        task = tasks.get_task(conn, "task-old")
        assert task.title == "legacy work" and task.owner_agent_id == "old-agent"
        assert task.priority == 3
        assert tasks.task_files(conn, "task-old") == ["src/old.py"]
        assert locks.active_lock_for(conn, "src/old.py").reason == "legacy lock"
        assert messages.get_message(conn, "msg-old").body == "still here"
        assert messages.list_decisions(conn)[0].body == "we use SQLite"
        assert messages.recent_activity(conn)[0].file_path == "src/old.py"
    finally:
        conn.close()


def test_added_columns_get_working_defaults(legacy_db):
    """A row written before a column existed must still behave correctly."""
    conn = db.connect()
    try:
        lock = locks.active_lock_for(conn, "src/old.py")
        assert lock.kind == "file", "an old lock must not become a resource lock"
        assert lock.is_resource is False
        message = messages.get_message(conn, "msg-old")
        assert message.reply_to is None and message.acked_at is None
        task = tasks.get_task(conn, "task-old")
        assert task.requires is None and task.blocked_reason is None
        assert db.agent_capabilities(db.get_agent(conn, "old-agent")) == {"backend"}
    finally:
        conn.close()


def test_the_new_tables_appear_and_work(legacy_db):
    conn = db.connect()
    try:
        for table in db.TABLE_NAMES:
            assert db.table_exists(conn, table), table
        assert db.latest_seq(conn) == 0, "the event log starts empty, not corrupt"
        tasks.create_task(conn, "post-migration")
        assert [e["type"] for e in db.events_since(conn, 0)] == ["task.created"]
    finally:
        conn.close()


def test_the_migrated_database_is_fully_usable(legacy_db):
    """Everything added this cycle works on a board an old client created."""
    conn = db.connect()
    try:
        db.ensure_agent(conn, "new-agent", name="new", capabilities="backend")
        task = tasks.create_task(
            conn, "new work", files=["src/new.py"], requires="backend",
            depends_on=["task-old"],
        )
        assert [t.id for t in tasks.unmet_dependencies(conn, task.id)] == ["task-old"]
        tasks.complete_task(conn, "old-agent", "task-old")
        tasks.claim_task(conn, "new-agent", task.id)
        locks.acquire_lock(conn, "new-agent", "src/new.py")
        parent = messages.send_message(conn, "new-agent", "all", "hello")
        messages.send_message(conn, "new-agent", "all", "reply", reply_to=parent.id)
        assert tasks.complete_task(conn, "new-agent", task.id).status == "done"
    finally:
        conn.close()


def test_migrating_twice_changes_nothing(legacy_db):
    db.connect().close()
    conn = db.connect()
    try:
        first = conn.execute(
            "SELECT name, sql FROM sqlite_master ORDER BY name"
        ).fetchall()
        db._upgrade(conn)  # force the DDL pass again
        second = conn.execute(
            "SELECT name, sql FROM sqlite_master ORDER BY name"
        ).fetchall()
        assert [tuple(r) for r in first] == [tuple(r) for r in second]
    finally:
        conn.close()


def test_a_partially_migrated_database_completes(repo):
    """The realistic failure: an upgrade interrupted between two migrations."""
    schema_sql = (SCHEMA_DIR / "v0.1.0.sql").read_text(encoding="utf-8")
    path = paths.db_path()
    _seed(path, schema_sql)
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE locks ADD COLUMN kind TEXT NOT NULL DEFAULT 'file'")
    raw.execute("ALTER TABLE messages ADD COLUMN reply_to TEXT")
    raw.commit()
    raw.close()

    conn = db.connect()
    try:
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        assert {"reply_to", "acked_at"} <= cols
        assert locks.active_lock_for(conn, "src/old.py") is not None
    finally:
        conn.close()


# --- refusing the future ---------------------------------------------------- #
def test_a_newer_schema_is_refused_rather_than_migrated(conn):
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(IncompatibleSchema) as exc:
        db.check_compatibility(conn)
    assert "refusing to write" in exc.value.message
    assert "pip install -U" in exc.value.message


def test_connect_refuses_to_open_a_newer_database(repo):
    conn = db.connect()
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.close()

    with pytest.raises(IncompatibleSchema):
        db.connect()


def test_the_current_schema_version_is_recorded_in_two_places(conn):
    """``user_version`` is the fast gate; ``meta`` is the human-readable copy."""
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert db.get_meta(conn, "schema_version") == str(db.SCHEMA_VERSION)


def test_every_migration_is_additive():
    """The compatibility promise, checked against the migration list itself.

    A rename or a drop would break an older client silently — it would keep
    writing a column that no longer exists, or stop writing one that is still
    required. A ``NOT NULL`` column without a default cannot even be added to a
    table that already has rows.
    """
    for table, column, decl in db.MIGRATIONS:
        assert table in db.TABLE_NAMES, table
        assert "NOT NULL" not in decl or "DEFAULT" in decl, (
            f"{table}.{column} is NOT NULL without a DEFAULT: existing rows "
            f"cannot satisfy it, so the migration would fail on a real database"
        )
