"""One agent process in a stress test.

Deliberately dumb: parse arguments, wait for the barrier, perform exactly one
coordination action, print a single JSON line, exit. Everything interesting is
asserted by the parent test against the database afterwards, so this file has no
opinions to get wrong.

Run as ``python tests/stress/worker.py --agent A --root DIR --action lock ...``.
Passing ``--root ""`` leaves ``AGENT_SYNC_ROOT`` unset, which is how the
worktree tests exercise the *real* repo/worktree discovery path.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


def _wait(barrier: float) -> None:
    """Spin until the shared wall-clock barrier so every worker collides."""
    while True:
        remaining = barrier - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.005))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--action", required=True)
    parser.add_argument("--barrier", type=float, required=True)
    parser.add_argument("--file", default="src/hot.py")
    parser.add_argument("--content", default=None)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--recipient", default="all")
    parser.add_argument("--wait", type=float, default=0.0)
    parser.add_argument("--hold", type=float, default=0.0)
    parser.add_argument("--task", default=None)
    args = parser.parse_args()

    if args.root:
        os.environ["AGENT_SYNC_ROOT"] = args.root
    else:
        # Worktree tests need real discovery, not the override.
        os.environ.pop("AGENT_SYNC_ROOT", None)
    os.environ["AGENT_SYNC_ID"] = args.agent

    from agent_sync import db, hooks, locks, messages, paths, tasks
    from agent_sync.errors import AgentSyncError

    # Lock keys are canonicalised at the *boundary* (CLI, hook, MCP) and the
    # lock layer is handed a finished key — normalizing twice would prefix a
    # worktree namespace onto a key that already has one. A worker stands in
    # for one of those boundaries, so it does the same thing they do.
    key = paths.normalize_repo_path(args.file)

    out: dict = {"agent": args.agent, "action": args.action}
    try:
        conn = db.connect()
        db.ensure_agent(conn, args.agent, name=args.agent)
    except Exception as exc:  # a failure to even open is itself a finding
        print(json.dumps({**out, "ok": False, "err": f"{type(exc).__name__}: {exc}"}))
        return 0

    _wait(args.barrier)

    try:
        if args.action == "open":
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
            out["ok"] = True

        elif args.action == "lock":
            lock = locks.acquire_lock(conn, args.agent, key, ttl_minutes=10)
            out["ok"] = True
            out["key"] = lock.file_path
            out["expires_at"] = lock.expires_at
            if args.hold:
                time.sleep(args.hold)
                locks.release_lock(conn, args.agent, key)

        elif args.action == "lock-wait":
            locks.acquire_lock_blocking(
                conn,
                args.agent,
                key,
                ttl_minutes=10,
                wait_seconds=args.wait,
                poll_seconds=0.05,
            )
            out["ok"] = True
            # The critical section: record entry/exit so the parent can prove no
            # two agents were ever inside it at the same time.
            out["entered"] = time.time()
            if args.hold:
                time.sleep(args.hold)
            out["left"] = time.time()
            locks.release_lock(conn, args.agent, key)

        elif args.action == "hook-pre-edit":
            # Exactly what Claude Code sends: an absolute path plus the cwd of
            # the session, which in a linked worktree is *not* the repo root.
            payload = {
                "tool_name": "Edit",
                "tool_input": {"file_path": args.file},
                "cwd": os.getcwd(),
                "session_id": args.agent,
            }
            code = hooks.hook_pre_tool_use(payload, conn=conn, err=sys.stderr)
            out["ok"] = True
            out["exit"] = code

        elif args.action == "claim-next":
            task = tasks.claim_next_task(conn, args.agent)
            out["ok"] = True
            out["task"] = task.id if task else None

        elif args.action == "claim":
            task = tasks.claim_task(conn, args.agent, args.task)
            out["ok"] = True
            out["task"] = task.id

        elif args.action == "complete":
            task = tasks.complete_task(conn, args.agent, args.task)
            out["ok"] = True
            out["task"] = task.id

        elif args.action == "claim-and-die":
            # Simulate a crash mid-work: claim a task, take its locks, then exit
            # hard without releasing anything. os._exit skips every cleanup path,
            # which is exactly what a killed process does.
            task = tasks.claim_next_task(conn, args.agent)
            if task is not None:
                tasks.lock_task_files(conn, args.agent, task.id)
            print(json.dumps({**out, "ok": True, "task": task.id if task else None}))
            sys.stdout.flush()
            os._exit(9)

        elif args.action == "append":
            from agent_sync import cli

            for i in range(args.repeat):
                body = args.content or f"{args.agent}-{i}"
                cli.main(["append", args.file, "--content", body, "--wait", "60"])
            out["ok"] = True

        elif args.action == "hold-and-append":
            # P2 regression: `append` used to release the lock on the way out even
            # when the caller already held it for a longer edit.
            from agent_sync import cli

            locks.acquire_lock(conn, args.agent, key, reason="long edit", ttl_minutes=10)
            cli.main(["append", args.file, "--content", args.content or "line"])
            still = locks.active_lock_for(conn, key)
            out["ok"] = True
            out["still_held"] = bool(still and still.owner_agent_id == args.agent)

        elif args.action == "send":
            for i in range(args.repeat):
                messages.send_message(
                    conn, args.agent, args.recipient, f"{args.agent} msg {i}"
                )
            out["ok"] = True

        elif args.action == "deliver":
            # Race the push path: read undelivered, then mark delivered, the way
            # the UserPromptSubmit hook does. `inserted` is the number of rows
            # this process actually won — the parent sums them.
            pending = messages.undelivered(conn, args.agent)
            inserted = messages.mark_delivered(conn, args.agent, [m.id for m in pending])
            out["ok"] = True
            out["seen"] = [m.id for m in pending]
            out["inserted"] = inserted

        elif args.action == "churn":
            # Continuous mixed writes, for the kill-at-an-awkward-moment test.
            i = 0
            while True:
                task = tasks.create_task(
                    conn, f"{args.agent}-{i}", files=[f"src/{args.agent}{i}.py"]
                )
                try:
                    locks.acquire_lock(conn, args.agent, f"src/{args.agent}{i}.py")
                except AgentSyncError:
                    pass
                messages.send_message(conn, args.agent, "all", f"m{i}")
                messages.log_activity(conn, args.agent, "edit", f"e{i}")
                tasks.complete_task(conn, args.agent, task.id)
                i += 1

        else:
            out["ok"] = False
            out["err"] = f"unknown action {args.action}"

    except AgentSyncError as exc:
        out["ok"] = False
        out["err"] = type(exc).__name__
        out["message"] = exc.message
    except Exception as exc:  # noqa: BLE001 - the test wants to see this
        out["ok"] = False
        out["err"] = f"{type(exc).__name__}: {exc}"

    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
