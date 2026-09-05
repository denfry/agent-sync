"""Regression guard for P0-1: concurrent cold start.

The original bug: ``connect()`` ran ``PRAGMA journal_mode=WAL`` on a fresh
database. That pragma needs a brief *exclusive* lock, and SQLite does **not**
route it through the busy handler — so ``busy_timeout`` did not help. With 24
processes opening the same new database at once, 17 of them died with
``database is locked``.

Why that was a P0 rather than an annoyance: every hook wraps its body in
``except Exception: return 0`` and fails *open*. A process that cannot open the
database does not warn — it silently waves the edit through. The observable
symptom of a broken lock check was therefore *no symptom at all*.

The invariant this test pins: **opening the coordination database concurrently
always succeeds.** Not "usually", not "after a retry the caller has to write" —
``db.connect()`` either returns a usable connection or the product is unsafe.
"""

from __future__ import annotations

from . import harness

# Enough processes to reliably lose the race on the old code (it failed at ~8),
# few enough to stay inside a CI runner's process budget.
SWARM = 24


def test_concurrent_cold_start_never_fails(coord_root):
    """24 processes opening one brand-new database all get a working handle."""
    assert not (coord_root / ".claude" / "coordination" / "state.sqlite").exists()

    results = harness.run_swarm(coord_root, SWARM, "open")

    failures = [(r.agent_id, r.error, r.stderr[-400:]) for r in results if not r.ok]
    assert failures == [], f"{len(failures)}/{SWARM} processes failed to open: {failures}"

    # And the database they raced to create is the one they all ended up using.
    conn = harness.open_db(coord_root)
    try:
        agents = conn.execute("SELECT COUNT(*) AS n FROM agents").fetchone()["n"]
        assert agents == SWARM, "every worker should have registered exactly once"
        # WAL is the goal, but a correct fallback journal mode is acceptable —
        # what is never acceptable is a failed open.
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() in {"wal", "delete", "truncate", "persist"}
    finally:
        conn.close()


def test_concurrent_warm_start_never_fails(coord_root):
    """The same, against a database that already exists (the common case)."""
    harness.open_db(coord_root).close()

    results = harness.run_swarm(coord_root, SWARM, "open", prefix="warm")

    assert [r.agent_id for r in results if not r.ok] == []
