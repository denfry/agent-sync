"""Lock-key canonicalisation — the layer P0-2 was hiding in.

Every enforcement point compares *strings*. The CLI, the PreToolUse hook, the
MCP server and the task board all have to derive the same key for the same file,
or the comparison silently finds nothing and the lock is not a lock. These tests
pin that derivation directly, because a mismatch has no other symptom: the hook
returns 0 and the edit proceeds.

The one rule worth restating: ``repo_root()`` answers "where does the shared
database live?" and deliberately collapses linked worktrees onto the main one;
``checkout_root()`` answers "which tree is this path relative to?" and does not.
Using the first for the second was the bug.
"""

from __future__ import annotations

import subprocess

import pytest

from agent_sync import paths


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


@pytest.fixture
def worktrees(tmp_path, monkeypatch):
    """A real repo plus a linked worktree, with no ``AGENT_SYNC_ROOT`` override."""
    monkeypatch.delenv("AGENT_SYNC_ROOT", raising=False)
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", ".", cwd=main)
    _git("config", "user.email", "test@example.invalid", cwd=main)
    _git("config", "user.name", "test", cwd=main)
    (main / "src").mkdir()
    (main / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", "-A", cwd=main)
    _git("commit", "-qm", "init", cwd=main)
    linked = tmp_path / "wt-feature"
    _git("worktree", "add", "-q", "-b", "feature", str(linked), cwd=main)
    return main, linked


# --- the split ------------------------------------------------------------- #
def test_repo_root_collapses_a_linked_worktree_onto_the_main_one(worktrees):
    main, linked = worktrees
    assert paths.repo_root(linked) == main
    assert paths.db_path(linked) == paths.db_path(main)


def test_checkout_root_does_not_collapse(worktrees):
    main, linked = worktrees
    assert paths.checkout_root(linked) == linked
    assert paths.checkout_root(main) == main


def test_checkout_id_is_empty_for_the_main_worktree(worktrees):
    main, linked = worktrees
    assert paths.checkout_id(main) == ""
    assert paths.checkout_id(linked) == "wt-feature"


# --- key derivation -------------------------------------------------------- #
def test_relative_and_absolute_paths_produce_the_same_key(worktrees):
    """The CLI passes a relative path; the hook passes an absolute one."""
    main, _ = worktrees
    from_cli = paths.normalize_repo_path("src/app.py", main)
    from_hook = paths.normalize_repo_path(str(main / "src" / "app.py"), main)
    assert from_cli == from_hook == "src/app.py"


def test_a_linked_worktree_key_is_namespaced(worktrees):
    main, linked = worktrees
    assert paths.normalize_repo_path("src/app.py", linked) == "@wt-feature/src/app.py"
    assert (
        paths.normalize_repo_path(str(linked / "src" / "app.py"), linked)
        == "@wt-feature/src/app.py"
    )


def test_the_same_relative_path_in_two_worktrees_is_two_keys(worktrees):
    """Different files on disk; locking one must not block the other."""
    main, linked = worktrees
    assert paths.normalize_repo_path("src/app.py", main) != paths.normalize_repo_path(
        "src/app.py", linked
    )


def test_backslashes_and_dot_segments_normalize_away(repo):
    assert paths.normalize_repo_path("src/../src/app.py") == "src/app.py"
    assert paths.normalize_repo_path("./src/app.py") == "src/app.py"


def test_a_path_outside_the_checkout_stays_absolute(repo, tmp_path):
    """No repo-relative form exists, so the key is visibly not repo-relative."""
    outside = tmp_path.parent / "somewhere-else" / "file.py"
    key = paths.normalize_repo_path(str(outside))
    assert key.endswith("somewhere-else/file.py")
    assert key.startswith("/") or ":" in key  # posix or windows absolute


def test_repo_relative_path_strips_the_namespace():
    assert paths.repo_relative_path("@wt-feature/src/app.py") == "src/app.py"
    assert paths.repo_relative_path("src/app.py") == "src/app.py"


def test_resolve_key_to_file_round_trips_inside_a_worktree(worktrees):
    _, linked = worktrees
    key = paths.normalize_repo_path("src/app.py", linked)
    assert paths.resolve_key_to_file(key, linked) == linked / "src" / "app.py"


# --- case folding ---------------------------------------------------------- #
def test_case_sensitivity_follows_the_platform_unless_overridden(monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_CASE_SENSITIVE", "1")
    assert paths.case_insensitive_paths() is False
    monkeypatch.setenv("AGENT_SYNC_CASE_SENSITIVE", "0")
    assert paths.case_insensitive_paths() is True
    monkeypatch.delenv("AGENT_SYNC_CASE_SENSITIVE")
    assert paths.case_insensitive_paths() == paths._platform_case_insensitive()


def test_case_variants_are_one_lock_where_the_filesystem_folds(
    conn, make_agent, monkeypatch
):
    """``src/App.tsx`` and ``src/app.tsx`` are one file on Windows and macOS."""
    monkeypatch.setenv("AGENT_SYNC_CASE_SENSITIVE", "0")
    from agent_sync import locks
    from agent_sync.errors import LockConflict

    make_agent("a")
    make_agent("b")
    locks.acquire_lock(conn, "a", "src/App.tsx")
    with pytest.raises(LockConflict):
        locks.acquire_lock(conn, "b", "src/app.tsx")
    assert conn.execute("SELECT COUNT(*) AS n FROM locks").fetchone()["n"] == 1


def test_case_variants_are_two_locks_on_a_case_sensitive_volume(
    conn, make_agent, monkeypatch
):
    monkeypatch.setenv("AGENT_SYNC_CASE_SENSITIVE", "1")
    from agent_sync import locks

    make_agent("a")
    make_agent("b")
    locks.acquire_lock(conn, "a", "src/App.tsx")
    locks.acquire_lock(conn, "b", "src/app.tsx")
    assert conn.execute("SELECT COUNT(*) AS n FROM locks").fetchone()["n"] == 2
