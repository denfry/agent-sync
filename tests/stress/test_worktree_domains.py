"""Regression guard for P0-2: lock keys in a linked git worktree.

The bug, in one sentence: **inside a linked worktree the PreToolUse hook waved
every locked edit through.**

Why. ``repo_root()`` deliberately collapses every linked worktree onto the *main*
worktree, so all branches of one repo share a single ``state.sqlite`` — that part
is right, and it is what makes cross-branch coordination possible at all. The
mistake was using the same function to answer a different question: "which tree
is this file relative to?". Running ``agent-sync lock src/app.py`` from
``/repo-linked`` recorded the key ``src/app.py`` (resolved against ``/repo``,
which silently succeeds), while the hook — handed the absolute path
``/repo-linked/src/app.py`` by Claude Code — could not make it relative to
``/repo`` and fell back to the raw absolute string. Two keys, never equal, so the
lookup found nothing and the hook returned 0.

The fix splits ``checkout_root()`` (which tree am I editing?) from ``repo_root()``
(where does the shared database live?), and namespaces keys taken in a linked
worktree as ``@<worktree>/<path>``. That gives the second property tested here:
the same relative path in two worktrees is two *physically different* files, so
locking one must not block the other.

These tests run with ``AGENT_SYNC_ROOT`` unset on purpose. The override is what
tests normally use for isolation, and it would bypass exactly the discovery code
the bug lived in.
"""

from __future__ import annotations

from . import harness

REL = "src/app.py"


def _lock_keys(main):
    conn = harness.open_db_at(harness.coordination_db(main))
    try:
        return {
            row["file_path"]: row["owner_agent_id"]
            for row in conn.execute("SELECT * FROM locks").fetchall()
        }
    finally:
        conn.close()


def test_worktrees_share_one_database_but_not_one_lock_namespace(
    git_repo_with_worktree,
):
    """Same relative path, two checkouts: two files, two locks, no false conflict."""
    main, linked = git_repo_with_worktree

    results = harness.run_specs(
        [
            harness.Spec("main-agent", "lock", args=["--file", REL], cwd=main),
            harness.Spec("wt-agent", "lock", args=["--file", REL], cwd=linked),
        ]
    )
    assert [r.agent_id for r in results if not r.ok] == [], (
        "two agents editing physically distinct files must both succeed: "
        f"{[(r.agent_id, r.error, r.payload.get('message')) for r in results]}"
    )

    keys = _lock_keys(main)
    assert keys == {REL: "main-agent", f"@{linked.name}/{REL}": "wt-agent"}, (
        "the linked worktree's lock must live in its own key namespace"
    )

    # One database, shared: both agents are visible to each other.
    conn = harness.open_db_at(harness.coordination_db(main))
    try:
        ids = {r["id"] for r in conn.execute("SELECT id FROM agents").fetchall()}
        assert {"main-agent", "wt-agent"} <= ids
        assert not (linked / ".claude" / "coordination" / "state.sqlite").exists(), (
            "a linked worktree must not spawn its own database"
        )
    finally:
        conn.close()


def test_the_hook_blocks_an_absolute_path_inside_a_linked_worktree(
    git_repo_with_worktree,
):
    """The exact shape that used to slip through: hook payload, absolute path."""
    main, linked = git_repo_with_worktree

    [holder] = harness.run_specs(
        [harness.Spec("holder", "lock", args=["--file", REL], cwd=linked)]
    )
    assert holder.ok
    assert holder.payload["key"] == f"@{linked.name}/{REL}"

    [intruder] = harness.run_specs(
        [
            harness.Spec(
                "intruder",
                "hook-pre-edit",
                args=["--file", str(linked / REL)],
                cwd=linked,
            )
        ]
    )
    assert intruder.payload["exit"] == 2, (
        "the PreToolUse hook must refuse an edit to a file locked by another "
        "agent, including when the path arrives absolute inside a linked worktree"
    )
    assert "BLOCKED" in intruder.stderr

    # And the refusal is recorded, so an operator can see the contention.
    conn = harness.open_db_at(harness.coordination_db(main))
    try:
        rows = conn.execute(
            "SELECT * FROM events WHERE type = 'lock.blocked_edit'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["subject"] == f"@{linked.name}/{REL}"
        assert rows[0]["agent_id"] == "intruder"
    finally:
        conn.close()


def test_the_hook_does_not_block_across_worktrees(git_repo_with_worktree):
    """A lock in the main tree must not stop an edit to the other tree's file."""
    main, linked = git_repo_with_worktree

    [holder] = harness.run_specs(
        [harness.Spec("holder", "lock", args=["--file", REL], cwd=main)]
    )
    assert holder.ok and holder.payload["key"] == REL

    [other, same] = harness.run_specs(
        [
            harness.Spec(
                "other", "hook-pre-edit", args=["--file", str(linked / REL)], cwd=linked
            ),
            harness.Spec(
                "same", "hook-pre-edit", args=["--file", str(main / REL)], cwd=main
            ),
        ]
    )
    assert other.payload["exit"] == 0, (
        "different worktree, different file on disk — blocking here would be a "
        "false positive that stalls a branch for no reason"
    )
    assert same.payload["exit"] == 2, "the main worktree's own file is still locked"


def test_the_owner_is_never_blocked_by_its_own_lock(git_repo_with_worktree):
    """Holding a lock must not lock you out of your own edit."""
    main, linked = git_repo_with_worktree

    [holder] = harness.run_specs(
        [harness.Spec("holder", "lock", args=["--file", REL], cwd=linked)]
    )
    assert holder.ok

    [self_edit] = harness.run_specs(
        [
            harness.Spec(
                "holder", "hook-pre-edit", args=["--file", str(linked / REL)], cwd=linked
            )
        ]
    )
    assert self_edit.payload["exit"] == 0


def test_contested_lock_inside_one_worktree_still_serializes(git_repo_with_worktree):
    """The namespacing must not weaken exclusion *within* a worktree."""
    main, linked = git_repo_with_worktree

    results = harness.run_specs(
        [
            harness.Spec(f"wt{i:02d}", "lock", args=["--file", REL], cwd=linked)
            for i in range(8)
        ]
    )
    winners = [r for r in results if r.ok]
    assert len(winners) == 1, f"got {[w.agent_id for w in winners]}"
    assert all(r.error == "LockConflict" for r in results if not r.ok)
    assert set(_lock_keys(main)) == {f"@{linked.name}/{REL}"}
