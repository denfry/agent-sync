"""Reusable tooling for multi-*process* coordination tests.

Threads are not good enough here. agent-sync's whole correctness claim is that
*separate OS processes*, each with its own SQLite connection, serialize through
the database — so the tests that matter have to be separate OS processes too. A
threaded test would share a connection and quietly prove nothing.

Two things make these tests deterministic enough for CI:

* a **wall-clock barrier** — every worker spins until the same absolute
  timestamp before touching the database, so they collide on purpose rather than
  by luck;
* **invariants, not timings** — assertions are about impossible states ("two
  agents own one task"), never about who won.

Workers run ``tests/stress/worker.py`` directly with ``src`` on ``PYTHONPATH``,
so they import the same source tree the test does with no packaging step.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"
WORKER = Path(__file__).resolve().parent / "worker.py"

# How long after launch the barrier releases. Long enough for every interpreter
# to finish importing on a cold, loaded CI runner; short enough not to drag.
BARRIER_LEAD_SECONDS = 3.0
WORKER_TIMEOUT_SECONDS = 120.0


@dataclass
class WorkerResult:
    agent_id: str
    returncode: int
    payload: dict
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return bool(self.payload.get("ok"))

    @property
    def error(self) -> str | None:
        return self.payload.get("err")


@dataclass
class Spec:
    """One worker in a heterogeneous swarm."""

    agent_id: str
    action: str
    args: list[str] = field(default_factory=list)
    root: Path | None = None
    cwd: Path | None = None
    env: dict[str, str] | None = None


def _env(
    root: Path | None, agent_id: str, extra: dict[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    if root is not None:
        env["AGENT_SYNC_ROOT"] = str(root)
    else:
        # Let the worker discover the repo/worktree for real.
        env.pop("AGENT_SYNC_ROOT", None)
    env["AGENT_SYNC_ID"] = agent_id
    env["PYTHONPATH"] = os.pathsep.join(
        [str(SRC), *(p for p in (env.get("PYTHONPATH"),) if p)]
    )
    # Keep the identity resolution deterministic: no inherited session ids.
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDE_SESSION_ID", None)
    env.pop("AGENT_SYNC_AUTO_CLAIM", None)
    env.pop("AGENT_SYNC_AUTO_RELEASE_LOCKS", None)
    if extra:
        env.update(extra)
    return env


def spawn(
    root: Path | None,
    agent_id: str,
    action: str,
    barrier: float,
    *,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.Popen:
    """Start one worker process. It blocks until *barrier* before acting."""
    command = [
        sys.executable,
        str(WORKER),
        "--agent",
        agent_id,
        "--root",
        str(root) if root is not None else "",
        "--action",
        action,
        "--barrier",
        f"{barrier:.6f}",
        *(args or []),
    ]
    return subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(root, agent_id, env),
        cwd=str(cwd or root or REPO_ROOT),
    )


def collect(proc: subprocess.Popen, agent_id: str) -> WorkerResult:
    """Wait for a worker and parse its single JSON result line."""
    try:
        stdout, stderr = proc.communicate(timeout=WORKER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:  # pragma: no cover - CI safety valve
        proc.kill()
        stdout, stderr = proc.communicate()
        return WorkerResult(agent_id, -1, {"ok": False, "err": "timeout"}, stdout, stderr)
    payload: dict = {}
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except (ValueError, TypeError):
            continue
    return WorkerResult(agent_id, proc.returncode, payload, stdout or "", stderr or "")


def run_swarm(
    root: Path,
    count: int,
    action: str,
    *,
    args: list[str] | None = None,
    prefix: str = "ag",
    lead: float = BARRIER_LEAD_SECONDS,
    cwd: Path | None = None,
) -> list[WorkerResult]:
    """Launch *count* identical workers that act at the same instant."""
    return run_specs(
        [
            Spec(f"{prefix}{i:02d}", action, args=list(args or []), root=root, cwd=cwd)
            for i in range(count)
        ],
        lead=lead,
    )


def run_specs(
    specs: list[Spec], *, lead: float = BARRIER_LEAD_SECONDS
) -> list[WorkerResult]:
    """Launch a heterogeneous swarm; every worker acts at the same instant."""
    barrier = time.time() + lead
    procs = [
        (
            spec.agent_id,
            spawn(
                spec.root,
                spec.agent_id,
                spec.action,
                barrier,
                args=spec.args,
                env=spec.env,
                cwd=spec.cwd,
            ),
        )
        for spec in specs
    ]
    return [collect(proc, agent_id) for agent_id, proc in procs]


def start_background(specs: list[Spec], *, lead: float = 1.0) -> list[subprocess.Popen]:
    """Launch workers that are expected to be killed rather than collected."""
    barrier = time.time() + lead
    return [
        spawn(
            spec.root,
            spec.agent_id,
            spec.action,
            barrier,
            args=spec.args,
            env=spec.env,
            cwd=spec.cwd,
        )
        for spec in specs
    ]


def open_db(root: Path):
    """Open the coordination database of *root* from inside the test process."""
    sys.path.insert(0, str(SRC))
    os.environ["AGENT_SYNC_ROOT"] = str(root)
    from agent_sync import db

    return db.connect()


def open_db_at(db_file: Path):
    """Open a database by explicit path, leaving ``AGENT_SYNC_ROOT`` alone.

    The worktree tests deliberately run with no root override so discovery is
    exercised for real; inspecting their database must not re-introduce one.
    """
    sys.path.insert(0, str(SRC))
    from agent_sync import db

    return db.connect(db_file)


def coordination_db(root: Path) -> Path:
    return root / ".claude" / "coordination" / "state.sqlite"
