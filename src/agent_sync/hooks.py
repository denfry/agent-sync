"""Claude Code hook handlers.

Each handler reads a JSON event from stdin and returns a process exit code. The
guiding principle is **fail open**: malformed or empty input never crashes and
never blocks Claude — *except* for ``pre-tool-use``, which fails *closed* (exit
code 2) when it detects a real lock conflict, because that is the one case where
blocking the edit is the desired behaviour.

The functions accept the already-parsed ``payload`` plus optional ``conn`` /
output streams so tests can drive them without spawning a subprocess.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import TextIO

from . import clicalls, db, locks, messages, paths, render, shellwrites, tasks
from .models import AGENT_ACTIVE, AGENT_OFFLINE, Task

# Tools whose ``tool_input`` names the file they change, and the key holding it.
FILE_EDIT_TOOLS = {
    "Edit": "file_path",
    "Write": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
# Shell tools whose command is scanned for write targets (best effort; see
# :mod:`agent_sync.shellwrites`). The value says whether it is PowerShell.
SHELL_TOOLS = {"Bash": False, "PowerShell": True}

# PreToolUse/PostToolUse matcher covering every tool the hooks understand.
HOOK_TOOL_MATCHER = "|".join([*FILE_EDIT_TOOLS, *SHELL_TOOLS])


def read_hook_input(stream: TextIO | None = None) -> dict:
    """Parse a hook JSON payload from *stream*, returning ``{}`` on any problem.

    Claude Code may invoke a hook with no stdin (e.g. a manual test) or with
    content this version does not understand; in every such case we degrade to an
    empty dict so callers can fail open.
    """
    stream = stream or sys.stdin
    try:
        raw = stream.read()
    except (OSError, ValueError):
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _raw_subagent_id(payload: dict) -> str | None:
    raw = payload.get("agent_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _agent_id(payload: dict) -> str:
    return db.resolve_agent_id(
        payload.get("session_id"),
        payload.get("cwd"),
        subagent_id=_raw_subagent_id(payload),
    )


def _parent_id(payload: dict) -> str:
    """Return the session's own id, even when the hook fires inside a subagent."""
    return db.resolve_agent_id(payload.get("session_id"), payload.get("cwd"))


def _wrong_identity_message(payload: dict, agent_id: str) -> str | None:
    """Explain how to rerun an agent-sync call made without the subagent's id.

    A subagent's shell only knows the session id, so its ``agent-sync lock`` would
    belong to the parent session. Returns ``None`` if there is nothing to fix.
    """
    if payload.get("tool_name") != "Bash" or not db.is_subagent_id(agent_id):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    if not clicalls.misidentified(command, agent_id):
        return None
    fixed = clicalls.with_agent_id(command, agent_id)
    if fixed is not None:
        advice = f"Run this instead:\n{fixed}\n"
    else:
        advice = f"Set AGENT_SYNC_ID to {agent_id} for every agent-sync call in it.\n"
    return (
        "[agent-sync] NOT RUN: you are a subagent, and this command does not use "
        f"your own agent id. {advice}"
        "Use the same id for your later agent-sync calls. If your parent session "
        f"[{_parent_id(payload)}] holds the lock, you can still edit the file, but "
        "so can its other subagents.\n"
    )


def _heartbeat_hook_agent(
    conn: sqlite3.Connection, payload: dict, agent_id: str
) -> None:
    """Heartbeat *agent_id*; a subagent seen for the first time gets a name and role."""
    sub_id = _raw_subagent_id(payload)
    if sub_id is not None and db.get_agent(conn, agent_id) is None:
        raw_type = payload.get("agent_type")
        agent_type = (
            raw_type.strip()
            if isinstance(raw_type, str) and raw_type.strip()
            else None
        )
        short_sub = sub_id[:12]
        name = f"{agent_type} ({short_sub})" if agent_type else f"subagent ({short_sub})"
        db.ensure_agent(
            conn,
            agent_id,
            name=name,
            role=agent_type,
            session_id=payload.get("session_id"),
            cwd=payload.get("cwd"),
            status=AGENT_ACTIVE,
        )
        return
    db.heartbeat(conn, agent_id)


def _edited_path(payload: dict) -> str | None:
    """Return the file path an Edit/Write/MultiEdit/NotebookEdit event targets."""
    key = FILE_EDIT_TOOLS.get(payload.get("tool_name"))
    if key is None:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get(key)
    return path if isinstance(path, str) and path else None


_MSYS_DRIVE = re.compile(r"^/([a-zA-Z])(/|$)")


def _native_path(path: str) -> str:
    """Translate a Git Bash / MSYS path (``/d/proj/x``) to ``D:/proj/x`` on Windows.

    Claude Code's Bash tool runs Git Bash on Windows, so commands (and sometimes
    the working directory) use that spelling, which Windows Python would
    otherwise read as a path on the current drive.
    """
    if os.name != "nt":
        return path
    match = _MSYS_DRIVE.match(path)
    if not match:
        return path
    return f"{match.group(1).upper()}:/{path[match.end():]}"


def _shell_paths(payload: dict) -> list[str]:
    """Files a Bash/PowerShell command appears to write, as absolute-ish paths.

    Relative targets are resolved against the hook's ``cwd`` (the directory the
    shell runs in) rather than the repo root, so ``cd src && echo > a.py`` style
    commands from a subdirectory still map to the right repo-relative key.
    """
    tool = payload.get("tool_name")
    if tool not in SHELL_TOOLS:
        return []
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    command = tool_input.get("command")
    if not isinstance(command, str):
        return []
    targets = shellwrites.write_targets(command, powershell=SHELL_TOOLS[tool])
    cwd = payload.get("cwd")
    if isinstance(cwd, str):
        cwd = _native_path(cwd)
    out: list[str] = []
    for target in targets:
        candidate = Path(_native_path(target)).expanduser()
        if not candidate.is_absolute() and isinstance(cwd, str) and cwd:
            candidate = Path(cwd) / candidate
        out.append(str(candidate))
    return out


def _target_paths(payload: dict) -> list[str]:
    """Every repo-relative path this tool call will write (possibly none)."""
    direct = _edited_path(payload)
    raw = [direct] if direct else _shell_paths(payload)
    return [paths.normalize_repo_path(p) for p in raw]


def _maybe_auto_claim(conn: sqlite3.Connection, agent_id: str) -> Task | None:
    """Hand a *free* agent its next task when auto-claim is enabled.

    Opt-in via the ``AGENT_SYNC_AUTO_CLAIM`` environment variable (mirrors the
    ``AGENT_SYNC_AUTO_RELEASE_LOCKS`` flag on ``SessionEnd``). Returns the claimed
    task, or ``None`` when the flag is off, the agent already owns an in-progress
    task, or nothing is available.

    The busy-agent guard matters because Claude Code fires ``SessionStart`` again
    on resume/clear/compact: without it, a session interrupted mid-task would
    grab a *second* task on top of the one it is working on.
    """
    if not _truthy(os.environ.get("AGENT_SYNC_AUTO_CLAIM")):
        return None
    agent = db.get_agent(conn, agent_id)
    if agent is not None and agent.current_task_id:
        return None
    return tasks.claim_next_task(conn, agent_id)


def _auto_claim_note(task: Task) -> str:
    """A short, trusted instruction telling the session it now owns *task*.

    Only the generated task id (``task-<hash>``) is interpolated here; the
    agent-authored title and file list stay inside the ``untrusted`` state frame
    emitted by ``render_compact`` just below, so no other-agent text leaks into
    this trusted line.
    """
    return (
        f"agent-sync auto-claimed your next task `{task.id}` for this session "
        f"(now in progress, details below). Start working on it.\n\n"
    )


def hook_session_start(
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
    out: TextIO | None = None,
) -> int:
    """Register/heartbeat the agent and emit compact status as added context.

    With ``AGENT_SYNC_AUTO_CLAIM`` set, a free agent is also handed its next task
    (the ``claim-next`` queue) so work distributes itself across sessions without
    anyone having to deal it out.
    """
    out = out if out is not None else sys.stdout
    own = conn is None
    try:
        if conn is None:
            conn = db.connect()
        # Sweep stale agents and expired/abandoned locks up front so a session
        # that crashed last time never leaves its locks blocking this one until
        # their TTL. Agents no longer need to remember a manual `gc`.
        db.gc_agents(conn)
        locks.gc_locks(conn)
        agent_id = _agent_id(payload)
        db.ensure_agent(
            conn,
            agent_id,
            session_id=payload.get("session_id"),
            cwd=payload.get("cwd"),
        )
        claimed = _maybe_auto_claim(conn, agent_id)
        if claimed is not None:
            out.write(_auto_claim_note(claimed))
        # Plain Markdown to stdout is added to the session context by Claude Code
        # for SessionStart hooks; this avoids depending on a specific JSON schema.
        out.write(render.render_compact(conn, agent_id))
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_pre_tool_use(
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
    err: TextIO | None = None,
) -> int:
    """Block (exit 2) if a file this tool call writes is locked by another agent.

    Covers the file-editing tools exactly and shell commands heuristically (see
    :mod:`agent_sync.shellwrites`). A lock held by the parent session does not
    block its own subagents.

    Also blocks a subagent's ``agent-sync lock`` (and similar) in Bash if it would
    act under another id, and prints the corrected command (see
    :mod:`agent_sync.clicalls`).
    """
    err = err if err is not None else sys.stderr
    own = conn is None
    try:
        agent_id = _agent_id(payload)
        wrong_identity = _wrong_identity_message(payload, agent_id)
        targets = _target_paths(payload)
        if not targets and wrong_identity is None:
            return 0  # nothing this hook can attribute to a file
        if conn is None:
            conn = db.connect()
        if wrong_identity is not None:
            # Register now: the CLI would name the agent after the directory.
            _heartbeat_hook_agent(conn, payload, agent_id)
            err.write(wrong_identity)
            return 2
        allowed = {agent_id, _parent_id(payload)}
        via_shell = payload.get("tool_name") in SHELL_TOOLS
        for norm in targets:
            lock = locks.active_lock_for(conn, norm)
            if lock is None or lock.owner_agent_id in allowed:
                continue
            owner = db.get_agent(conn, lock.owner_agent_id)
            owner_name = owner.name if owner else lock.owner_agent_id
            reason = f" ({lock.reason})" if lock.reason else ""
            how = " This shell command writes to it." if via_shell else ""
            err.write(
                f"[agent-sync] BLOCKED: {norm} is locked by {owner_name} "
                f"[{lock.owner_agent_id}] until {lock.expires_at}{reason}.{how}\n"
                f"Do NOT bypass this lock via Bash, PowerShell, or scripts. "
                f'Wait with `agent-sync lock "{norm}" --wait`, coordinate via '
                f'`agent-sync send --to {lock.owner_agent_id} --message "..."`, '
                f"work on something else, or finish and report the conflict.\n"
            )
            return 2  # fail closed
        _heartbeat_hook_agent(conn, payload, agent_id)
    except Exception:
        return 0  # fail open on anything unexpected
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_post_tool_use(
    payload: dict, *, conn: sqlite3.Connection | None = None
) -> int:
    """Record a successful write: activity feed, presence, and lease renewal.

    Never blocks. For each file the call wrote, the agent's ``current_file`` is
    updated and, if the agent holds a lock on it, the lock's lease is extended
    (:func:`agent_sync.locks.touch_lease`) so a lock stays alive while its owner
    keeps working on that file.
    """
    own = conn is None
    try:
        if conn is None:
            conn = db.connect()
        agent_id = _agent_id(payload)
        tool = payload.get("tool_name")
        targets = _target_paths(payload)
        for norm in targets:
            messages.log_activity(
                conn,
                agent_id,
                event_type="edit",
                body=f"{tool} {norm}",
                tool_name=tool,
                file_path=norm,
            )
            for owner in {agent_id, _parent_id(payload)}:
                locks.touch_lease(conn, owner, norm)
        if targets:
            _heartbeat_hook_agent(conn, payload, agent_id)
            db.set_presence(conn, agent_id, current_file=targets[-1])
        else:
            _heartbeat_hook_agent(conn, payload, agent_id)
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_user_prompt_submit(
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
    out: TextIO | None = None,
) -> int:
    """Push undelivered messages into the agent's context on each user turn.

    The gentle half of "live" messaging: every time the user submits a prompt we
    inject any messages other agents sent (directed *and* broadcast) that this
    agent has not been shown yet, then mark them delivered so they are not
    repeated. Output uses the ``UserPromptSubmit`` ``additionalContext`` form;
    silence (empty stdout, exit 0) when there is nothing new. Fails open.
    """
    out = out if out is not None else sys.stdout
    own = conn is None
    try:
        if conn is None:
            conn = db.connect()
        agent_id = _agent_id(payload)
        db.heartbeat(conn, agent_id)
        pending = messages.undelivered(conn, agent_id)
        if not pending:
            return 0
        block = render.render_pushed_messages(conn, pending)
        instruction = (
            f"{len(pending)} new agent-sync message(s) arrived from other Claude "
            f"Code sessions in this repository. Take them into account before you "
            f"act, and reply with `agent-sync send --to <name> --message \"...\"` "
            f"if a response is needed."
        )
        if any(m.is_foreign for m in pending):
            instruction += " " + render.FOREIGN_NOTE
        out.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": f"{instruction}\n\n{block}",
                    }
                }
            )
        )
        # Mark delivered only after we have emitted them: if writing fails we
        # would rather re-push next turn than silently drop a message.
        messages.mark_delivered(conn, agent_id, [m.id for m in pending])
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_stop(
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
    out: TextIO | None = None,
) -> int:
    """Block the agent from ending its turn while a directed message is pending.

    The forceful half of "live" messaging: if another agent addressed *this* one
    specifically (by id, name or role — broadcasts are excluded) and the message
    has not been pushed yet, return ``{"decision": "block", "reason": ...}`` so
    Claude keeps going and reacts instead of stopping. ``stop_hook_active`` guards
    against an infinite loop: once we have already forced a continuation we let
    the next stop through. Fails open.
    """
    out = out if out is not None else sys.stdout
    if payload.get("stop_hook_active") is True:
        return 0  # already continued once on our account; don't loop
    own = conn is None
    try:
        if conn is None:
            conn = db.connect()
        agent_id = _agent_id(payload)
        db.heartbeat(conn, agent_id)
        pending = messages.undelivered(conn, agent_id, directed_only=True)
        if not pending:
            return 0
        block = render.render_pushed_messages(conn, pending)
        instruction = (
            f"Do not end your turn yet: {len(pending)} message(s) addressed to you "
            f"arrived from other agent-sync sessions in this repository. Read and "
            f"act on them now (reply via `agent-sync send` if needed) before you "
            f"stop."
        )
        out.write(
            json.dumps({"decision": "block", "reason": f"{instruction}\n\n{block}"})
        )
        messages.mark_delivered(conn, agent_id, [m.id for m in pending])
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_session_end(
    payload: dict, *, conn: sqlite3.Connection | None = None
) -> int:
    """Mark the agent offline. Locks are left to expire unless auto-release is on.

    Every ``SessionEnd`` reason (``clear``, ``resume``, ``logout``,
    ``prompt_input_exit``, ``other``) means this session id will not act again:
    ``/clear`` and ``/resume`` continue under a *different* session id, i.e. a new
    agent. Going offline immediately frees its locks and tasks for others (they
    are only honoured while their owner is active), instead of making peers wait
    out the stale timeout.
    """
    own = conn is None
    try:
        if conn is None:
            conn = db.connect()
        agent_id = _agent_id(payload)
        agent = db.get_agent(conn, agent_id)
        if agent is not None:
            db.set_agent_status(conn, agent_id, AGENT_OFFLINE)
        if _truthy(os.environ.get("AGENT_SYNC_AUTO_RELEASE_LOCKS")):
            for lock in locks.owned_locks(conn, agent_id):
                locks.release_lock(conn, agent_id, lock.file_path, force=True)
        session_id = payload.get("session_id")
        if (
            isinstance(session_id, str)
            and session_id.strip()
            and _raw_subagent_id(payload) is None
        ):
            for sub_id in db.subagent_ids_for_session(conn, session_id):
                if db.get_agent(conn, sub_id) is not None:
                    db.set_agent_status(conn, sub_id, AGENT_OFFLINE)
                for lock in locks.owned_locks(conn, sub_id):
                    locks.release_lock(conn, sub_id, lock.file_path, force=True)
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


def hook_subagent_stop(
    payload: dict, *, conn: sqlite3.Connection | None = None
) -> int:
    """Mark a finishing subagent offline and release only its own locks.

    Does nothing if the payload has no ``agent_id`` or ``AGENT_SYNC_ID`` is set for
    the whole session. The locks then belong to the parent, which is still working.
    """
    own = conn is None
    try:
        agent_id = _agent_id(payload)
        if _raw_subagent_id(payload) is None or not db.is_subagent_id(agent_id):
            return 0
        if conn is None:
            conn = db.connect()
        if db.get_agent(conn, agent_id) is not None:
            db.set_agent_status(conn, agent_id, AGENT_OFFLINE)
        for lock in locks.owned_locks(conn, agent_id):
            locks.release_lock(conn, agent_id, lock.file_path, force=True)
    except Exception:
        return 0
    finally:
        if own and conn is not None:
            conn.close()
    return 0


# Dispatch table used by the CLI ``hook`` subcommand.
HANDLERS = {
    "session-start": hook_session_start,
    "user-prompt-submit": hook_user_prompt_submit,
    "pre-tool-use": hook_pre_tool_use,
    "post-tool-use": hook_post_tool_use,
    "stop": hook_stop,
    "subagent-stop": hook_subagent_stop,
    "session-end": hook_session_end,
}


def run_hook(name: str, stream: TextIO | None = None) -> int:
    """Read stdin, dispatch to the named handler, and return its exit code."""
    payload = read_hook_input(stream)
    handler = HANDLERS.get(name)
    if handler is None:
        sys.stderr.write(f"[agent-sync] unknown hook: {name}\n")
        return 0
    return handler(payload)
