"""Hard-killing agents mid-write must never corrupt the shared database.

This is the test that justifies "SQLite plus short transactions" as the whole
storage design. Six processes write continuously — creating tasks, taking locks,
sending messages, logging activity, completing tasks — and are then killed
unconditionally, at whatever instant they happen to be in. Some of them are
inside a transaction when they die.

Three things must hold afterwards, and all three are load-bearing:

* the file is **structurally intact** (``PRAGMA integrity_check``) — a corrupt
  database takes down every agent in the repo at once, and the recovery story is
  "delete it and lose the board";
* **no torn logical state** — an event and the state change it describes commit
  in the same transaction, so a ``task.created`` event with no task (or a task
  with no event) means ``--changes-since`` would lie to every agent that reads it;
* **the survivors keep working** — a killed peer must not leave the database in a
  state that blocks the next writer.

The test asserts nothing about *how much* work got done before the kill. That is
a timing detail; the invariants are about what is left behind.
"""

from __future__ import annotations

import time

from . import harness

CHURNERS = 6
CHURN_SECONDS = 2.0


def test_killing_writers_mid_transaction_leaves_a_sound_database(coord_root):
    """Six writers, killed at arbitrary instants, leave a usable board behind."""
    harness.open_db(coord_root).close()  # create the file before the swarm

    procs = harness.start_background(
        [harness.Spec(f"churn{i}", "churn", root=coord_root) for i in range(CHURNERS)]
    )
    try:
        time.sleep(CHURN_SECONDS)
        for proc in procs:
            proc.kill()  # TerminateProcess / SIGKILL: no cleanup path runs
    finally:
        for proc in procs:
            try:
                proc.communicate(timeout=30)
            except Exception:  # pragma: no cover - the process is already gone
                proc.kill()

    assert all(p.returncode not in (0, None) for p in procs), (
        "the workers must have been killed, not have exited on their own"
    )

    conn = harness.open_db(coord_root)
    try:
        # 1. Structural integrity.
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # The swarm has to have actually written something, or this proves nothing.
        written = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        assert written > 0, "the churn workers never got as far as writing"

        # 2. Events and the state they describe committed together.
        orphan_events = conn.execute(
            "SELECT e.seq FROM events e LEFT JOIN tasks t ON t.id = e.subject "
            "WHERE e.type = 'task.created' AND t.id IS NULL"
        ).fetchall()
        assert orphan_events == [], (
            "a task.created event with no task: the event log and the board "
            "disagree, and every --changes-since reader would act on a lie"
        )
        unlogged_tasks = conn.execute(
            "SELECT t.id FROM tasks t LEFT JOIN events e "
            "ON e.subject = t.id AND e.type = 'task.created' WHERE e.seq IS NULL"
        ).fetchall()
        assert unlogged_tasks == [], "a task exists that no event announced"

        completed = {
            row["subject"]
            for row in conn.execute(
                "SELECT subject FROM events WHERE type = 'task.completed'"
            ).fetchall()
        }
        ids = sorted(completed) or ["never-any-such-id"]
        placeholders = ",".join("?" for _ in ids)
        still_open = conn.execute(
            f"SELECT id FROM tasks WHERE id IN ({placeholders}) AND status != 'done'",
            ids,
        ).fetchall()
        assert still_open == [], "a task was announced done but never marked done"

        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type = 'message.sent'"
        ).fetchone()["n"]
        stored = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
        assert sent == stored, "message rows and message events drifted apart"

        # 3. The database is still writable by whoever comes next.
        from agent_sync import db, locks, tasks

        db.ensure_agent(conn, "survivor", name="survivor")
        task = tasks.create_task(conn, "after the massacre", files=["src/after.py"])
        lock = locks.acquire_lock(conn, "survivor", "src/after.py")
        assert lock.owner_agent_id == "survivor"
        assert tasks.claim_task(conn, "survivor", task.id).status == "in_progress"
        assert tasks.complete_task(conn, "survivor", task.id).status == "done"
    finally:
        conn.close()


def test_a_fresh_process_can_open_the_database_after_a_kill(coord_root):
    """The killed writers must not leave a lock or journal that blocks openers."""
    harness.open_db(coord_root).close()
    procs = harness.start_background(
        [harness.Spec(f"k{i}", "churn", root=coord_root) for i in range(4)]
    )
    time.sleep(1.5)
    for proc in procs:
        proc.kill()
    for proc in procs:
        try:
            proc.communicate(timeout=30)
        except Exception:  # pragma: no cover
            proc.kill()

    results = harness.run_swarm(coord_root, 8, "open", prefix="after")
    assert [(r.agent_id, r.error) for r in results if not r.ok] == []
