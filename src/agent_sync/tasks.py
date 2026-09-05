"""Task operations: create, claim, complete, block, release and lookup.

Tasks can be referenced by id or (case-insensitive) title in CLI commands, which
keeps the skill instructions readable (``claim-task "Update login UI"``).
Ownership rules mirror locks: a task held by an agent that still *holds its
resources* (active, or idle-but-not-yet-stale) cannot be claimed, completed or
blocked by anyone else without ``--force``.

The scheduler lives here too. :func:`claim_next_task` is the single atomic
"give me the safest useful task I can execute now" primitive: one
``BEGIN IMMEDIATE`` transaction picks a candidate and takes it, so N agents
calling it simultaneously never end up sharing a task.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from . import db, locks, paths
from .errors import LockConflict, NotFound, TaskConflict
from .models import (
    TASK_BLOCKED,
    TASK_CANCELLED,
    TASK_DONE,
    TASK_IN_PROGRESS,
    TASK_PENDING,
    Task,
)

# A dependency no longer blocks once it is done or cancelled (cancelled work will
# never complete, so waiting on it forever would deadlock the dependent).
_DEP_RESOLVED_STATUSES = (TASK_DONE, TASK_CANCELLED)


# --------------------------------------------------------------------------- #
# Creation and lookup
# --------------------------------------------------------------------------- #
def create_task(
    conn: sqlite3.Connection,
    title: str,
    *,
    description: str | None = None,
    files: Sequence[str] | None = None,
    priority: int = 0,
    depends_on: Sequence[str] | None = None,
    requires: str | None = None,
    created_by: str | None = None,
) -> Task:
    """Create a pending task and associate any *files* and dependencies with it.

    *depends_on* entries are task ids or titles, resolved up front so a typo
    fails fast (:class:`NotFound`). The task is claimable only once every
    dependency is done/cancelled (see :func:`unmet_dependencies`) and, when
    *requires* is set, only by an agent declaring that capability.

    Declared *files* are normalized to the same canonical keys locks use, so the
    scheduler can reason about overlap between a task and the locks other agents
    already hold without re-normalizing at read time.
    """
    task_id = db.new_id("task")
    ts = db.now_iso()
    with db.transaction(conn):
        dep_ids = [find_task(conn, dep).id for dep in depends_on or ()]
        conn.execute(
            """INSERT INTO tasks
               (id, title, description, status, owner_agent_id, priority,
                created_at, updated_at, completed_at, requires, created_by)
               VALUES (?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?)""",
            (
                task_id,
                title,
                description,
                TASK_PENDING,
                priority,
                ts,
                ts,
                _normalize_requires(requires),
                created_by,
            ),
        )
        for path in files or ():
            conn.execute(
                "INSERT INTO task_files (task_id, file_path) VALUES (?, ?)",
                (task_id, paths.normalize_repo_path(path)),
            )
        for dep_id in dep_ids:
            conn.execute(
                "INSERT OR IGNORE INTO task_deps (task_id, depends_on_id) "
                "VALUES (?, ?)",
                (task_id, dep_id),
            )
        db.record_event(
            conn,
            "task.created",
            agent_id=created_by,
            subject=task_id,
            data={"title": title, "priority": priority, "depends_on": dep_ids},
        )
    return get_task(conn, task_id)


def _normalize_requires(requires: str | None) -> str | None:
    if not requires:
        return None
    parts = [p.strip().lower() for p in requires.split(",") if p.strip()]
    return ",".join(parts) or None


def get_task(conn: sqlite3.Connection, task_id: str) -> Task:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise NotFound(f"No task with id {task_id!r}")
    return Task.from_row(row)


def find_task(conn: sqlite3.Connection, identifier: str) -> Task:
    """Resolve a task by exact id, else by case-insensitive title.

    Raises :class:`NotFound` if nothing matches and :class:`TaskConflict` if a
    title is ambiguous.
    """
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (identifier,)).fetchone()
    if row is not None:
        return Task.from_row(row)
    rows = conn.execute(
        "SELECT * FROM tasks WHERE lower(title) = lower(?) "
        "ORDER BY created_at, rowid",
        (identifier,),
    ).fetchall()
    if not rows:
        raise NotFound(f"No task matching {identifier!r}")
    if len(rows) > 1:
        raise TaskConflict(
            f"{identifier!r} matches {len(rows)} tasks; use the task id instead"
        )
    return Task.from_row(rows[0])


def list_tasks(conn: sqlite3.Connection, *, status: str | None = None) -> list[Task]:
    if status:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = ? "
            "ORDER BY priority DESC, created_at, rowid",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY "
            "CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 "
            "WHEN 'pending' THEN 2 WHEN 'done' THEN 3 ELSE 4 END, "
            "priority DESC, created_at, rowid"
        ).fetchall()
    return [Task.from_row(r) for r in rows]


def task_files(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT file_path FROM task_files WHERE task_id = ? ORDER BY file_path",
        (task_id,),
    ).fetchall()
    return [r["file_path"] for r in rows]


def tasks_touching(conn: sqlite3.Connection, file_key: str) -> list[Task]:
    """Open tasks that declare *file_key* among their files.

    The cheap half of conflict prediction: before editing a file, an agent can
    ask who *else* has already declared it as part of their work, even if they
    have not locked it yet.
    """
    rows = conn.execute(
        "SELECT t.* FROM tasks t JOIN task_files f ON f.task_id = t.id "
        "WHERE f.file_path = ? AND t.status IN (?, ?, ?) "
        "ORDER BY t.priority DESC, t.created_at, t.rowid",
        (file_key, TASK_PENDING, TASK_IN_PROGRESS, TASK_BLOCKED),
    ).fetchall()
    return [Task.from_row(r) for r in rows]


# --------------------------------------------------------------------------- #
# Dependencies
# --------------------------------------------------------------------------- #
def task_dependencies(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """Ids of the tasks *task_id* depends on (must finish first)."""
    rows = conn.execute(
        "SELECT depends_on_id FROM task_deps WHERE task_id = ? "
        "ORDER BY depends_on_id",
        (task_id,),
    ).fetchall()
    return [r["depends_on_id"] for r in rows]


def unmet_dependencies(conn: sqlite3.Connection, task_id: str) -> list[Task]:
    """Dependencies of *task_id* that are not yet resolved (done/cancelled).

    A dangling dependency id (the referenced task was deleted) is treated as met
    rather than blocking forever.
    """
    unmet: list[Task] = []
    for dep_id in task_dependencies(conn, task_id):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (dep_id,)).fetchone()
        if row is None:
            continue
        dep = Task.from_row(row)
        if dep.status not in _DEP_RESOLVED_STATUSES:
            unmet.append(dep)
    return unmet


def dependency_cycles(conn: sqlite3.Connection) -> list[list[str]]:
    """Every dependency cycle currently in the graph, as lists of task ids.

    A cycle is silent poison: each task in it waits forever on another, so
    ``claim-next`` skips them all and the board simply stops producing work with
    no error anywhere. :func:`add_dependency` refuses to create one; this finds
    cycles that pre-date the check (or were written by an older client) so
    ``agent-sync doctor`` can report them.
    """
    edges: dict[str, list[str]] = {}
    for row in conn.execute("SELECT task_id, depends_on_id FROM task_deps"):
        edges.setdefault(row["task_id"], []).append(row["depends_on_id"])

    cycles: list[list[str]] = []
    seen: set[str] = set()
    stack: list[str] = []
    on_stack: set[str] = set()

    def visit(node: str) -> None:
        if node in on_stack:
            cycles.append(stack[stack.index(node) :] + [node])
            return
        if node in seen:
            return
        seen.add(node)
        stack.append(node)
        on_stack.add(node)
        for nxt in edges.get(node, ()):
            visit(nxt)
        stack.pop()
        on_stack.discard(node)

    for node in list(edges):
        visit(node)
    return cycles


def _reaches(conn: sqlite3.Connection, start: str, target: str) -> bool:
    """True if *target* is reachable from *start* by following dependencies."""
    seen: set[str] = set()
    frontier = [start]
    while frontier:
        node = frontier.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        frontier.extend(task_dependencies(conn, node))
    return False


def add_dependency(
    conn: sqlite3.Connection, task_identifier: str, depends_on: str
) -> None:
    """Record that a task depends on another, refusing to create a cycle."""
    with db.transaction(conn):
        task = find_task(conn, task_identifier)
        dep = find_task(conn, depends_on)
        if task.id == dep.id:
            raise TaskConflict(f"Task {task.id} cannot depend on itself")
        if _reaches(conn, dep.id, task.id):
            raise TaskConflict(
                f"{dep.id} already depends (directly or transitively) on "
                f"{task.id}; adding this edge would create a dependency cycle "
                f"that nothing could ever unblock"
            )
        conn.execute(
            "INSERT OR IGNORE INTO task_deps (task_id, depends_on_id) VALUES (?, ?)",
            (task.id, dep.id),
        )


def dependents_unblocked_by(conn: sqlite3.Connection, task_id: str) -> list[Task]:
    """Pending tasks that depend on *task_id* and now have all deps resolved.

    Used after completing a task to surface work that just became claimable;
    "blocked by deps" is computed, so no status flip is needed to unblock them.
    """
    rows = conn.execute(
        "SELECT task_id FROM task_deps WHERE depends_on_id = ?", (task_id,)
    ).fetchall()
    unblocked: list[Task] = []
    for r in rows:
        dependent_id = r["task_id"]
        if unmet_dependencies(conn, dependent_id):
            continue
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (dependent_id,)
        ).fetchone()
        if row is not None and row["status"] == TASK_PENDING:
            unblocked.append(Task.from_row(row))
    return unblocked


# --------------------------------------------------------------------------- #
# Locking a task's files
# --------------------------------------------------------------------------- #
def lock_task_files(
    conn: sqlite3.Connection, agent_id: str, task_id: str
) -> tuple[list[str], list[str]]:
    """Best-effort: lock every file associated with *task_id* for *agent_id*.

    Paths are already stored in the canonical form the PreToolUse hook checks, so
    the locks actually guard edits. Returns ``(locked, conflicts)`` where
    *conflicts* holds human-readable messages for files another live agent
    already holds — the caller keeps the claim and just warns.
    """
    locked: list[str] = []
    conflicts: list[str] = []
    for raw in task_files(conn, task_id):
        norm = paths.normalize_repo_path(raw)
        try:
            locks.acquire_lock(conn, agent_id, norm, reason=f"task {task_id}")
            locked.append(norm)
        except LockConflict as exc:
            conflicts.append(exc.message)
    return locked, conflicts


# --------------------------------------------------------------------------- #
# Claiming
# --------------------------------------------------------------------------- #
def _owner_blocks(
    conn: sqlite3.Connection, task: Task, agent_id: str, *, at
) -> str | None:
    """Return a refusal message if someone else still owns *task*, else ``None``."""
    if not task.owner_agent_id or task.owner_agent_id == agent_id:
        return None
    owner = db.get_agent(conn, task.owner_agent_id)
    if not db.holds_resources(owner, at=at):
        return None
    owner_name = owner.name if owner else task.owner_agent_id
    return (
        f"Task {task.id} ({task.title!r}) is owned by {owner_name} "
        f"({task.owner_agent_id})"
    )


def claim_task(
    conn: sqlite3.Connection,
    agent_id: str,
    identifier: str,
    *,
    force: bool = False,
) -> Task:
    """Claim a task for *agent_id*, moving it to ``in_progress``.

    Refuses if the task is still owned by a *different* agent that holds its
    resources. Claiming a task you already own, or one whose previous owner has
    gone stale, is fine. A task with unfinished dependencies is refused unless
    *force* is set, so work is not started out of order by accident.
    """
    moment = db.now()
    with db.transaction(conn):
        task = find_task(conn, identifier)
        if task.status in (TASK_DONE, TASK_CANCELLED):
            raise TaskConflict(
                f"Task {task.id} is already {task.status} and cannot be claimed"
            )
        if not force:
            unmet = unmet_dependencies(conn, task.id)
            if unmet:
                names = ", ".join(f"{t.id} ({t.title!r})" for t in unmet)
                raise TaskConflict(
                    f"Task {task.id} depends on unfinished task(s): {names}. "
                    f"Use --force to claim anyway."
                )
        blocked = _owner_blocks(conn, task, agent_id, at=moment)
        if blocked:
            raise TaskConflict(blocked)
        _take(conn, agent_id, task, moment, reason="claim")
    return get_task(conn, task.id)


def _take(conn: sqlite3.Connection, agent_id: str, task: Task, moment, *, reason: str):
    """Assign *task* to *agent_id* (inside an already-open transaction)."""
    conn.execute(
        """UPDATE tasks
           SET owner_agent_id = ?, status = ?, updated_at = ?, blocked_reason = NULL
           WHERE id = ?""",
        (agent_id, TASK_IN_PROGRESS, moment.isoformat(), task.id),
    )
    conn.execute(
        "UPDATE agents SET current_task_id = ?, last_seen = ? WHERE id = ?",
        (task.id, moment.isoformat(), agent_id),
    )
    db.record_event(
        conn,
        "task.claimed",
        agent_id=agent_id,
        subject=task.id,
        data={
            "title": task.title,
            "reason": reason,
            "reclaimed_from": task.owner_agent_id
            if task.owner_agent_id and task.owner_agent_id != agent_id
            else None,
        },
    )


def _capability_gap(task: Task, capabilities: set[str]) -> list[str]:
    """Requirements of *task* that *capabilities* does not cover."""
    if not task.requires:
        return []
    needed = [p.strip().lower() for p in task.requires.split(",") if p.strip()]
    return [n for n in needed if n not in capabilities]


def _conflicting_files(
    conn: sqlite3.Connection, task: Task, agent_id: str, *, at
) -> list[str]:
    """Declared files of *task* currently locked by a different live agent."""
    busy: list[str] = []
    for key in task_files(conn, task.id):
        lock = locks.active_lock_for(conn, key, at=at)
        if lock is not None and lock.owner_agent_id != agent_id:
            busy.append(key)
    return busy


def candidate_tasks(
    conn: sqlite3.Connection,
    agent_id: str,
    *,
    include_abandoned: bool = True,
    capabilities: set[str] | None = None,
    avoid_conflicts: bool = False,
    at=None,
) -> tuple[list[Task], list[dict]]:
    """Rank claimable work for *agent_id*, and explain what was skipped.

    Returns ``(claimable, skipped)`` where *skipped* entries are
    ``{"task": Task, "reason": str, "detail": ...}``. This is the read-only core
    of the scheduler: ``claim-next`` takes ``claimable[0]``, and
    ``agent-sync next --explain`` shows the whole ranking plus the reasons, so
    "why is there nothing for me to do?" always has a concrete answer.

    Ordering is deterministic and total: priority (high first), then oldest
    first, then insertion order (``rowid``). The last tiebreak is not decoration
    — ``created_at`` has ~16 ms resolution on Windows, so tasks created in one
    burst share a timestamp routinely; breaking that tie on the random task id
    would hand out work in an order no human could predict from the board.
    """
    moment = at or db.now()
    caps = capabilities if capabilities is not None else set()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status IN (?, ?) "
        "ORDER BY priority DESC, created_at, rowid",
        (TASK_PENDING, TASK_IN_PROGRESS),
    ).fetchall()

    claimable: list[Task] = []
    skipped: list[dict] = []
    for row in rows:
        task = Task.from_row(row)
        if task.owner_agent_id == agent_id:
            skipped.append({"task": task, "reason": "already yours"})
            continue
        unmet = unmet_dependencies(conn, task.id)
        if unmet:
            skipped.append(
                {
                    "task": task,
                    "reason": "blocked by dependency",
                    "detail": [t.id for t in unmet],
                }
            )
            continue
        gap = _capability_gap(task, caps)
        if gap:
            skipped.append(
                {"task": task, "reason": "missing capability", "detail": gap}
            )
            continue
        if task.owner_agent_id:
            owner = db.get_agent(conn, task.owner_agent_id)
            if db.holds_resources(owner, at=moment):
                skipped.append(
                    {
                        "task": task,
                        "reason": "owned by a live agent",
                        "detail": task.owner_agent_id,
                    }
                )
                continue
            if not include_abandoned:
                skipped.append({"task": task, "reason": "abandoned (not reclaiming)"})
                continue
        if avoid_conflicts:
            busy = _conflicting_files(conn, task, agent_id, at=moment)
            if busy:
                skipped.append(
                    {"task": task, "reason": "files locked elsewhere", "detail": busy}
                )
                continue
        claimable.append(task)
    return claimable, skipped


def claim_next_task(
    conn: sqlite3.Connection,
    agent_id: str,
    *,
    include_abandoned: bool = True,
    capabilities: set[str] | None = None,
    avoid_conflicts: bool = False,
) -> Task | None:
    """Atomically claim the best available task for *agent_id*.

    This is the automatic distribution primitive: instead of naming a task, an
    agent calls this to be handed the next unit of work. Selection order is
    ``priority`` (high first), then oldest ``created_at``, then id — fully
    deterministic, so the same board hands out the same task every time.

    A task is *available* when it is ``pending`` (nobody owns it) or — when
    *include_abandoned* is set — ``in_progress`` but its owner no longer holds
    its resources, so a crashed session's work is automatically redistributed.
    ``blocked``, ``done`` and ``cancelled`` tasks are never auto-claimed; a task
    with an unfinished dependency is skipped (and becomes claimable
    automatically once the dependency completes); a task requiring a capability
    this agent has not declared is skipped; and with *avoid_conflicts* a task
    whose declared files another live agent has locked is skipped too, so the
    answer to "what is the *safest* useful task I can execute now?" is one call.

    Selection and assignment share one ``BEGIN IMMEDIATE`` transaction, which is
    what makes twenty simultaneous callers take twenty *different* tasks.

    Returns the claimed :class:`Task`, or ``None`` when nothing is available.
    """
    moment = db.now()
    with db.transaction(conn):
        claimable, _ = candidate_tasks(
            conn,
            agent_id,
            include_abandoned=include_abandoned,
            capabilities=capabilities,
            avoid_conflicts=avoid_conflicts,
            at=moment,
        )
        if not claimable:
            return None
        chosen = claimable[0]
        _take(conn, agent_id, chosen, moment, reason="claim-next")
        chosen_id = chosen.id
    return get_task(conn, chosen_id)


# --------------------------------------------------------------------------- #
# Finishing
# --------------------------------------------------------------------------- #
def complete_task(
    conn: sqlite3.Connection,
    agent_id: str,
    identifier: str,
    *,
    force: bool = False,
) -> Task:
    """Mark a task done and clear it as the owner's current task.

    Refuses when the task belongs to a *different* agent that still holds its
    resources: silently finishing someone else's in-flight work destroys the
    board's only record of who is doing what. ``--force`` (and the operator
    console) can still override.
    """
    ts = db.now_iso()
    moment = db.now()
    with db.transaction(conn):
        task = find_task(conn, identifier)
        if not force:
            blocked = _owner_blocks(conn, task, agent_id, at=moment)
            if blocked:
                raise TaskConflict(f"{blocked}; use --force to complete it anyway")
        conn.execute(
            """UPDATE tasks
               SET status = ?, completed_at = ?, updated_at = ?
               WHERE id = ?""",
            (TASK_DONE, ts, ts, task.id),
        )
        conn.execute(
            "UPDATE agents SET current_task_id = NULL, last_seen = ? "
            "WHERE current_task_id = ?",
            (ts, task.id),
        )
        db.record_event(
            conn,
            "task.completed",
            agent_id=agent_id,
            subject=task.id,
            data={"title": task.title, "owner": task.owner_agent_id},
        )
    return get_task(conn, task.id)


def block_task(
    conn: sqlite3.Connection,
    agent_id: str,
    identifier: str,
    reason: str,
    *,
    force: bool = False,
) -> Task:
    """Mark a task blocked, recording *reason* in its own column.

    The reason used to be appended to the description, which made it impossible
    to clear or read programmatically; it now lives in ``blocked_reason`` and is
    surfaced in ``tasks --json`` and the console.
    """
    ts = db.now_iso()
    moment = db.now()
    with db.transaction(conn):
        task = find_task(conn, identifier)
        if not force:
            blocked = _owner_blocks(conn, task, agent_id, at=moment)
            if blocked:
                raise TaskConflict(f"{blocked}; use --force to block it anyway")
        conn.execute(
            "UPDATE tasks SET status = ?, blocked_reason = ?, updated_at = ? "
            "WHERE id = ?",
            (TASK_BLOCKED, reason, ts, task.id),
        )
        db.record_event(
            conn,
            "task.blocked",
            agent_id=agent_id,
            subject=task.id,
            data={"title": task.title, "reason": reason},
        )
    return get_task(conn, task.id)


def release_task(
    conn: sqlite3.Connection,
    agent_id: str,
    identifier: str,
    *,
    force: bool = False,
) -> Task:
    """Hand a claimed task back to the pool (``pending``, unowned).

    The missing counterpart to ``claim``: an agent that picks up work it turns
    out it cannot do should be able to put it back rather than leaving it parked
    under its name until it goes stale.
    """
    ts = db.now_iso()
    moment = db.now()
    with db.transaction(conn):
        task = find_task(conn, identifier)
        if task.status in (TASK_DONE, TASK_CANCELLED):
            raise TaskConflict(f"Task {task.id} is already {task.status}")
        if not force:
            blocked = _owner_blocks(conn, task, agent_id, at=moment)
            if blocked:
                raise TaskConflict(f"{blocked}; use --force to release it anyway")
        conn.execute(
            "UPDATE tasks SET owner_agent_id = NULL, status = ?, updated_at = ? "
            "WHERE id = ?",
            (TASK_PENDING, ts, task.id),
        )
        conn.execute(
            "UPDATE agents SET current_task_id = NULL WHERE current_task_id = ?",
            (task.id,),
        )
        db.record_event(
            conn,
            "task.released",
            agent_id=agent_id,
            subject=task.id,
            data={"title": task.title, "previous_owner": task.owner_agent_id},
        )
    return get_task(conn, task.id)
