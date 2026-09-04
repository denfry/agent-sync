"""``agent-sync doctor`` — diagnose an installation before it misleads someone.

Every check returns a :class:`Check` with a status, a human sentence, and (where
useful) a concrete fix. Nothing here mutates state: doctor is safe to run at any
time, including from a hook or a CI job, and it exits non-zero only when
something is genuinely broken.

The checks exist because each of them has a plausible silent-failure mode: a
database another client wrote in a newer schema, a lock namespace split by a
worktree, hooks that are configured but point at a command that is not on PATH,
a dependency cycle that quietly starves the task board.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__, adapters, db, git_utils, locks, paths, tasks
from .models import AGENT_STALE

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _python_check() -> Check:
    major, minor = sys.version_info[:2]
    if (major, minor) < (3, 10):
        return Check(
            "python",
            FAIL,
            f"Python {major}.{minor} is below the supported minimum (3.10).",
            "Install agent-sync under Python 3.10+.",
        )
    return Check("python", OK, f"Python {major}.{minor} ({sys.executable})")


def _path_check() -> Check:
    found = shutil.which("agent-sync")
    if found:
        return Check("cli-on-path", OK, f"`agent-sync` resolves to {found}")
    return Check(
        "cli-on-path",
        WARN,
        "`agent-sync` is not on PATH.",
        "Hooks and skills invoke it by name. Install with `pipx install "
        "claude-agent-sync`, or point hooks at the full interpreter path.",
    )


def _repo_check() -> list[Check]:
    checks: list[Check] = []
    root = paths.repo_root()
    checkout = paths.checkout_root()
    checks.append(Check("repo-root", OK, f"coordination domain: {root}"))
    if checkout.resolve() != root.resolve():
        checks.append(
            Check(
                "worktree",
                OK,
                f"linked worktree {checkout} shares the database in {root}; "
                f"its lock keys are namespaced `@{paths.checkout_id()}/…`",
            )
        )
    else:
        checks.append(Check("worktree", OK, "main worktree (no lock namespacing)"))
    git = git_utils.short_status()
    if git:
        checks.append(Check("git", OK, git))
    return checks


def _db_checks(conn: sqlite3.Connection) -> list[Check]:
    checks: list[Check] = []
    path = paths.db_path()
    size = path.stat().st_size if path.exists() else 0
    checks.append(Check("db-path", OK, f"{path} ({size / 1024:.1f} KiB)"))

    found = db.schema_version(conn)
    if found > db.SCHEMA_VERSION:
        checks.append(
            Check(
                "schema",
                FAIL,
                f"database is schema v{found}; this client understands "
                f"v{db.SCHEMA_VERSION}.",
                "Upgrade: pip install -U claude-agent-sync",
            )
        )
    else:
        checks.append(
            Check(
                "schema",
                OK,
                f"schema v{found} / protocol {db.PROTOCOL_VERSION} "
                f"(client {__version__})",
            )
        )

    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    if str(journal).lower() != "wal":
        checks.append(
            Check(
                "journal-mode",
                WARN,
                f"journal_mode is {journal}, not WAL; concurrent agents will "
                f"contend much more.",
                "Usually means the database sits on a filesystem without shared "
                "memory (some network mounts). Move the repo to a local disk.",
            )
        )
    else:
        checks.append(Check("journal-mode", OK, "WAL"))

    integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
    if str(integrity).lower() != "ok":
        checks.append(
            Check(
                "integrity",
                FAIL,
                f"SQLite reports: {integrity}",
                "Stop all agents and restore or delete "
                ".claude/coordination/state.sqlite (it is regenerable state).",
            )
        )
    else:
        checks.append(Check("integrity", OK, "quick_check passed"))
    return checks


def _state_checks(conn: sqlite3.Connection) -> list[Check]:
    checks: list[Check] = []
    moment = db.now()
    agents = db.list_agents(conn)
    live = [a for a in agents if db.holds_resources(a, at=moment)]
    stale = [a for a in agents if db.effective_status(a, at=moment) == AGENT_STALE]
    checks.append(
        Check(
            "agents",
            OK,
            f"{len(live)} holding resources / {len(agents)} known "
            f"({len(stale)} stale)",
        )
    )

    all_locks = locks.list_locks(conn, include_expired=True)
    live_locks = locks.list_locks(conn, at=moment)
    dead = len(all_locks) - len(live_locks)
    if dead:
        checks.append(
            Check(
                "locks",
                WARN,
                f"{len(live_locks)} live, {dead} expired/abandoned row(s) still "
                f"in the table.",
                "Run `agent-sync gc` (SessionStart does this automatically).",
            )
        )
    else:
        checks.append(Check("locks", OK, f"{len(live_locks)} live lock(s)"))

    cycles = tasks.dependency_cycles(conn)
    if cycles:
        rendered = "; ".join(" -> ".join(c) for c in cycles[:3])
        checks.append(
            Check(
                "task-graph",
                FAIL,
                f"{len(cycles)} dependency cycle(s): {rendered}. Every task in a "
                f"cycle waits forever and `claim-next` silently skips them all.",
                "Break the cycle: `agent-sync tasks --json` to inspect, then "
                "complete or cancel one of the tasks involved.",
            )
        )
    else:
        checks.append(Check("task-graph", OK, "no dependency cycles"))

    orphan = conn.execute(
        "SELECT COUNT(*) AS n FROM task_deps d "
        "LEFT JOIN tasks t ON t.id = d.depends_on_id WHERE t.id IS NULL"
    ).fetchone()["n"]
    if orphan:
        checks.append(
            Check(
                "task-deps",
                WARN,
                f"{orphan} dependency edge(s) point at tasks that no longer "
                f"exist; they are treated as satisfied.",
            )
        )
    return checks


def _integration_checks(repo: Path) -> list[Check]:
    checks: list[Check] = []
    detected = adapters.detect(repo)
    if detected:
        summary = ", ".join(f"{a.label} (L{a.level})" for a in detected)
        checks.append(Check("agents-detected", OK, summary))
    else:
        checks.append(
            Check(
                "agents-detected",
                WARN,
                "no known coding agent detected in this repo.",
                "Run `agent-sync install --target auto`.",
            )
        )

    settings_path = repo / ".claude" / "settings.json"
    if not settings_path.exists():
        checks.append(
            Check(
                "claude-hooks",
                WARN,
                "no .claude/settings.json — Claude Code hooks are not installed, "
                "so locks are advisory rather than enforced.",
                "Run `agent-sync install --target claude --write`.",
            )
        )
        return checks
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        checks.append(
            Check("claude-hooks", FAIL, f"cannot read {settings_path}: {exc}")
        )
        return checks

    configured = {
        hook.get("command")
        for entries in settings.get("hooks", {}).values()
        if isinstance(entries, list)
        for entry in entries
        if isinstance(entry, dict)
        for hook in entry.get("hooks", [])
        if isinstance(hook, dict)
    }
    wanted = {command for _event, _matcher, command in adapters.CLAUDE_HOOKS}
    missing = sorted(wanted - configured)
    if missing:
        status = FAIL if "agent-sync hook pre-tool-use" in missing else WARN
        checks.append(
            Check(
                "claude-hooks",
                status,
                f"{len(wanted) - len(missing)}/{len(wanted)} hooks configured; "
                f"missing: {', '.join(missing)}",
                "Run `agent-sync install --target claude --write`.",
            )
        )
    else:
        checks.append(
            Check("claude-hooks", OK, f"all {len(wanted)} hooks configured")
        )
    return checks


def _env_checks() -> list[Check]:
    checks: list[Check] = []
    env = {k: v for k, v in adapters.env_overrides().items() if v}
    if env:
        rendered = ", ".join(f"{k}={v}" for k, v in env.items())
        checks.append(Check("environment", OK, rendered))
    if os.environ.get("AGENT_SYNC_ROOT"):
        checks.append(
            Check(
                "root-override",
                WARN,
                "AGENT_SYNC_ROOT is set; every command is coordinating through "
                "that directory rather than the repo you are standing in.",
                "Unset it unless you are running tests.",
            )
        )
    return checks


def run_checks(conn: sqlite3.Connection) -> list[Check]:
    """Every diagnostic, in report order."""
    repo = paths.repo_root()
    checks: list[Check] = [_python_check(), _path_check()]
    checks.extend(_repo_check())
    checks.extend(_db_checks(conn))
    checks.extend(_state_checks(conn))
    checks.extend(_integration_checks(repo))
    checks.extend(_env_checks())
    return checks


def worst_status(checks: list[Check]) -> str:
    if any(c.status == FAIL for c in checks):
        return FAIL
    if any(c.status == WARN for c in checks):
        return WARN
    return OK


def render(checks: list[Check]) -> str:
    marks = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    lines = ["agent-sync doctor", ""]
    for check in checks:
        lines.append(f"[{marks[check.status]}] {check.name}: {check.detail}")
        if check.fix and check.status != OK:
            lines.append(f"         fix: {check.fix}")
    lines.append("")
    overall = worst_status(checks)
    lines.append(
        {
            OK: "All checks passed.",
            WARN: "Usable, with warnings above.",
            FAIL: "Broken — fix the FAIL lines before relying on coordination.",
        }[overall]
    )
    return "\n".join(lines) + "\n"
