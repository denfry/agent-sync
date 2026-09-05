"""What happens after an agent dies holding things.

``os._exit(9)`` skips every ``finally``, every atexit hook and every SessionEnd
handler — exactly like ``kill -9``, a closed laptop lid, or a crashed terminal.
Whatever the dead process was holding is still in the database, and the system
has to recover *without* an operator noticing.

The recovery rule this cycle settled on has two halves, and both are tested here
because getting either one wrong is a real failure mode:

* **Not immediately.** A silent session is not a dead session. Claude Code fires
  ``SessionEnd`` on ``/clear`` and on compaction, so an agent that is very much
  still working looks idle for a moment. Releasing its locks then would let
  another agent edit the file it is halfway through (P1-2).
* **But eventually.** Once the agent has not checked in for ``stale_after()``,
  it is presumed crashed and everything it held becomes reclaimable — without
  any human running a cleanup command.
"""

from __future__ import annotations

from datetime import timedelta

from . import harness

FILES = ["src/crashed.py", "src/also_crashed.py"]


def _seed_task_with_files(root) -> str:
    conn = harness.open_db(root)
    try:
        from agent_sync import tasks

        return tasks.create_task(conn, "work that will be abandoned", files=FILES).id
    finally:
        conn.close()


def _backdate(root, agent_id: str, minutes: int) -> None:
    """Age an agent's last check-in, the way real elapsed time would."""
    conn = harness.open_db(root)
    try:
        from agent_sync import db

        ts = (db.now() - timedelta(minutes=minutes)).isoformat()
        with db.transaction(conn):
            conn.execute("UPDATE agents SET last_seen = ? WHERE id = ?", (ts, agent_id))
    finally:
        conn.close()


def test_a_killed_agent_holds_then_releases(coord_root):
    """A hard-killed owner keeps its claim briefly, and loses it once stale."""
    task_id = _seed_task_with_files(coord_root)

    [dead] = harness.run_specs(
        [harness.Spec("doomed", "claim-and-die", root=coord_root)]
    )
    assert dead.payload.get("task") == task_id
    assert dead.returncode == 9, "the worker must really have been killed, not returned"

    # --- immediately after the crash: still owned, still locked ---------------
    conn = harness.open_db(coord_root)
    try:
        from agent_sync import db, locks

        held = locks.locks_held_by(conn, "doomed")
        assert {lock.file_path for lock in held} == set(FILES)
        assert db.holds_resources(db.get_agent(conn, "doomed")) is True
    finally:
        conn.close()

    [blocked] = harness.run_specs(
        [harness.Spec("survivor", "lock", args=["--file", FILES[0]], root=coord_root)]
    )
    assert blocked.error == "LockConflict", (
        "a session that merely went quiet must not have its locks taken; "
        "SessionEnd fires on /clear and on compaction"
    )

    [no_steal] = harness.run_specs(
        [harness.Spec("survivor", "claim", args=["--task", task_id], root=coord_root)]
    )
    assert no_steal.error == "TaskConflict"

    # --- once the staleness threshold passes: everything is reclaimable -------
    _backdate(coord_root, "doomed", minutes=20)  # STALE_AFTER is 15 minutes

    [taken] = harness.run_specs(
        [harness.Spec("survivor", "claim-next", root=coord_root)]
    )
    assert taken.ok and taken.payload["task"] == task_id, (
        "abandoned work must be redistributed automatically, with no operator step"
    )

    [relocked] = harness.run_specs(
        [harness.Spec("survivor", "lock", args=["--file", FILES[0]], root=coord_root)]
    )
    assert relocked.ok, "a dead agent's locks must not outlive it forever"

    conn = harness.open_db(coord_root)
    try:
        from agent_sync import db, locks

        assert db.holds_resources(db.get_agent(conn, "doomed")) is False
        # gc is a tidy-up, not a correctness requirement: the checks above
        # already passed *before* anyone ran it.
        db.gc_agents(conn)
        freed = locks.gc_locks(conn)
        assert freed >= 0
        row = conn.execute("SELECT status FROM agents WHERE id = 'doomed'").fetchone()
        assert row["status"] in ("stale", "offline")
    finally:
        conn.close()


def test_many_agents_crash_and_the_board_drains(coord_root):
    """Six agents claim and die; six replacements finish the board anyway."""
    conn = harness.open_db(coord_root)
    try:
        from agent_sync import tasks

        seeded = {tasks.create_task(conn, f"t{i}", files=[f"src/f{i}.py"]).id
                  for i in range(6)}
    finally:
        conn.close()

    dead = harness.run_specs(
        [harness.Spec(f"dead{i}", "claim-and-die", root=coord_root) for i in range(6)]
    )
    assert {r.payload["task"] for r in dead} == seeded, "each corpse held one task"
    assert all(r.returncode == 9 for r in dead)

    for i in range(6):
        _backdate(coord_root, f"dead{i}", minutes=20)

    revived = harness.run_swarm(coord_root, 6, "claim-next", prefix="live")
    reclaimed = [r.payload["task"] for r in revived if r.payload.get("task")]
    assert set(reclaimed) == seeded
    assert len(reclaimed) == len(set(reclaimed)), (
        "recovery must not hand one abandoned task to two replacements"
    )
