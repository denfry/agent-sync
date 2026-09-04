"""File lock operations with TTL and ownership semantics.

A lock conflicts with a new acquirer only when it is held by a *different* agent
that still owns its resources and has not expired. Expired locks and locks owned
by stale/offline agents are transparent: they can be taken over and are cleaned
up by :func:`gc_locks`.

Two details are load-bearing:

* **Ownership, not liveness.** Conflict checks ask :func:`agent_sync.db.holds_resources`,
  not ``is_active``. A session parked as ``idle`` (Claude Code fires ``SessionEnd``
  on ``/clear`` and on compaction) keeps its locks; only *time* — the staleness
  threshold — releases them. See docs/INVARIANTS.md.
* **One key per file.** On a case-insensitive filesystem ``src/App.tsx`` and
  ``src/app.tsx`` are the same file, so lookups fold case there; otherwise two
  agents could hold two "different" locks on one file.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime

from . import db, paths
from .db import DEFAULT_LOCK_TTL_MINUTES
from .errors import LockConflict
from .models import LOCK_FILE, Lock


def _lookup(conn: sqlite3.Connection, file_path: str) -> sqlite3.Row | None:
    """Find the lock row for *file_path*, folding case where the FS does.

    Returns the stored row (whose ``file_path`` is the *canonical* key already in
    the table) so callers update the existing row instead of inserting a second
    one that differs only in case.
    """
    if paths.case_insensitive_paths():
        return conn.execute(
            "SELECT * FROM locks WHERE file_path = ? COLLATE NOCASE", (file_path,)
        ).fetchone()
    return conn.execute(
        "SELECT * FROM locks WHERE file_path = ?", (file_path,)
    ).fetchone()


def active_lock_for(
    conn: sqlite3.Connection, file_path: str, *, at: datetime | None = None
) -> Lock | None:
    """Return the live lock on *file_path*, or ``None`` if free/expired.

    A lock is only "live" if it has not passed its ``expires_at`` *and* its owner
    still holds its resources. Otherwise the file is effectively unlocked.
    """
    moment = at or db.now()
    row = _lookup(conn, file_path)
    if row is None:
        return None
    lock = Lock.from_row(row)
    if db.parse_iso(lock.expires_at) <= moment:
        return None
    owner = db.get_agent(conn, lock.owner_agent_id)
    if not db.holds_resources(owner, at=moment):
        return None
    return lock


def acquire_lock(
    conn: sqlite3.Connection,
    agent_id: str,
    file_path: str,
    *,
    reason: str | None = None,
    ttl_minutes: int = DEFAULT_LOCK_TTL_MINUTES,
    kind: str = LOCK_FILE,
    checkout: str | None = None,
) -> Lock:
    """Acquire (or refresh) a lock on *file_path* for *agent_id*.

    Re-locking a file you already hold simply extends the TTL. Acquiring a file
    held live by someone else raises :class:`LockConflict` (exit code 2). *kind*
    distinguishes a normal file-path lock from an arbitrary named resource lock
    (``LOCK_RESOURCE``); both share the ``locks`` table keyed by *file_path*.

    The whole check-and-take runs inside one ``BEGIN IMMEDIATE`` transaction, so
    N agents racing for the same file serialize and exactly one wins.
    """
    moment = db.now()
    with db.transaction(conn):
        row = _lookup(conn, file_path)
        key = file_path
        if row is not None:
            existing = Lock.from_row(row)
            key = existing.file_path  # keep the canonical stored spelling
            still_valid = db.parse_iso(existing.expires_at) > moment
            owner = db.get_agent(conn, existing.owner_agent_id)
            owner_holds = db.holds_resources(owner, at=moment)
            if existing.owner_agent_id != agent_id and still_valid and owner_holds:
                owner_name = owner.name if owner else existing.owner_agent_id
                raise LockConflict(
                    f"{file_path} is locked by {owner_name} "
                    f"({existing.owner_agent_id}) until {existing.expires_at}"
                    + (f": {existing.reason}" if existing.reason else "")
                )
            takeover = existing.owner_agent_id != agent_id
        else:
            takeover = False

        created = moment.isoformat()
        expires = db.iso_in(ttl_minutes, _from=moment)
        conn.execute(
            """INSERT INTO locks
                   (file_path, owner_agent_id, reason, created_at, expires_at,
                    kind, checkout)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(file_path) DO UPDATE SET
                   owner_agent_id = excluded.owner_agent_id,
                   reason = excluded.reason,
                   created_at = excluded.created_at,
                   expires_at = excluded.expires_at,
                   kind = excluded.kind,
                   checkout = excluded.checkout""",
            (key, agent_id, reason, created, expires, kind, checkout),
        )
        db.record_event(
            conn,
            "lock.acquired",
            agent_id=agent_id,
            subject=key,
            data={
                "kind": kind,
                "expires_at": expires,
                "reason": reason,
                "takeover": takeover,
            },
        )
    out = _lookup(conn, key)
    return Lock.from_row(out)


def acquire_lock_blocking(
    conn: sqlite3.Connection,
    agent_id: str,
    file_path: str,
    *,
    reason: str | None = None,
    ttl_minutes: int = DEFAULT_LOCK_TTL_MINUTES,
    kind: str = LOCK_FILE,
    wait_seconds: float,
    poll_seconds: float = 0.5,
    checkout: str | None = None,
) -> Lock:
    """Like :func:`acquire_lock`, but wait up to *wait_seconds* for a busy lock.

    The conflicting holder may finish (unlock), go stale, or let the lock expire;
    we retry on a short interval until one of those frees it or the deadline
    passes, in which case the final :class:`LockConflict` propagates (exit 2,
    fail-closed contract preserved). The **CLI subprocess** does the sleeping, so
    an agent issues a single blocking call rather than spinning retries itself.
    """
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            return acquire_lock(
                conn,
                agent_id,
                file_path,
                reason=reason,
                ttl_minutes=ttl_minutes,
                kind=kind,
                checkout=checkout,
            )
        except LockConflict:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(poll_seconds, remaining))


def release_lock(
    conn: sqlite3.Connection,
    agent_id: str,
    file_path: str,
    *,
    force: bool = False,
) -> bool:
    """Release a lock. Returns ``True`` if a row was removed.

    Only the owner may release a lock unless *force* is given. Releasing a
    non-existent lock returns ``False`` rather than raising.
    """
    with db.transaction(conn):
        row = _lookup(conn, file_path)
        if row is None:
            return False
        lock = Lock.from_row(row)
        if not force and lock.owner_agent_id != agent_id:
            raise LockConflict(
                f"{file_path} is locked by {lock.owner_agent_id}; "
                f"use --force to override"
            )
        conn.execute("DELETE FROM locks WHERE file_path = ?", (lock.file_path,))
        db.record_event(
            conn,
            "lock.released",
            agent_id=agent_id,
            subject=lock.file_path,
            data={"forced": force and lock.owner_agent_id != agent_id},
        )
    return True


def list_locks(
    conn: sqlite3.Connection,
    *,
    include_expired: bool = False,
    at: datetime | None = None,
) -> list[Lock]:
    """List locks, by default only those that are currently live."""
    moment = at or db.now()
    rows = conn.execute("SELECT * FROM locks ORDER BY created_at").fetchall()
    locks = [Lock.from_row(r) for r in rows]
    if include_expired:
        return locks
    live: list[Lock] = []
    holders: dict[str, bool] = {}
    for lock in locks:
        if db.parse_iso(lock.expires_at) <= moment:
            continue
        if lock.owner_agent_id not in holders:
            owner = db.get_agent(conn, lock.owner_agent_id)
            holders[lock.owner_agent_id] = db.holds_resources(owner, at=moment)
        if not holders[lock.owner_agent_id]:
            continue
        live.append(lock)
    return live


def locks_held_by(
    conn: sqlite3.Connection, agent_id: str, *, at: datetime | None = None
) -> list[Lock]:
    """Live locks currently owned by *agent_id*."""
    return [lk for lk in list_locks(conn, at=at) if lk.owner_agent_id == agent_id]


def gc_locks(conn: sqlite3.Connection, *, at: datetime | None = None) -> int:
    """Delete expired locks and locks whose owner no longer holds resources.

    Returns the number of rows removed. This is the crash-recovery path: a
    session that died holding locks stops blocking anyone once it goes stale.
    """
    moment = at or db.now()
    removed = 0
    with db.transaction(conn):
        for row in conn.execute("SELECT * FROM locks").fetchall():
            lock = Lock.from_row(row)
            expired = db.parse_iso(lock.expires_at) <= moment
            owner = db.get_agent(conn, lock.owner_agent_id)
            abandoned = not db.holds_resources(owner, at=moment)
            if not (expired or abandoned):
                continue
            conn.execute("DELETE FROM locks WHERE file_path = ?", (lock.file_path,))
            db.record_event(
                conn,
                "lock.expired",
                agent_id=lock.owner_agent_id,
                subject=lock.file_path,
                data={"expired": expired, "owner_abandoned": abandoned},
            )
            removed += 1
    return removed
