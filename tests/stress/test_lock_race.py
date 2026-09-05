"""Mutual exclusion under contention: the core promise of a file lock.

Two separate claims are tested here, and they are not the same claim:

* **Non-blocking** ``lock``: N agents grab for one file at the same instant;
  exactly one wins and the rest are *told they lost* (``LockConflict``, exit 2),
  never silently waved through.
* **Blocking** ``lock --wait``: N agents queue for one file; every one of them
  eventually gets it, and no two are ever inside the critical section at the
  same time. This is the property a polling waiter can plausibly violate, so it
  is measured directly from the timestamps each worker recorded.

Nothing here asserts *who* wins — that is a timing detail and asserting it would
make the test flaky for no gain.
"""

from __future__ import annotations

from . import harness

HOT_FILE = "src/hot.py"


def test_only_one_agent_wins_a_contested_lock(coord_root):
    """12 agents, one file, one instant: exactly one lock exists afterwards."""
    results = harness.run_swarm(coord_root, 12, "lock", args=["--file", HOT_FILE])

    winners = [r for r in results if r.ok]
    losers = [r for r in results if not r.ok]

    assert len(winners) == 1, (
        "exactly one agent may hold a contested lock; "
        f"got {[w.agent_id for w in winners]}"
    )
    assert all(r.error == "LockConflict" for r in losers), (
        "every loser must be refused with a LockConflict, not an unexpected error: "
        f"{sorted({r.error for r in losers})}"
    )

    conn = harness.open_db(coord_root)
    try:
        rows = conn.execute("SELECT * FROM locks").fetchall()
        assert len(rows) == 1, "one file, one row — no shadow duplicates"
        assert rows[0]["owner_agent_id"] == winners[0].agent_id
        # The event log must agree with the table: one acquisition, no takeover.
        acquired = conn.execute(
            "SELECT * FROM events WHERE type = 'lock.acquired'"
        ).fetchall()
        assert len(acquired) == 1
    finally:
        conn.close()


def test_case_variants_are_one_lock_on_a_folding_filesystem(coord_root):
    """``src/App.tsx`` and ``src/app.tsx`` must not be two locks where the FS folds.

    Forced on with ``AGENT_SYNC_CASE_SENSITIVE=0`` so the assertion holds on a
    Linux CI runner too — the bug is about the *rule*, not about the runner.
    """
    specs = [
        harness.Spec(
            f"case{i:02d}",
            "lock",
            args=["--file", variant],
            root=coord_root,
            env={"AGENT_SYNC_CASE_SENSITIVE": "0"},
        )
        for i, variant in enumerate(["src/App.tsx", "src/app.tsx", "SRC/APP.TSX"] * 4)
    ]
    results = harness.run_specs(specs)

    assert len([r for r in results if r.ok]) == 1
    conn = harness.open_db(coord_root)
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM locks").fetchone()["n"] == 1
    finally:
        conn.close()


def test_blocking_waiters_never_overlap(coord_root):
    """8 agents queue for one file; the critical sections never intersect."""
    results = harness.run_swarm(
        coord_root,
        8,
        "lock-wait",
        args=["--file", HOT_FILE, "--wait", "90", "--hold", "0.15"],
    )

    failed = [(r.agent_id, r.error, r.payload.get("message")) for r in results if not r.ok]
    assert failed == [], f"a waiter with a 90s budget must eventually win: {failed}"

    # Sort by entry and check each holder left before the next one entered.
    spans = sorted(
        (r.payload["entered"], r.payload["left"], r.agent_id) for r in results
    )
    for (_, left, who), (entered, _, next_who) in zip(spans, spans[1:], strict=False):
        assert left <= entered, (
            f"{who} was still holding {HOT_FILE} when {next_who} entered "
            f"({left:.4f} > {entered:.4f}) — mutual exclusion was violated"
        )

    conn = harness.open_db(coord_root)
    try:
        # Everyone acquired, everyone released: no lock left behind.
        assert conn.execute("SELECT COUNT(*) AS n FROM locks").fetchone()["n"] == 0
        acquired = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type = 'lock.acquired'"
        ).fetchone()["n"]
        assert acquired == 8
    finally:
        conn.close()
