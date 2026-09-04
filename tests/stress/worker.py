"""One agent process in a stress test.

Deliberately dumb: parse arguments, wait for the barrier, perform exactly one
coordination action, print a single JSON line, exit. Everything interesting is
asserted by the parent test against the database afterwards, so this file has no
opinions to get wrong.

Run as ``python tests/stress/worker.py --agent A --root DIR --action lock ...``.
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
    args = parser.parse_args()

    os.environ["AGENT_SYNC_ROOT"] = args.root
    os.environ["AGENT_SYNC_ID"] = args.agent

    from agent_sync import db, locks, messages, tasks
    from agent_sync.errors import AgentSyncError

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
            lock = locks.acquire_lock(conn, args.agent, args.file, ttl_minutes=10)
            out["ok"] = True
            out["expires_at"] = lock.expires_at
            if args.hold:
                time.sleep(args.hold)
                locks.release_lock(conn, args.agent, args.file)

        elif args.action == "lock-wait":
            locks.acquire_lock_blocking(
                conn,
                args.agent,
                args.file,
                ttl_minutes=10,
                wait_seconds=args.wait,
                poll_seconds=0.05,
            )
            out["ok"] = True
            if args.hold:
                time.sleep(args.hold)
            locks.release_lock(conn, args.agent, args.file)

        elif args.action == "claim-next":
            task = tasks.claim_next_task(conn, args.agent)
            out["ok"] = True
            out["task"] = task.id if task else None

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
                cli.main(["append", args.file, "--content", body, "--wait", "30"])
            out["ok"] = True

        elif args.action == "send":
            for i in range(args.repeat):
                messages.send_message(
                    conn, args.agent, args.recipient, f"{args.agent} msg {i}"
                )
            out["ok"] = True

        elif args.action == "deliver":
            # Race the push path: read undelivered, then mark delivered, the way
            # the UserPromptSubmit hook does.
            pending = messages.undelivered(conn, args.agent)
            messages.mark_delivered(conn, args.agent, [m.id for m in pending])
            out["ok"] = True
            out["delivered"] = [m.id for m in pending]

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
