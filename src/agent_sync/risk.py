"""Conflict prediction: "is it safe for me to touch this?"

File locks answer the *direct* question — two agents editing the same bytes.
They say nothing about the conflict that actually breaks multi-agent work: agent
A changes an API definition while agent B, in a different file, codes against
the old shape. Nobody's lock is violated and the repo still ends up wrong.

This module collects the cheap signals agent-sync already owns, plus one
optional external one, and turns them into a ranked answer:

``lock``          another live agent holds this exact file (hard block)
``task``          another agent's open task declares this file
``recent-edit``   another agent edited this file within the recency window
``cross-worktree``the same repo-relative path is held in a *different* checkout —
                  physically safe, but a merge conflict in waiting
``impact``        an indirect dependent of this file is locked/claimed by someone
                  else (needs an external impact provider — see below)

**Optional impact provider.** agent-sync does not parse code and will not grow a
dependency graph of its own. If a tool that already has one is installed, it is
asked; if not, everything above still works. The contract is a command that
prints JSON containing objects with a ``path`` key (``codebase-index --json
impact <file>`` matches it, and is the default when that binary is present).
Override with ``AGENT_SYNC_IMPACT_CMD``, using ``{file}`` as the placeholder.
Failures — missing binary, no index, bad JSON, timeout — degrade to "no impact
signal", never to an error.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass
from datetime import timedelta

from . import db, locks, messages, paths, tasks

# How far back an edit by another agent still counts as a warning signal.
RECENT_EDIT_WINDOW = timedelta(minutes=60)
# Impact lookups run inline in a CLI command; keep the ceiling low.
IMPACT_TIMEOUT_SECONDS = 8.0
IMPACT_MAX_PATHS = 40

SEVERITY_ORDER = {"blocked": 0, "high": 1, "medium": 2, "low": 3}


@dataclass
class Signal:
    """One reason a file might not be safe to edit right now."""

    kind: str
    severity: str
    file: str
    detail: str
    agent_id: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _impact_command(file_key: str) -> list[str] | None:
    """The impact-provider command line for *file_key*, or ``None`` if absent."""
    template = os.environ.get("AGENT_SYNC_IMPACT_CMD")
    if template:
        if "{file}" not in template:
            template = f"{template} {{file}}"
        return shlex.split(template.replace("{file}", shlex.quote(file_key)))
    if shutil.which("codebase-index"):
        return ["codebase-index", "--json", "impact", file_key]
    return None


def impact_paths(file_key: str) -> list[str]:
    """Files an external provider says depend on *file_key*. ``[]`` if unavailable.

    Deliberately forgiving: any failure means "we learned nothing", which is the
    same state agent-sync is in without the provider installed.
    """
    command = _impact_command(paths.repo_relative_path(file_key))
    if not command:
        return []
    try:
        result = subprocess.run(
            command,
            cwd=str(paths.checkout_root()),
            capture_output=True,
            text=True,
            timeout=IMPACT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0 or not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError):
        return []
    found: list[str] = []
    seen: set[str] = set()

    def walk(node: object) -> None:
        if len(found) >= IMPACT_MAX_PATHS:
            return
        if isinstance(node, dict):
            path = node.get("path")
            if isinstance(path, str) and path and path not in seen:
                seen.add(path)
                found.append(path)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return found


def _cross_worktree_key(file_key: str) -> str:
    return paths.repo_relative_path(file_key)


def signals_for(
    conn: sqlite3.Connection,
    file_key: str,
    agent_id: str,
    *,
    use_impact: bool = False,
    at=None,
) -> list[Signal]:
    """Every risk signal for *file_key* from *agent_id*'s point of view."""
    moment = at or db.now()
    out: list[Signal] = []

    lock = locks.active_lock_for(conn, file_key, at=moment)
    if lock is not None and lock.owner_agent_id != agent_id:
        owner = db.get_agent(conn, lock.owner_agent_id)
        owner_name = owner.name if owner else lock.owner_agent_id
        out.append(
            Signal(
                "lock",
                "blocked",
                file_key,
                f"locked by {owner_name} until {lock.expires_at}"
                + (f" ({lock.reason})" if lock.reason else ""),
                lock.owner_agent_id,
            )
        )

    for task in tasks.tasks_touching(conn, file_key):
        if task.owner_agent_id in (None, agent_id):
            continue
        owner = db.get_agent(conn, task.owner_agent_id)
        if not db.holds_resources(owner, at=moment):
            continue
        owner_name = owner.name if owner else task.owner_agent_id
        out.append(
            Signal(
                "task",
                "high",
                file_key,
                f"declared by {owner_name}'s task {task.id} ({task.title!r})",
                task.owner_agent_id,
            )
        )

    cutoff = (moment - RECENT_EDIT_WINDOW).isoformat()
    for act in messages.recent_edits(conn, limit=300):
        if act.file_path != file_key or act.agent_id in (None, agent_id):
            continue
        if act.created_at < cutoff:
            break
        who = db.get_agent(conn, act.agent_id)
        out.append(
            Signal(
                "recent-edit",
                "medium",
                file_key,
                f"{who.name if who else act.agent_id} edited this at "
                f"{act.created_at}",
                act.agent_id,
            )
        )
        break

    # Cross-worktree: same relative path, different checkout. Not a disk-level
    # collision (separate files), but the two edits meet at merge time.
    plain = _cross_worktree_key(file_key)
    for other in locks.list_locks(conn, at=moment):
        if other.file_path == file_key or other.owner_agent_id == agent_id:
            continue
        if _cross_worktree_key(other.file_path) != plain:
            continue
        owner = db.get_agent(conn, other.owner_agent_id)
        out.append(
            Signal(
                "cross-worktree",
                "medium",
                file_key,
                f"{owner.name if owner else other.owner_agent_id} holds the same "
                f"path in another checkout (`{other.file_path}`); safe on disk, "
                f"a merge conflict later",
                other.owner_agent_id,
            )
        )

    if use_impact:
        for dependent in impact_paths(file_key):
            key = paths.normalize_repo_path(dependent)
            if key == file_key:
                continue
            dep_lock = locks.active_lock_for(conn, key, at=moment)
            if dep_lock is not None and dep_lock.owner_agent_id != agent_id:
                owner = db.get_agent(conn, dep_lock.owner_agent_id)
                out.append(
                    Signal(
                        "impact",
                        "high",
                        file_key,
                        f"`{key}` depends on this file and is locked by "
                        f"{owner.name if owner else dep_lock.owner_agent_id}; "
                        f"changing this shape will land under them",
                        dep_lock.owner_agent_id,
                    )
                )
                continue
            for task in tasks.tasks_touching(conn, key):
                if task.owner_agent_id in (None, agent_id):
                    continue
                owner = db.get_agent(conn, task.owner_agent_id)
                if not db.holds_resources(owner, at=moment):
                    continue
                out.append(
                    Signal(
                        "impact",
                        "medium",
                        file_key,
                        f"`{key}` depends on this file and is part of "
                        f"{owner.name if owner else task.owner_agent_id}'s task "
                        f"{task.id}",
                        task.owner_agent_id,
                    )
                )
                break

    out.sort(key=lambda s: (SEVERITY_ORDER.get(s.severity, 9), s.kind))
    return out


def assess(
    conn: sqlite3.Connection,
    files: list[str],
    agent_id: str,
    *,
    use_impact: bool = False,
) -> dict:
    """Structured risk report for *files*, ready for JSON or rendering."""
    moment = db.now()
    per_file: list[dict] = []
    worst = "low"
    for raw in files:
        key = paths.normalize_repo_path(raw)
        signals = signals_for(
            conn, key, agent_id, use_impact=use_impact, at=moment
        )
        verdict = signals[0].severity if signals else "clear"
        if signals and SEVERITY_ORDER.get(verdict, 9) < SEVERITY_ORDER.get(worst, 9):
            worst = verdict
        per_file.append(
            {
                "file": key,
                "verdict": verdict,
                "safe_to_edit": not any(s.severity == "blocked" for s in signals),
                "signals": [s.as_dict() for s in signals],
            }
        )
    return {
        "agent_id": agent_id,
        # None = not asked for; False = asked for but unavailable. Only the
        # second case is worth telling the caller about.
        "impact_provider": (bool(_impact_command("x")) if use_impact else None),
        "worst": worst if any(f["signals"] for f in per_file) else "clear",
        "files": per_file,
    }


def render(report: dict) -> str:
    """Human-readable form of :func:`assess`."""
    lines: list[str] = []
    for entry in report["files"]:
        head = "SAFE" if entry["verdict"] == "clear" else entry["verdict"].upper()
        lines.append(f"{head:<8} {entry['file']}")
        for signal in entry["signals"]:
            lines.append(f"         [{signal['kind']}] {signal['detail']}")
    if not lines:
        lines.append("no files given")
    if report.get("impact_provider") is False:
        lines.append("")
        lines.append(
            "(no impact provider available — indirect dependency conflicts were "
            "not checked; install codebase-index or set AGENT_SYNC_IMPACT_CMD)"
        )
    return "\n".join(lines) + "\n"
