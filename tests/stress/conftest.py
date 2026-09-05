"""Fixtures for the multi-process stress suite.

Every test here is marked ``stress`` and excluded from the default ``pytest``
run (see ``pyproject.toml``): they spawn dozens of interpreters and take
seconds, not milliseconds. Run them with ``pytest -m stress`` — the ``-m`` is
required even when naming this directory, since the default deselection in
``addopts`` applies there too.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def pytest_collection_modifyitems(items):
    """Mark every test in this package ``stress``, without repeating the mark.

    This has to happen at *collection* time: an autouse fixture that adds the
    marker runs too late for ``-m 'not stress'`` to deselect anything, so the
    slow suite would silently run on every plain ``pytest``.
    """
    here = Path(__file__).parent
    for item in items:
        try:
            inside = Path(str(item.fspath)).parent == here
        except (TypeError, ValueError):  # pragma: no cover - defensive
            continue
        if inside:
            item.add_marker(pytest.mark.stress)


@pytest.fixture
def coord_root(tmp_path, monkeypatch) -> Path:
    """An isolated coordination domain (a bare directory, no git needed)."""
    monkeypatch.delenv("AGENT_SYNC_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("AGENT_SYNC_ROOT", str(tmp_path))
    (tmp_path / ".claude").mkdir(exist_ok=True)
    return tmp_path


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def git_repo_with_worktree(tmp_path, monkeypatch):
    """A real git repo plus a linked worktree, for the worktree-domain tests.

    ``AGENT_SYNC_ROOT`` is deliberately *unset* here: these tests exercise the
    real repo/worktree discovery path, which the override would bypass.
    """
    monkeypatch.delenv("AGENT_SYNC_ROOT", raising=False)
    monkeypatch.delenv("AGENT_SYNC_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", ".", cwd=main)
    _git("config", "user.email", "test@example.invalid", cwd=main)
    _git("config", "user.name", "test", cwd=main)
    (main / "src").mkdir()
    (main / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", "-A", cwd=main)
    _git("commit", "-qm", "init", cwd=main)
    linked = tmp_path / "linked"
    _git("worktree", "add", "-q", "-b", "feature", str(linked), cwd=main)
    return main, linked
