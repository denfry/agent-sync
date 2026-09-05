"""``agent-sync append`` under maximum contention.

``append`` exists because "read the file, add a line, write it back" is the
single most common way two agents destroy each other's work: both read the same
bytes, both write, one wins, and nothing reports the loss. The command takes the
file's lock, appends, and releases — so it is the one write path agent-sync
performs *itself*, which makes its correctness agent-sync's problem rather than
the agent's.

The invariant: **every append lands, exactly once, whole.** Not "usually all of
them" — a lost line here is a lost decision, changelog entry or note, and it is
silent. Line integrity matters as much as the count: a torn write would show up
as a line that is neither a whole token nor absent.
"""

from __future__ import annotations

from . import harness

SHARED = "notes/shared.md"
WRITERS = 10
LINES_EACH = 12


def test_every_concurrent_append_lands_exactly_once(coord_root):
    """10 processes × 12 appends to one file: 120 whole, distinct lines."""
    results = harness.run_swarm(
        coord_root,
        WRITERS,
        "append",
        args=["--file", SHARED, "--repeat", str(LINES_EACH)],
        prefix="w",
    )
    failed = [(r.agent_id, r.error, r.stderr[-300:]) for r in results if not r.ok]
    assert failed == [], f"an append with a 60s wait budget must succeed: {failed}"

    target = coord_root / SHARED
    lines = target.read_text(encoding="utf-8").splitlines()

    expected = {f"w{i:02d}-{j}" for i in range(WRITERS) for j in range(LINES_EACH)}
    assert len(lines) == len(expected), (
        f"expected {len(expected)} lines, found {len(lines)} — "
        "a lost or duplicated append is a silently lost edit"
    )
    assert set(lines) == expected, (
        "a line was torn or garbled: "
        f"{sorted(set(lines) ^ expected)[:5]}"
    )

    conn = harness.open_db(coord_root)
    try:
        # Every writer released what it took; nothing is left holding the file.
        assert conn.execute("SELECT COUNT(*) AS n FROM locks").fetchone()["n"] == 0
        acquired = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type = 'lock.acquired'"
        ).fetchone()["n"]
        released = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type = 'lock.released'"
        ).fetchone()["n"]
        assert acquired == released == WRITERS * LINES_EACH
    finally:
        conn.close()


def test_append_does_not_steal_a_lock_the_caller_already_held(coord_root):
    """P2 regression: appending under your own lock must not release it.

    An agent that locks a file for a multi-step edit and appends a note halfway
    through would otherwise silently lose the lock it is still relying on — and
    the next ``append`` from anyone else would succeed.
    """
    [result] = harness.run_specs(
        [
            harness.Spec(
                "longedit",
                "hold-and-append",
                args=["--file", SHARED, "--content", "midway note"],
                root=coord_root,
            )
        ]
    )
    assert result.ok, result.payload
    assert result.payload["still_held"] is True, (
        "append released a lock it did not take"
    )

    conn = harness.open_db(coord_root)
    try:
        rows = conn.execute("SELECT * FROM locks").fetchall()
        assert len(rows) == 1
        assert rows[0]["owner_agent_id"] == "longedit"
        assert rows[0]["reason"] == "long edit", (
            "the original lock must survive intact, not be re-taken as an append lock"
        )
    finally:
        conn.close()

    assert (coord_root / SHARED).read_text(encoding="utf-8") == "midway note\n"
