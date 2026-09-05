"""Command-line interface for agent-sync.

This module is intentionally thin: it parses arguments, resolves the acting
agent, calls into the domain modules (:mod:`agent_sync.tasks`,
:mod:`agent_sync.locks`, :mod:`agent_sync.messages`, :mod:`agent_sync.risk`) and
prints output. All persistence and rules live in those modules so the CLI stays
easy to read, and so every other surface — hooks, the operator console, the MCP
server — reuses exactly the same logic instead of reimplementing it.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from . import (
    __version__,
    adapters,
    db,
    doctor,
    hooks,
    locks,
    messages,
    paths,
    render,
    risk,
    tasks,
)
from .errors import AgentSyncError, UsageError
from .models import AGENT_ACTIVE, LOCK_FILE, LOCK_RESOURCE

# Default seconds to block when ``--wait`` is given with no explicit value.
DEFAULT_WAIT_SECONDS = 30


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _open() -> sqlite3.Connection:
    """Open (auto-initialising) the coordination database."""
    return db.connect()


def _acting_agent(
    conn: sqlite3.Connection,
    *,
    name: str | None = None,
    role: str | None = None,
    capabilities: Sequence[str] | None = None,
) -> str:
    """Resolve the current agent id, ensure the row exists and heartbeat it."""
    agent_id = db.resolve_agent_id(cwd=os.getcwd())
    caps = ",".join(sorted({c.strip().lower() for c in capabilities or () if c.strip()}))
    db.ensure_agent(
        conn,
        agent_id,
        name=name,
        role=role,
        cwd=os.getcwd(),
        status=AGENT_ACTIVE,
        capabilities=caps or None,
        checkout=paths.checkout_id() or "main",
    )
    return agent_id


def _resolve_lock_target(args: argparse.Namespace) -> tuple[str, str]:
    """Return ``(key, kind)`` for a lock/unlock command.

    A ``--resource`` key is stored verbatim (an arbitrary named lock); a file
    positional is normalized to the canonical key the PreToolUse hook checks.
    Exactly one must be supplied.
    """
    resource = getattr(args, "resource", None)
    if resource:
        if getattr(args, "file", None):
            raise UsageError("give a FILE path or --resource KEY, not both")
        return resource, LOCK_RESOURCE
    if getattr(args, "file", None):
        return paths.normalize_repo_path(args.file), LOCK_FILE
    raise UsageError("provide a FILE path or --resource KEY")


def _add_wait_arg(parser: argparse.ArgumentParser) -> None:
    """Add a shared ``--wait[=SECONDS]`` flag (blocks until the lock frees)."""
    parser.add_argument(
        "--wait",
        nargs="?",
        type=int,
        const=DEFAULT_WAIT_SECONDS,
        default=None,
        metavar="SECONDS",
        help=(
            "Block until the lock is free instead of failing immediately "
            f"(bare --wait waits {DEFAULT_WAIT_SECONDS}s; --wait=N waits N seconds)"
        ),
    )


def _capability_set(
    conn: sqlite3.Connection, agent_id: str, extra: Sequence[str] | None
) -> set[str]:
    """Capabilities to schedule with: whatever is registered, plus ``--capability``."""
    caps = db.agent_capabilities(db.get_agent(conn, agent_id))
    caps.update(c.strip().lower() for c in extra or () if c.strip())
    return caps


def _report_auto_lock(conn: sqlite3.Connection, agent_id: str, task_id: str) -> None:
    """Lock a claimed task's files best-effort and print what happened."""
    locked, conflicts = tasks.lock_task_files(conn, agent_id, task_id)
    if locked:
        print(f"  locked: {', '.join(locked)}")
    for message in conflicts:
        print(f"  WARNING: could not lock — {message}", file=sys.stderr)


def _append_to_file(target: Path, content: str) -> None:
    """Append *content* to *target*, creating parent directories as needed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(content)


# --------------------------------------------------------------------------- #
# Command handlers
# --------------------------------------------------------------------------- #
def cmd_init(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        print(f"Initialised coordination database at {paths.db_path()}")
        print(f"Schema v{db.schema_version(conn)}, protocol {db.PROTOCOL_VERSION}")
        print(f"Tables: {', '.join(db.TABLE_NAMES)}")
        checkout = paths.checkout_id()
        if checkout:
            print(
                f"Linked worktree `{checkout}`: its file locks are namespaced "
                f"`@{checkout}/…` inside the shared database."
            )
        print("\nNext: `agent-sync install --target auto --write`, then `agent-sync doctor`.")
    finally:
        conn.close()
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(
            conn, name=args.name, role=args.role, capabilities=args.capability
        )
        agent = db.get_agent(conn, agent_id)
        assert agent is not None
        role = f" ({agent.role})" if agent.role else ""
        print(f"Registered agent {agent.name}{role} as `{agent.id}`")
        caps = sorted(db.agent_capabilities(agent))
        if caps:
            print(f"  capabilities: {', '.join(caps)}")
    finally:
        conn.close()
    return 0


def cmd_whoami(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = db.resolve_agent_id(cwd=os.getcwd())
        source = db.identity_source()
        agent = db.get_agent(conn, agent_id)
        status = db.effective_status(agent) if agent else None
        if args.json:
            sys.stdout.write(
                render.render_json(
                    {
                        "id": agent_id,
                        "resolved_via": source,
                        "registered": agent is not None,
                        "name": agent.name if agent else None,
                        "role": agent.role if agent else None,
                        "status": status,
                        "holds_resources": db.holds_resources(agent),
                        "capabilities": sorted(db.agent_capabilities(agent)),
                        "checkout": paths.checkout_id() or "main",
                        "repo_root": str(paths.repo_root()),
                    }
                )
            )
            return 0
        print(f"id:           {agent_id}")
        print(f"resolved via: {source}")
        print(f"checkout:     {paths.checkout_id() or 'main'} ({paths.checkout_root()})")
        if agent is not None:
            role = f" ({agent.role})" if agent.role else ""
            print(f"name:         {agent.name}{role}")
            print(f"status:       {status}")
            caps = sorted(db.agent_capabilities(agent))
            if caps:
                print(f"capabilities: {', '.join(caps)}")
        else:
            print("not registered yet — run `agent-sync register --name ...`")
    finally:
        conn.close()
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = db.resolve_agent_id(cwd=os.getcwd())
        agent = db.heartbeat(conn, agent_id)
        print(f"Heartbeat: {agent.name} (`{agent.id}`) last_seen {agent.last_seen}")
    finally:
        conn.close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = db.resolve_agent_id(cwd=os.getcwd())
        if args.changes_since is not None:
            if args.json:
                sys.stdout.write(
                    render.render_json(
                        render.delta_payload(conn, agent_id, args.changes_since)
                    )
                )
            else:
                sys.stdout.write(
                    render.render_delta(conn, agent_id, args.changes_since)
                )
        elif args.json:
            sys.stdout.write(
                render.render_json(render.status_payload(conn, agent_id))
            )
        elif args.compact:
            sys.stdout.write(render.render_compact(conn, agent_id))
        else:
            sys.stdout.write(render.render_status(conn, agent_id))
    finally:
        conn.close()
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        events = db.events_since(
            conn, args.since, limit=args.limit, types=args.type or None
        )
        if args.json:
            sys.stdout.write(
                render.render_json(
                    {
                        "since": args.since,
                        "cursor": events[-1]["seq"] if events else args.since,
                        "latest": db.latest_seq(conn),
                        "events": events,
                    }
                )
            )
            return 0
        if not events:
            print(f"No events after cursor {args.since} (latest: {db.latest_seq(conn)}).")
            return 0
        for event in events:
            subject = f" {event['subject']}" if event["subject"] else ""
            who = event["agent_id"] or "system"
            print(f"{event['seq']:>6}  {event['at']}  {event['type']:<22} {who}{subject}")
        print(f"\ncursor: {events[-1]['seq']}")
    finally:
        conn.close()
    return 0


def cmd_tasks(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        items = tasks.list_tasks(conn, status=args.status)
        if args.json:
            sys.stdout.write(
                render.render_json([render.task_payload(conn, t) for t in items])
            )
            return 0
        if not items:
            print("No tasks.")
            return 0
        for task in items:
            files = tasks.task_files(conn, task.id)
            owner = f" @{task.owner_agent_id}" if task.owner_agent_id else ""
            files_str = f"  files: {', '.join(files)}" if files else ""
            requires = f"  requires: {task.requires}" if task.requires else ""
            blocked = (
                "  [blocked: deps]"
                if tasks.unmet_dependencies(conn, task.id)
                else ""
            )
            reason = (
                f"  [{task.blocked_reason}]" if task.blocked_reason else ""
            )
            print(
                f"[{task.status:<11}] {task.id}{owner}  {task.title}"
                f"{files_str}{requires}{blocked}{reason}"
            )
    finally:
        conn.close()
    return 0


def cmd_create_task(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        task = tasks.create_task(
            conn,
            args.title,
            description=args.description,
            files=args.file,
            priority=args.priority,
            depends_on=args.depends_on,
            requires=args.requires,
            created_by=agent_id,
        )
        print(f"Created task `{task.id}`: {task.title}")
        if args.file:
            print(f"  files: {', '.join(tasks.task_files(conn, task.id))}")
        if args.depends_on:
            deps = tasks.task_dependencies(conn, task.id)
            print(f"  depends on: {', '.join(deps)}")
        if task.requires:
            print(f"  requires capability: {task.requires}")
    finally:
        conn.close()
    return 0


def cmd_depend(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        _acting_agent(conn)
        for dep in args.on:
            tasks.add_dependency(conn, args.task, dep)
        deps = tasks.task_dependencies(conn, tasks.find_task(conn, args.task).id)
        print(f"`{args.task}` now depends on: {', '.join(deps)}")
    finally:
        conn.close()
    return 0


def cmd_claim_task(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        task = tasks.claim_task(conn, agent_id, args.task, force=args.force)
        print(f"Claimed task `{task.id}`: {task.title} [{task.status}]")
        if args.lock:
            _report_auto_lock(conn, agent_id, task.id)
    finally:
        conn.close()
    return 0


def cmd_claim_next(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        caps = _capability_set(conn, agent_id, args.capability)
        task = tasks.claim_next_task(
            conn,
            agent_id,
            capabilities=None if args.any else caps,
            avoid_conflicts=args.avoid_conflicts,
        )
        if task is None:
            print("No available tasks to claim.")
            print("Run `agent-sync next --explain` to see why each task was skipped.")
            return 0
        files = tasks.task_files(conn, task.id)
        files_str = f"  files: {', '.join(files)}" if files else ""
        print(f"Claimed task `{task.id}`: {task.title} [{task.status}]{files_str}")
        if args.lock:
            _report_auto_lock(conn, agent_id, task.id)
    finally:
        conn.close()
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    """Show what ``claim-next`` *would* hand over, without claiming it."""
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        caps = _capability_set(conn, agent_id, args.capability)
        claimable, skipped = tasks.candidate_tasks(
            conn,
            agent_id,
            capabilities=None if args.any else caps,
            avoid_conflicts=args.avoid_conflicts,
        )
        if args.json:
            sys.stdout.write(
                render.render_json(
                    {
                        "agent_id": agent_id,
                        "next": render.task_payload(conn, claimable[0])
                        if claimable
                        else None,
                        "claimable": [
                            render.task_payload(conn, t) for t in claimable
                        ],
                        "skipped": [
                            {
                                "task_id": entry["task"].id,
                                "title": entry["task"].title,
                                "reason": entry["reason"],
                                "detail": entry.get("detail"),
                            }
                            for entry in skipped
                        ],
                    }
                )
            )
            return 0
        if claimable:
            best = claimable[0]
            print(f"next: `{best.id}` {best.title} (priority {best.priority})")
            files = tasks.task_files(conn, best.id)
            if files:
                print(f"  files: {', '.join(files)}")
            for task in claimable[1:]:
                print(f"  then: `{task.id}` {task.title}")
        else:
            print("Nothing claimable right now.")
        if args.explain:
            print("\nskipped:")
            if not skipped:
                print("  (nothing)")
            for entry in skipped:
                detail = entry.get("detail")
                extra = f" — {detail}" if detail else ""
                print(f"  `{entry['task'].id}` {entry['task'].title}: {entry['reason']}{extra}")
    finally:
        conn.close()
    return 0


def cmd_complete_task(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        task = tasks.complete_task(conn, agent_id, args.task, force=args.force)
        print(f"Completed task `{task.id}`: {task.title}")
        unblocked = tasks.dependents_unblocked_by(conn, task.id)
        if unblocked:
            names = ", ".join(f"`{t.id}` {t.title}" for t in unblocked)
            print(f"  now claimable (dependencies satisfied): {names}")
    finally:
        conn.close()
    return 0


def cmd_block_task(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        task = tasks.block_task(
            conn, agent_id, args.task, args.reason, force=args.force
        )
        print(f"Blocked task `{task.id}`: {task.title} — {args.reason}")
    finally:
        conn.close()
    return 0


def cmd_release_task(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        task = tasks.release_task(conn, agent_id, args.task, force=args.force)
        print(f"Released task `{task.id}`: {task.title} — back in the pool")
    finally:
        conn.close()
    return 0


def cmd_lock(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        key, kind = _resolve_lock_target(args)
        checkout = paths.checkout_id() or "main"
        if args.wait is not None:
            lock = locks.acquire_lock_blocking(
                conn,
                agent_id,
                key,
                reason=args.reason,
                ttl_minutes=args.ttl,
                kind=kind,
                wait_seconds=args.wait,
                checkout=checkout,
            )
        else:
            lock = locks.acquire_lock(
                conn,
                agent_id,
                key,
                reason=args.reason,
                ttl_minutes=args.ttl,
                kind=kind,
                checkout=checkout,
            )
        label = "resource" if kind == LOCK_RESOURCE else "file"
        print(f"Locked {label} `{lock.file_path}` until {lock.expires_at}")
    finally:
        conn.close()
    return 0


def cmd_unlock(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        key, _kind = _resolve_lock_target(args)
        removed = locks.release_lock(conn, agent_id, key, force=args.force)
        if removed:
            print(f"Unlocked `{key}`")
        else:
            print(f"No lock held on `{key}`")
    finally:
        conn.close()
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        norm = paths.normalize_repo_path(args.file)
        target = paths.resolve_key_to_file(norm)
        content = args.content if args.content is not None else sys.stdin.read()
        if not args.no_newline and content and not content.endswith("\n"):
            content += "\n"
        reason = args.reason or "append"
        # A lock we *already* hold is left completely alone. Re-acquiring it
        # would overwrite the reason and reset the TTL of a lock taken for a
        # longer edit — an agent holding `src/app.py` for a four-hour refactor
        # would come back to a one-hour lock labelled "append" — and releasing
        # it afterwards would drop a lock the agent is still relying on.
        held_before = locks.active_lock_for(conn, norm)
        already_mine = held_before is not None and held_before.owner_agent_id == agent_id
        if already_mine:
            pass
        elif args.wait is not None:
            locks.acquire_lock_blocking(
                conn,
                agent_id,
                norm,
                reason=reason,
                ttl_minutes=args.ttl,
                wait_seconds=args.wait,
            )
        else:
            locks.acquire_lock(conn, agent_id, norm, reason=reason, ttl_minutes=args.ttl)
        try:
            _append_to_file(target, content)
        finally:
            if not already_mine:
                locks.release_lock(conn, agent_id, norm)
        print(f"Appended {len(content)} char(s) to `{norm}`")
    finally:
        conn.close()
    return 0


def cmd_locks(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        items = locks.list_locks(conn, include_expired=args.all)
        if args.json:
            sys.stdout.write(
                render.render_json([render.lock_payload(conn, lk) for lk in items])
            )
            return 0
        if not items:
            print("No active locks.")
            return 0
        for lock in items:
            reason = f" — {lock.reason}" if lock.reason else ""
            kind = f" [{lock.kind}]" if lock.is_resource else ""
            print(
                f"{lock.file_path}{kind}  → {lock.owner_agent_id}  "
                f"(expires {lock.expires_at}){reason}"
            )
    finally:
        conn.close()
    return 0


def cmd_risk(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        report = risk.assess(conn, args.file, agent_id, use_impact=args.impact)
        if args.json:
            sys.stdout.write(render.render_json(report))
        else:
            sys.stdout.write(risk.render(report))
        # Exit 2 (the fail-closed code the PreToolUse hook uses) when something
        # is hard-blocked, so a shell agent can branch on it without parsing.
        return 2 if report["worst"] == "blocked" else 0
    finally:
        conn.close()


def cmd_send(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        msg = messages.send_message(
            conn, agent_id, args.to, args.message, reply_to=args.reply_to
        )
        print(f"Sent `{msg.id}` to {msg.recipient}")
    finally:
        conn.close()
    return 0


def cmd_ack(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        msg = messages.ack_message(conn, agent_id, args.message_id)
        print(f"Acked `{msg.id}` (acked_at {msg.acked_at})")
    finally:
        conn.close()
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = db.resolve_agent_id(cwd=os.getcwd())
        items = messages.inbox(conn, agent_id, unread_only=not args.all)
        if args.json:
            sys.stdout.write(
                render.render_json([render.message_payload(conn, m) for m in items])
            )
            return 0
        if not items:
            print("Inbox empty." if args.all else "No unread messages.")
            return 0
        for msg in items:
            mark = " " if msg.read_at else "*"
            sender = db.get_agent(conn, msg.sender_agent_id)
            sender_name = sender.name if sender else msg.sender_agent_id
            print(
                f"{mark} {msg.id}  {msg.created_at}  "
                f"{sender_name} → {msg.recipient}: {msg.body}"
            )
        if not args.all:
            print("\n(* = unread; use `agent-sync read-message ID` to mark read)")
    finally:
        conn.close()
    return 0


def cmd_thread(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        items = messages.thread(conn, args.message_id)
        if args.json:
            sys.stdout.write(
                render.render_json([render.message_payload(conn, m) for m in items])
            )
            return 0
        for msg in items:
            sender = db.get_agent(conn, msg.sender_agent_id)
            sender_name = sender.name if sender else msg.sender_agent_id
            marker = "  " if msg.reply_to else ""
            state = " [acked]" if msg.acked_at else ""
            print(f"{marker}{msg.id}  {sender_name} → {msg.recipient}{state}: {msg.body}")
    finally:
        conn.close()
    return 0


def cmd_read_message(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = db.resolve_agent_id(cwd=os.getcwd())
        msg = messages.read_message(conn, agent_id, args.message_id)
        sender = db.get_agent(conn, msg.sender_agent_id)
        sender_name = sender.name if sender else msg.sender_agent_id
        print(f"From: {sender_name} ({msg.sender_agent_id})")
        print(f"To:   {msg.recipient}")
        print(f"At:   {msg.created_at}")
        print("")
        print(msg.body)
    finally:
        conn.close()
    return 0


def cmd_decision(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        dec = messages.add_decision(conn, agent_id, args.text)
        print(f"Recorded decision `{dec.id}`")
    finally:
        conn.close()
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agent_id = _acting_agent(conn)
        body = args.message or args.message_opt
        if not body:
            raise UsageError(
                "log requires a message, e.g. `agent-sync log \"did X\"`"
            )
        file_path = paths.normalize_repo_path(args.file) if args.file else None
        act = messages.log_activity(
            conn,
            agent_id,
            event_type=args.type,
            body=body,
            file_path=file_path,
        )
        print(f"Logged `{act.id}` [{act.event_type}]")
    finally:
        conn.close()
    return 0


def cmd_gc(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        agents_changed = db.gc_agents(conn)
        locks_removed = locks.gc_locks(conn)
        events_removed = db.gc_events(conn, keep=args.keep_events)
        activity_removed = messages.gc_activity(conn, keep=args.keep_activity)
        print(
            f"GC complete: {agents_changed} agent(s) re-statused, "
            f"{locks_removed} expired lock(s) removed, "
            f"{events_removed} old event(s) and {activity_removed} old activity "
            f"row(s) trimmed."
        )
        if args.vacuum:
            conn.execute("VACUUM")
            print(f"Vacuumed: database is now {paths.db_path().stat().st_size} bytes.")
    finally:
        conn.close()
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        checks = doctor.run_checks(conn)
        if args.json:
            sys.stdout.write(
                render.render_json(
                    {
                        "status": doctor.worst_status(checks),
                        "version": __version__,
                        "checks": [c.as_dict() for c in checks],
                    }
                )
            )
        else:
            sys.stdout.write(doctor.render(checks))
        return 1 if doctor.worst_status(checks) == doctor.FAIL else 0
    finally:
        conn.close()


def cmd_install(args: argparse.Namespace) -> int:
    repo = paths.repo_root()
    if args.list:
        for adapter in adapters.ADAPTERS:
            print(f"{adapter.key:<10} level {adapter.level}  {adapter.label}")
            print(f"           {adapter.summary}")
            for note in adapter.notes:
                print(f"           note: {note}")
        return 0
    try:
        notes = adapters.install(repo, args.target, write=args.write)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    print(f"Installing agent-sync integration into {repo}")
    for note in notes:
        print(note)
    if args.write:
        print("\nRun `agent-sync doctor` to verify.")
    return 0


def cmd_console(args: argparse.Namespace) -> int:
    # Imported lazily so the optional TUI dependency is only needed by this one
    # command; the rest of the CLI stays standard-library-only.
    from . import console

    return console.run(interval=args.interval, name=args.name)


def cmd_hook(args: argparse.Namespace) -> int:
    return hooks.run_hook(args.event)


def cmd_mcp(args: argparse.Namespace) -> int:
    from . import mcp

    return mcp.serve()


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-sync",
        description=(
            "Coordinate multiple AI coding-agent sessions in one repository: see "
            "other agents, claim tasks, lock files, exchange messages and avoid "
            "conflicts."
        ),
    )
    parser.add_argument("--version", action="version", version=f"agent-sync {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("init", help="Create the coordination database and tables").set_defaults(
        func=cmd_init
    )

    p_reg = sub.add_parser("register", help="Register or update the current agent")
    p_reg.add_argument("--name", required=True, help="Human-friendly agent name")
    p_reg.add_argument("--role", default=None, help="Agent role, e.g. 'React UI'")
    p_reg.add_argument(
        "--capability",
        action="append",
        default=[],
        metavar="NAME",
        help="Declare a capability this session has (repeatable); tasks created "
        "with --requires are only auto-assigned to agents that declare it",
    )
    p_reg.set_defaults(func=cmd_register)

    p_whoami = sub.add_parser(
        "whoami", help="Show your resolved agent id and how it was determined"
    )
    p_whoami.add_argument(
        "--json", action="store_true", help="Machine-readable JSON output"
    )
    p_whoami.set_defaults(func=cmd_whoami)

    sub.add_parser("heartbeat", help="Mark the current agent active now").set_defaults(
        func=cmd_heartbeat
    )

    p_status = sub.add_parser("status", help="Show coordination state")
    p_status.add_argument(
        "--compact",
        action="store_true",
        help="Terse Markdown suitable for injecting into an agent's context",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Machine-readable JSON for programmatic coordination decisions",
    )
    p_status.add_argument(
        "--changes-since",
        type=int,
        default=None,
        metavar="CURSOR",
        dest="changes_since",
        help="Only what changed after this event cursor (from a previous "
        "`--json` payload's `cursor`). Far cheaper than a full snapshot.",
    )
    p_status.set_defaults(func=cmd_status)

    p_events = sub.add_parser(
        "events", help="Read the coordination event stream (delta sync)"
    )
    p_events.add_argument(
        "--since", type=int, default=0, metavar="CURSOR", help="Cursor to read after"
    )
    p_events.add_argument("--limit", type=int, default=100, help="Maximum events")
    p_events.add_argument(
        "--type",
        action="append",
        default=[],
        metavar="TYPE",
        help="Filter to an event type, e.g. lock.acquired (repeatable)",
    )
    p_events.add_argument("--json", action="store_true", help="JSON output")
    p_events.set_defaults(func=cmd_events)

    p_tasks = sub.add_parser("tasks", help="List tasks")
    p_tasks.add_argument("--status", default=None, help="Filter by task status")
    p_tasks.add_argument(
        "--json", action="store_true", help="Machine-readable JSON output"
    )
    p_tasks.set_defaults(func=cmd_tasks)

    p_ct = sub.add_parser("create-task", help="Create a task")
    p_ct.add_argument("title", help="Task title")
    p_ct.add_argument("--description", default=None, help="Longer description")
    p_ct.add_argument(
        "--file",
        action="append",
        default=[],
        metavar="PATH",
        help="Associate a file with the task (repeatable)",
    )
    p_ct.add_argument("--priority", type=int, default=0, help="Higher sorts first")
    p_ct.add_argument(
        "--depends-on",
        action="append",
        default=[],
        metavar="TASK",
        dest="depends_on",
        help="Task id/title this task depends on; blocks claiming until done "
        "(repeatable)",
    )
    p_ct.add_argument(
        "--requires",
        default=None,
        metavar="CAPS",
        help="Comma-separated capabilities an agent must declare to be auto-"
        "assigned this task",
    )
    p_ct.set_defaults(func=cmd_create_task)

    p_dep = sub.add_parser(
        "depend", help="Add a dependency edge between two existing tasks"
    )
    p_dep.add_argument("task", metavar="TASK", help="The dependent task")
    p_dep.add_argument(
        "--on",
        action="append",
        required=True,
        metavar="TASK",
        help="Task that must finish first (repeatable)",
    )
    p_dep.set_defaults(func=cmd_depend)

    p_claim = sub.add_parser("claim-task", help="Claim a task by id or title")
    p_claim.add_argument("task", metavar="TASK", help="Task id or title")
    p_claim.add_argument(
        "--lock",
        action="store_true",
        help="Also lock the task's associated files for you",
    )
    p_claim.add_argument(
        "--force",
        action="store_true",
        help="Claim even if the task has unfinished dependencies",
    )
    p_claim.set_defaults(func=cmd_claim_task)

    p_claim_next = sub.add_parser(
        "claim-next",
        help="Claim the next available task automatically (highest priority first)",
    )
    p_claim_next.add_argument(
        "--lock",
        action="store_true",
        help="Also lock the claimed task's associated files for you",
    )
    p_claim_next.add_argument(
        "--avoid-conflicts",
        action="store_true",
        dest="avoid_conflicts",
        help="Skip tasks whose declared files another live agent has locked — "
        "the 'safest useful task I can execute now' mode",
    )
    p_claim_next.add_argument(
        "--capability",
        action="append",
        default=[],
        metavar="NAME",
        help="Additional capability to schedule with (repeatable)",
    )
    p_claim_next.add_argument(
        "--any",
        action="store_true",
        help="Ignore task capability requirements",
    )
    p_claim_next.set_defaults(func=cmd_claim_next)

    p_next = sub.add_parser(
        "next", help="Show what claim-next would give you, without claiming it"
    )
    p_next.add_argument(
        "--explain",
        action="store_true",
        help="Also list every skipped task and why it was skipped",
    )
    p_next.add_argument(
        "--avoid-conflicts", action="store_true", dest="avoid_conflicts",
        help="Skip tasks whose files another live agent has locked",
    )
    p_next.add_argument(
        "--capability", action="append", default=[], metavar="NAME",
        help="Additional capability to schedule with (repeatable)",
    )
    p_next.add_argument("--any", action="store_true", help="Ignore requirements")
    p_next.add_argument("--json", action="store_true", help="JSON output")
    p_next.set_defaults(func=cmd_next)

    p_done = sub.add_parser("complete-task", help="Mark a task done")
    p_done.add_argument("task", metavar="TASK", help="Task id or title")
    p_done.add_argument(
        "--force",
        action="store_true",
        help="Complete it even though another live agent owns it",
    )
    p_done.set_defaults(func=cmd_complete_task)

    p_block = sub.add_parser("block-task", help="Mark a task blocked")
    p_block.add_argument("task", metavar="TASK", help="Task id or title")
    p_block.add_argument("--reason", required=True, help="Why it is blocked")
    p_block.add_argument(
        "--force",
        action="store_true",
        help="Block it even though another live agent owns it",
    )
    p_block.set_defaults(func=cmd_block_task)

    p_release = sub.add_parser(
        "release-task", help="Hand a claimed task back to the pool"
    )
    p_release.add_argument("task", metavar="TASK", help="Task id or title")
    p_release.add_argument(
        "--force",
        action="store_true",
        help="Release it even though another live agent owns it",
    )
    p_release.set_defaults(func=cmd_release_task)

    p_lock = sub.add_parser("lock", help="Lock a file (or named resource) for editing")
    p_lock.add_argument("file", nargs="?", help="File path to lock")
    p_lock.add_argument(
        "--resource",
        default=None,
        metavar="KEY",
        help="Lock an arbitrary named resource (e.g. db-migrations) instead of a file",
    )
    p_lock.add_argument("--reason", default=None, help="Why you are locking it")
    p_lock.add_argument(
        "--ttl",
        type=int,
        default=db.DEFAULT_LOCK_TTL_MINUTES,
        help="Lock lifetime in minutes (default: 60)",
    )
    _add_wait_arg(p_lock)
    p_lock.set_defaults(func=cmd_lock)

    p_unlock = sub.add_parser("unlock", help="Release a file (or named resource) lock")
    p_unlock.add_argument("file", nargs="?", help="File path to unlock")
    p_unlock.add_argument(
        "--resource", default=None, metavar="KEY", help="Named resource to unlock"
    )
    p_unlock.add_argument(
        "--force", action="store_true", help="Release even if you are not the owner"
    )
    p_unlock.set_defaults(func=cmd_unlock)

    p_append = sub.add_parser(
        "append",
        help="Atomically append to a shared file under a lock (lock→append→unlock)",
    )
    p_append.add_argument("file", help="File to append to (repo-relative or absolute)")
    p_append.add_argument(
        "--content",
        default=None,
        help="Text to append (default: read from stdin)",
    )
    p_append.add_argument(
        "--no-newline",
        action="store_true",
        help="Do not ensure the appended text ends with a newline",
    )
    p_append.add_argument("--reason", default=None, help="Lock reason")
    p_append.add_argument(
        "--ttl",
        type=int,
        default=db.DEFAULT_LOCK_TTL_MINUTES,
        help="Lock lifetime in minutes while appending (default: 60)",
    )
    _add_wait_arg(p_append)
    p_append.set_defaults(func=cmd_append)

    p_locks = sub.add_parser("locks", help="List locks")
    p_locks.add_argument(
        "--all", action="store_true", help="Include expired/inactive locks"
    )
    p_locks.add_argument(
        "--json", action="store_true", help="Machine-readable JSON output"
    )
    p_locks.set_defaults(func=cmd_locks)

    p_risk = sub.add_parser(
        "risk",
        help="Is it safe to edit these files? Locks, other agents' tasks, recent "
        "edits, cross-worktree overlap (exit 2 if hard-blocked)",
    )
    p_risk.add_argument("file", nargs="+", help="Files to check")
    p_risk.add_argument(
        "--impact",
        action="store_true",
        help="Also ask an external impact provider (codebase-index, or "
        "AGENT_SYNC_IMPACT_CMD) which files depend on these, and check those too",
    )
    p_risk.add_argument("--json", action="store_true", help="JSON output")
    p_risk.set_defaults(func=cmd_risk)

    p_send = sub.add_parser("send", help="Send a message")
    p_send.add_argument(
        "--to", required=True, help="Recipient: agent id, name, role, or 'all'"
    )
    p_send.add_argument("--message", required=True, help="Message body")
    p_send.add_argument(
        "--reply-to",
        default=None,
        metavar="MESSAGE_ID",
        dest="reply_to",
        help="Thread this message as a reply to an existing message id",
    )
    p_send.set_defaults(func=cmd_send)

    p_ack = sub.add_parser(
        "ack", help="Acknowledge a message so its sender knows it was handled"
    )
    p_ack.add_argument("message_id", metavar="MESSAGE_ID", help="Message id")
    p_ack.set_defaults(func=cmd_ack)

    p_inbox = sub.add_parser("inbox", help="Show messages addressed to you")
    p_inbox.add_argument(
        "--all", action="store_true", help="Include already-read messages"
    )
    p_inbox.add_argument(
        "--json", action="store_true", help="Machine-readable JSON output"
    )
    p_inbox.set_defaults(func=cmd_inbox)

    p_thread = sub.add_parser(
        "thread", help="Show a message and every reply threaded under it"
    )
    p_thread.add_argument("message_id", metavar="MESSAGE_ID", help="Any message in it")
    p_thread.add_argument("--json", action="store_true", help="JSON output")
    p_thread.set_defaults(func=cmd_thread)

    p_read = sub.add_parser("read-message", help="Show a message and mark it read")
    p_read.add_argument("message_id", metavar="MESSAGE_ID", help="Message id")
    p_read.set_defaults(func=cmd_read_message)

    p_dec = sub.add_parser("decision", help="Record a shared decision")
    p_dec.add_argument("text", help="Decision text")
    p_dec.set_defaults(func=cmd_decision)

    p_log = sub.add_parser("log", help="Append an activity log entry")
    p_log.add_argument("message", nargs="?", default=None, help="Log body")
    p_log.add_argument(
        "--message",
        dest="message_opt",
        default=None,
        help=argparse.SUPPRESS,  # deprecated alias for the positional message
    )
    p_log.add_argument("--type", default="note", help="Event type, e.g. edit/note")
    p_log.add_argument("--file", default=None, help="Optional related file")
    p_log.set_defaults(func=cmd_log)

    p_gc = sub.add_parser(
        "gc", help="Re-status stale agents, drop expired locks, trim old logs"
    )
    p_gc.add_argument(
        "--keep-events", type=int, default=5000, dest="keep_events",
        help="Event-log rows to retain (default: 5000)",
    )
    p_gc.add_argument(
        "--keep-activity", type=int, default=5000, dest="keep_activity",
        help="Activity-log rows to retain (default: 5000)",
    )
    p_gc.add_argument(
        "--vacuum", action="store_true", help="Also VACUUM the database afterwards"
    )
    p_gc.set_defaults(func=cmd_gc)

    p_doc = sub.add_parser(
        "doctor", help="Diagnose this installation (exit 1 on a real problem)"
    )
    p_doc.add_argument("--json", action="store_true", help="JSON output")
    p_doc.set_defaults(func=cmd_doctor)

    p_install = sub.add_parser(
        "install", help="Install the agent integration for this repository"
    )
    p_install.add_argument(
        "--target",
        default="auto",
        choices=["auto", "claude", "codex", "opencode", "generic"],
        help="Which agent to integrate with (default: auto-detect)",
    )
    p_install.add_argument(
        "--write",
        action="store_true",
        help="Actually modify configuration (a timestamped backup is made "
        "first); without it, Claude Code hook JSON is printed for you to paste",
    )
    p_install.add_argument(
        "--list", action="store_true", help="List supported agents and capability levels"
    )
    p_install.set_defaults(func=cmd_install)

    p_console = sub.add_parser(
        "console",
        help="Live console: watch agents in real time and steer them (needs the 'tui' extra)",
    )
    p_console.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Seconds between refreshes (default: 1.0)",
    )
    p_console.add_argument(
        "--name",
        default=None,
        help="Display name for you, the operator (default: 'operator')",
    )
    p_console.set_defaults(func=cmd_console)

    sub.add_parser(
        "mcp",
        help="Run the MCP server on stdio (exposes coordination as MCP tools)",
    ).set_defaults(func=cmd_mcp)

    p_hook = sub.add_parser("hook", help="Run a Claude Code hook handler")
    p_hook.add_argument(
        "event",
        choices=sorted(hooks.HANDLERS.keys()),
        help="Which hook event to handle (reads JSON from stdin)",
    )
    p_hook.set_defaults(func=cmd_hook)

    return parser


def _configure_streams() -> None:
    """Make stdout/stderr tolerate non-ASCII on legacy consoles (e.g. Windows).

    The renderers use a few box-drawing/arrow characters. On a console whose
    code page can't encode them (cp1251, cp437, …) a bare ``print`` would raise
    ``UnicodeEncodeError`` and, for a hook, crash the edit. Reconfiguring to
    UTF-8 with ``errors='replace'`` keeps output flowing everywhere.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: Sequence[str] | None = None) -> int:
    _configure_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return args.func(args)
    except AgentSyncError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:  # piping into head/etc.
        return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
