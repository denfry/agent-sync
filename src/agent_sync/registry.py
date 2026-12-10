"""Cross-project presence registry.

Each repository keeps its own coordination database: locks, tasks and messages
never leak between projects. This module adds one small, per-user SQLite file
(``~/.agent-sync/registry.sqlite`` by default) where every agent mirrors *only*
its presence: id, name, role, which project it works in and when it was last
seen. That lets an agent in project A *see* that agents are busy in projects B
and C without being able to lock or claim anything there.

Talking to another project is a deliberate act: ``agent-sync send --project B``
writes a message into B's own database, where B's hooks deliver it as usual. The
skill tells agents to do that only when the user asks for it.

Environment:

* ``AGENT_SYNC_HOME`` moves the registry directory (tests use this).
* ``AGENT_SYNC_GLOBAL=0`` (or ``false``/``off``/``no``) disables the registry
  completely: nothing is published and no other projects are listed.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import db, paths
from .errors import NotFound, UsageError
from .models import AGENT_ACTIVE, AGENT_STATUSES, OPERATOR_ID, Agent, Message

REGISTRY_FILENAME = "registry.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS presence (
    agent_id     TEXT NOT NULL,
    project_root TEXT NOT NULL,
    project_name TEXT NOT NULL,
    name         TEXT NOT NULL,
    role         TEXT,
    status       TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    PRIMARY KEY (agent_id, project_root)
);
CREATE INDEX IF NOT EXISTS idx_presence_project ON presence(project_root);
"""


def enabled() -> bool:
    value = (os.environ.get("AGENT_SYNC_GLOBAL") or "").strip().lower()
    return value not in {"0", "false", "off", "no"}


def home_dir() -> Path:
    override = os.environ.get("AGENT_SYNC_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agent-sync"


def registry_path() -> Path:
    return home_dir() / REGISTRY_FILENAME


def _connect() -> sqlite3.Connection:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Short timeouts: this runs inside hooks, and the registry is optional.
    conn = sqlite3.connect(str(path), timeout=2.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=2000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def _project_key(root: Path) -> str:
    """Canonical string for a project root (case-folded on Windows)."""
    text = str(root.resolve())
    return os.path.normcase(text)


@dataclass
class RemoteAgent:
    agent_id: str
    name: str
    role: str | None
    status: str
    last_seen: str


@dataclass
class Project:
    root: str
    name: str
    agents: list[RemoteAgent]

    @property
    def active_count(self) -> int:
        return sum(1 for a in self.agents if a.status == AGENT_ACTIVE)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "root": self.root,
            "active_agents": self.active_count,
            "agents": [a.__dict__ for a in self.agents],
        }


def publish(agent: Agent, root: Path | None = None) -> None:
    """Upsert *agent*'s presence for the current project and prune old rows."""
    if not enabled() or agent.id == OPERATOR_ID:
        return
    project_root = root or paths.repo_root()
    conn = _connect()
    try:
        cutoff = (db.now() - db.offline_after()).isoformat()
        with db.transaction(conn):
            conn.execute("DELETE FROM presence WHERE last_seen < ?", (cutoff,))
            conn.execute(
                """INSERT INTO presence
                       (agent_id, project_root, project_name, name, role, status,
                        last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(agent_id, project_root) DO UPDATE SET
                       project_name = excluded.project_name,
                       name = excluded.name,
                       role = excluded.role,
                       status = excluded.status,
                       last_seen = excluded.last_seen""",
                (
                    agent.id,
                    _project_key(project_root),
                    project_root.name or str(project_root),
                    agent.name,
                    agent.role,
                    agent.status,
                    agent.last_seen,
                ),
            )
    finally:
        conn.close()


def _live_status(status: str, last_seen: str) -> str:
    """Decay a mirrored status by age, exactly like local agents decay."""
    probe = Agent(
        id="", name="", role=None, session_id=None, cwd=None, status=status,
        current_task_id=None, created_at=last_seen, last_seen=last_seen,
    )
    return db.effective_status(probe)


def list_projects(
    *, include_current: bool = False, include_inactive: bool = False
) -> list[Project]:
    """Projects with agents seen recently, current project excluded by default."""
    if not enabled() or not registry_path().exists():
        return []
    current = _project_key(paths.repo_root())
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM presence ORDER BY project_name, last_seen DESC"
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        raise UsageError(f"cannot read the project registry ({exc})") from None
    projects: dict[str, Project] = {}
    for row in rows:
        root = row["project_root"]
        if root == current and not include_current:
            continue
        # Another project's agent wrote this row: only known statuses pass.
        stored = row["status"] if row["status"] in AGENT_STATUSES else "unknown"
        try:
            live = _live_status(stored, row["last_seen"])
        except (TypeError, ValueError):
            continue  # malformed timestamp: skip the row
        if not include_inactive and live != AGENT_ACTIVE:
            continue
        project = projects.setdefault(
            root, Project(root=root, name=row["project_name"], agents=[])
        )
        project.agents.append(
            RemoteAgent(
                agent_id=row["agent_id"],
                name=row["name"],
                role=row["role"],
                status=live,
                last_seen=row["last_seen"],
            )
        )
    return list(projects.values())


def find_project(identifier: str) -> Project:
    """Resolve a project by name or root path among *other* known projects.

    A name shared by two different roots is ambiguous and must be given as a
    path. Only projects in the registry are reachable, so a typo can never make
    agent-sync create a database in some arbitrary directory.
    """
    if not identifier or not identifier.strip():
        raise UsageError("--project needs a project name or path")
    candidates = list_projects(include_inactive=True)
    key = identifier.strip()
    try:
        as_path = _project_key(Path(key).expanduser())
    except OSError:
        as_path = None
    by_path = [p for p in candidates if p.root == as_path]
    if by_path:
        return by_path[0]
    by_name = [p for p in candidates if p.name.lower() == key.lower()]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        roots = ", ".join(p.root for p in by_name)
        raise UsageError(
            f"project name {key!r} is ambiguous ({roots}); pass the path instead"
        )
    known = ", ".join(sorted(p.name for p in candidates)) or "none"
    raise NotFound(
        f"no other project named {key!r} has agents registered "
        f"(known: {known})"
    )


def project_db_path(project: Project) -> Path:
    db_file = Path(project.root) / ".claude" / paths.COORD_DIRNAME / paths.DB_FILENAME
    if not db_file.exists():
        raise NotFound(f"project {project.name!r} has no coordination database at {db_file}")
    return db_file


def sender_label(agent: Agent) -> str:
    """How a cross-project sender appears in the receiving project."""
    project = paths.repo_root().name or "project"
    return f"{agent.name}@{project}"


def send_to_project(
    conn: sqlite3.Connection,
    agent_id: str,
    project_identifier: str,
    recipient: str,
    body: str,
) -> tuple[Message, Project, str]:
    """Deliver *body* into another project's database.

    The message is written to *that* project's ``messages`` table with a sender
    label like ``backend@shop-api``, so its agents receive it through their own
    hooks and can answer with ``send --project <this project>``. Nothing else in
    the other project (locks, tasks) is touched. A note is logged locally.
    Returns ``(message, project, sender_label)``.
    """
    from . import messages

    project = find_project(project_identifier)
    me = db.get_agent(conn, agent_id) or db.ensure_agent(conn, agent_id)
    label = sender_label(me)
    remote = db.connect(project_db_path(project))
    try:
        msg = messages.send_message(
            remote, label, recipient, body,
            origin_project=paths.repo_root().name or "project",
        )
    finally:
        remote.close()
    messages.log_activity(
        conn,
        agent_id,
        event_type="message",
        body=f"sent {msg.id} to {recipient} in project {project.name}",
    )
    return msg, project, label
