"""The task board under simultaneous claims.

A task board that hands the same task to two agents is worse than no board: both
agents do the work, both edit the same files, and the coordination layer is the
thing that caused the collision. So the invariant is absolute — **a task is
handed out at most once** — and it has to hold when every agent asks at the same
instant, from a different process.

The ownership rules added this cycle get the same treatment: a task belongs to
the agent that claimed it, and another agent cannot claim it, complete it, or
otherwise steal it out from under them without ``--force``.
"""

from __future__ import annotations

from . import harness


def _seed_tasks(root, count: int) -> list[str]:
    conn = harness.open_db(root)
    try:
        from agent_sync import tasks

        return [tasks.create_task(conn, f"task {i}").id for i in range(count)]
    finally:
        conn.close()


def test_no_task_is_claimed_twice(coord_root):
    """10 tasks, 16 agents, one instant: every claim is distinct."""
    seeded = _seed_tasks(coord_root, 10)

    results = harness.run_swarm(coord_root, 16, "claim-next")

    assert [r.agent_id for r in results if not r.ok] == [], "claim-next must not error"
    claimed = [r.payload["task"] for r in results if r.payload.get("task")]
    assert len(claimed) == len(set(claimed)), (
        f"a task was handed to more than one agent: {sorted(claimed)}"
    )
    assert len(claimed) == 10, "all ten tasks should have found an owner"
    assert set(claimed) == set(seeded)
    # The six who found nothing must say so explicitly, not fail.
    assert len([r for r in results if r.payload.get("task") is None]) == 6

    conn = harness.open_db(coord_root)
    try:
        rows = conn.execute(
            "SELECT owner_agent_id, COUNT(*) AS n FROM tasks "
            "WHERE status = 'in_progress' GROUP BY owner_agent_id"
        ).fetchall()
        assert all(r["n"] == 1 for r in rows), "no agent should hold two tasks"
        # And the mirror on the agent side agrees with the task side.
        mismatch = conn.execute(
            "SELECT a.id FROM agents a JOIN tasks t ON t.owner_agent_id = a.id "
            "WHERE t.status = 'in_progress' AND "
            "(a.current_task_id IS NULL OR a.current_task_id != t.id)"
        ).fetchall()
        assert mismatch == [], "agents.current_task_id drifted from tasks.owner"
    finally:
        conn.close()


def test_one_task_many_claimants(coord_root):
    """The degenerate case: 12 agents, 1 task. Eleven are told no."""
    [task_id] = _seed_tasks(coord_root, 1)

    results = harness.run_specs(
        [
            harness.Spec(f"cl{i:02d}", "claim", args=["--task", task_id], root=coord_root)
            for i in range(12)
        ]
    )

    winners = [r for r in results if r.ok]
    assert len(winners) == 1, f"one task, one owner; got {[w.agent_id for w in winners]}"
    assert all(r.error == "TaskConflict" for r in results if not r.ok)

    conn = harness.open_db(coord_root)
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row["owner_agent_id"] == winners[0].agent_id
        assert row["status"] == "in_progress"
    finally:
        conn.close()


def test_a_non_owner_cannot_complete_someone_elses_task(coord_root):
    """P1: completion used to be unowned — anyone could close anyone's work."""
    [task_id] = _seed_tasks(coord_root, 1)
    conn = harness.open_db(coord_root)
    try:
        from agent_sync import db, tasks

        db.ensure_agent(conn, "owner", name="owner")
        tasks.claim_task(conn, "owner", task_id)
    finally:
        conn.close()

    results = harness.run_specs(
        [
            harness.Spec(
                f"thief{i:02d}", "complete", args=["--task", task_id], root=coord_root
            )
            for i in range(8)
        ]
    )

    assert [r.agent_id for r in results if r.ok] == [], (
        "no non-owner may complete a task another agent is working on"
    )
    assert all(r.error == "TaskConflict" for r in results)

    conn = harness.open_db(coord_root)
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row["status"] == "in_progress"
        assert row["owner_agent_id"] == "owner"
    finally:
        conn.close()
