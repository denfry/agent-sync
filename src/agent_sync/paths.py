"""Filesystem layout helpers.

Everything agent-sync stores lives under ``.claude/coordination`` inside the
target repository. Repo discovery walks upwards looking for a ``.git`` or
``.claude`` directory, which keeps the database stable no matter which
subdirectory a Claude Code session happens to be launched from.

The ``AGENT_SYNC_ROOT`` environment variable forces the repo root. Tests rely on
this to redirect all state into a temporary directory so they never touch the
real user home or working tree.
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import uuid
from pathlib import Path

COORD_DIRNAME = "coordination"
DB_FILENAME = "state.sqlite"
CURRENT_AGENT_FILENAME = "current-agent"

_MARKERS = (".git", ".claude")


def _worktree_main_root(worktree_dir: Path) -> Path | None:
    """Resolve the main worktree root for a *linked* git worktree, or ``None``.

    In a linked worktree ``.git`` is a *file* pointing at the real gitdir, and the
    coordination database must live with the **main** worktree so every worktree
    of one repo shares a single ``state.sqlite`` (otherwise agents on different
    branches never see each other — the very workflow the skill recommends).
    ``git rev-parse --git-common-dir`` returns the shared ``.git`` directory
    (e.g. ``/repo/.git``); its parent is the main worktree root. Returns ``None``
    on any failure so the caller can fall back to the worktree dir itself.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(worktree_dir),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    out = result.stdout.strip()
    if not out:
        return None
    common = Path(out)
    if not common.is_absolute():
        common = worktree_dir / common
    try:
        common = common.resolve()
    except OSError:
        return None
    return common.parent if common.name == ".git" else common


def repo_root(start: str | os.PathLike[str] | None = None) -> Path:
    """Return the repository root for *start* (defaults to the cwd).

    Resolution order:

    1. ``AGENT_SYNC_ROOT`` environment variable, if set.
    2. The nearest ancestor containing a ``.git`` or ``.claude`` marker. A linked
       git worktree (``.git`` is a *file*) resolves to its **main** worktree so
       all worktrees of one repo share a single coordination database.
    3. The starting directory itself, as a last resort.
    """
    override = os.environ.get("AGENT_SYNC_ROOT")
    if override:
        return Path(override).expanduser().resolve()

    base = Path(start) if start is not None else Path.cwd()
    base = base.resolve()
    for candidate in (base, *base.parents):
        for marker in _MARKERS:
            marker_path = candidate / marker
            if not marker_path.exists():
                continue
            if marker == ".git" and marker_path.is_file():
                shared = _worktree_main_root(candidate)
                if shared is not None:
                    return shared
            return candidate
    return base


def claude_dir(start: str | os.PathLike[str] | None = None) -> Path:
    return repo_root(start) / ".claude"


def coordination_dir(start: str | os.PathLike[str] | None = None) -> Path:
    return claude_dir(start) / COORD_DIRNAME


def db_path(start: str | os.PathLike[str] | None = None) -> Path:
    return coordination_dir(start) / DB_FILENAME


def current_agent_file(start: str | os.PathLike[str] | None = None) -> Path:
    return coordination_dir(start) / CURRENT_AGENT_FILENAME


def ensure_coordination_dir(start: str | os.PathLike[str] | None = None) -> Path:
    """Create ``.claude/coordination`` (and parents) if missing and return it."""
    path = coordination_dir(start)
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_or_create_local_agent_id(start: str | os.PathLike[str] | None = None) -> str:
    """Return a stable per-repo agent id, generating and persisting one if needed.

    This is the final fallback when neither ``AGENT_SYNC_ID`` nor a session id is
    available, so a lone session still gets a consistent identity across calls.
    """
    path = current_agent_file(start)
    if path.exists():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    ensure_coordination_dir(start)
    agent_id = f"agent-{uuid.uuid4().hex[:12]}"
    path.write_text(agent_id + "\n", encoding="utf-8")
    return agent_id


def checkout_root(start: str | os.PathLike[str] | None = None) -> Path:
    """Return the root of the checkout *start* lives in.

    This is deliberately **not** :func:`repo_root`. ``repo_root`` answers "where
    does the shared coordination database live?" and deliberately collapses every
    linked git worktree onto the main worktree so all of them coordinate through
    one database. ``checkout_root`` answers "which working tree am I editing?" —
    the directory a file path is actually relative to.

    Conflating the two was a lock-bypass bug: inside a linked worktree,
    ``agent-sync lock src/app.py`` recorded the key ``src/app.py`` (resolved
    against the *main* worktree, which happens to succeed) while the PreToolUse
    hook — handed an absolute path by Claude Code — could not make that path
    relative to the main worktree and fell back to the raw absolute string. The
    two keys never matched, so the hook waved every locked edit through. See
    docs/ARCHITECTURE_AUDIT.md, P0-2.
    """
    override = os.environ.get("AGENT_SYNC_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    base = Path(start) if start is not None else Path.cwd()
    try:
        base = base.resolve()
    except OSError:  # pragma: no cover - defensive
        return base
    for candidate in (base, *base.parents):
        for marker in _MARKERS:
            if (candidate / marker).exists():
                return candidate
    return base


def checkout_id(start: str | os.PathLike[str] | None = None) -> str:
    """A short label for the current checkout — ``""`` for the main worktree.

    Lock keys taken in a *linked* worktree are namespaced with this so two
    agents editing ``src/app.py`` in two different worktrees do not block each
    other over files that are physically distinct (and cannot clobber one
    another on disk). Cross-worktree overlap on the same relative path is a
    *merge-time* concern, surfaced as advice by ``agent-sync risk`` rather than
    enforced as a hard lock.
    """
    root = checkout_root(start)
    main = repo_root(start)
    try:
        if root.resolve() == main.resolve():
            return ""
    except OSError:  # pragma: no cover - defensive
        return ""
    return root.name


@functools.lru_cache(maxsize=1)
def _platform_case_insensitive() -> bool:
    return sys.platform in ("win32", "darwin", "cygwin")


def case_insensitive_paths() -> bool:
    """Whether file paths should be compared case-insensitively here.

    Windows and macOS default to case-insensitive filesystems, where
    ``src/App.tsx`` and ``src/app.tsx`` are the *same file*. Comparing lock keys
    case-sensitively there would let a second agent take a "different" lock on
    the same file. Override with ``AGENT_SYNC_CASE_SENSITIVE=1`` on a
    case-sensitive volume (or ``=0`` to force folding).
    """
    raw = os.environ.get("AGENT_SYNC_CASE_SENSITIVE")
    if raw:
        return raw.strip().lower() in {"0", "false", "no", "off"}
    return _platform_case_insensitive()


def normalize_repo_path(
    file_path: str, start: str | os.PathLike[str] | None = None
) -> str:
    """Normalize *file_path* into the canonical key locks are stored under.

    The key is forward-slashed and relative to the **checkout** the caller is
    working in, so the same physical file always produces the same key whether
    it arrived as ``src/app.ts`` from the CLI or as an absolute path from a hook
    payload. Files in a linked git worktree are prefixed with ``@<worktree>/``
    so they occupy their own lock namespace inside the shared database.

    A path that escapes the checkout (``../../elsewhere``, another repo, a
    symlink target outside the tree) has no repo-relative form; it is returned
    as a cleaned absolute posix string, which still works as a lock key and is
    visibly *not* repo-relative to a human reading ``agent-sync locks``.
    """
    root = checkout_root(start)
    raw = Path(file_path)
    candidate = raw if raw.is_absolute() else root / raw
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        try:
            return candidate.resolve().as_posix()
        except OSError:  # pragma: no cover - defensive
            return raw.as_posix()
    prefix = checkout_id(start)
    return f"@{prefix}/{rel}" if prefix else rel


def repo_relative_path(key: str) -> str:
    """Strip the ``@worktree/`` namespace from a lock key, for display/joins."""
    if key.startswith("@") and "/" in key:
        return key.split("/", 1)[1]
    return key


def resolve_key_to_file(
    key: str, start: str | os.PathLike[str] | None = None
) -> Path:
    """Map a lock key back to a filesystem path inside the current checkout."""
    rel = repo_relative_path(key)
    path = Path(rel)
    return path if path.is_absolute() else checkout_root(start) / path
