#!/usr/bin/env python3
"""Deterministic simulation: what does each layer of coordination actually remove?

Run it:

    python scripts/benchmark.py                     # human-readable table
    python scripts/benchmark.py --json results.json # machine-readable

What this measures, and what it deliberately does not
-----------------------------------------------------
It measures **collisions**, not speed. agent-sync does not make a model think
faster; it stops two agents from doing the same work or writing the same file at
the same time. Those are countable, so those are what is counted:

* **duplicate work** — two agents doing the same task,
* **conflicting edits** — two agents holding one file over overlapping time,
* **wasted agent-time** — the ticks spent on either of the above,
* **context cost** — bytes an agent must read per turn to stay in sync.

The three arms are real. Arms 2 and 3 call the actual ``agent_sync`` domain layer
against a real SQLite database, so what is measured is the shipped scheduler, not
a model of it. Only arm 1 is simulated, because "no coordination" has no code.

**The uncoordinated arm is a construction, and it should be read as one.** It
assumes each agent independently picks from a shared plan — the common real
setup, and the one this project exists because of — but the exact collision rate
falls out of the workload's file overlap, which is a parameter here and a
property of your repository in reality. Read the *shape* (which layer removes
which failure), not the absolute numbers.

Determinism: every arm draws from a seeded RNG, and task durations and file
assignments are generated **once** and shared by all three, so the arms differ
only in coordination strategy. The same seed gives the same numbers on any
machine.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

DEFAULT_SEED = 20260905
DEFAULT_AGENTS = 4
DEFAULT_TASKS = 40
DEFAULT_FILES = 25
DEFAULT_TICKS = 400


# --------------------------------------------------------------------------- #
# Workload
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Unit:
    """One unit of work, identical across all three arms."""

    index: int
    title: str
    files: tuple[str, ...]
    duration: int
    priority: int


def build_workload(rng: random.Random, n_tasks: int, n_files: int) -> list[Unit]:
    """Generate the shared workload. Called once; every arm gets the same list."""
    pool = [f"src/mod{i:02d}.py" for i in range(n_files)]
    units = []
    for i in range(n_tasks):
        # 1-3 files per task, drawn from a pool small enough that overlap is
        # normal rather than exotic - which is what a real repo looks like.
        count = rng.choice([1, 1, 2, 2, 3])
        files = tuple(sorted(rng.sample(pool, count)))
        units.append(
            Unit(
                index=i,
                title=f"unit-{i:03d}",
                files=files,
                duration=rng.choice([2, 3, 4, 5, 8]),
                priority=rng.choice([0, 0, 0, 1, 2]),
            )
        )
    return units


@dataclass
class Result:
    """One arm's outcome.

    ``makespan`` is the tick at which the last unit finished. Every arm stops as
    soon as the board is drained, so trailing idle time is never counted as a
    difference between strategies when it is really the simulation running on.
    """

    arm: str
    completed: int = 0
    unique_completed: int = 0
    duplicate_work: int = 0
    conflicting_edits: int = 0
    wasted_ticks: int = 0
    makespan: int = 0
    blocked_attempts: int = 0
    context_bytes_board: int = 0
    context_bytes_delta: int = 0
    context_bytes_header: int = 0
    turns: int = 0

    def as_dict(self) -> dict:
        return {
            "arm": self.arm,
            "completed": self.completed,
            "unique_completed": self.unique_completed,
            "duplicate_work": self.duplicate_work,
            "conflicting_edits": self.conflicting_edits,
            "wasted_ticks": self.wasted_ticks,
            "makespan": self.makespan,
            "blocked_attempts": self.blocked_attempts,
            "context_bytes_board": self.context_bytes_board,
            "context_bytes_delta": self.context_bytes_delta,
            "context_bytes_header": self.context_bytes_header,
            "turns": self.turns,
        }


def count_file_conflicts(holds: dict[str, list[tuple[str, int, int]]]) -> tuple[int, int]:
    """(conflicting pairs, overlapping ticks) across all files.

    A conflict is two *different* agents holding one file over overlapping time.
    That is precisely the situation where one agent's write lands on top of
    another's without either of them knowing.
    """
    pairs = 0
    ticks = 0
    for spans in holds.values():
        ordered = sorted(spans, key=lambda s: s[1])
        for i, (agent_a, _start_a, end_a) in enumerate(ordered):
            for agent_b, start_b, end_b in ordered[i + 1 :]:
                if start_b >= end_a:
                    break
                if agent_a == agent_b:
                    continue
                pairs += 1
                ticks += min(end_a, end_b) - start_b
    return pairs, ticks


# --------------------------------------------------------------------------- #
# Arm 1: no coordination
# --------------------------------------------------------------------------- #
def run_uncoordinated(units: list[Unit], n_agents: int, ticks: int, seed: int) -> Result:
    """Each agent independently picks work from the shared plan.

    No claiming, no locks. Two agents can pick the same unit, and two units that
    share a file can run at once. Nobody finds out until the diff.
    """
    rng = random.Random(seed)
    result = Result("no coordination")
    holds: dict[str, list[tuple[str, int, int]]] = {}
    done: set[int] = set()
    started_by: dict[int, list[str]] = {}
    busy: dict[str, tuple[Unit, int]] = {}
    agents = [f"agent-{i}" for i in range(n_agents)]

    for tick in range(ticks):
        for agent in agents:
            if agent in busy:
                unit, finish = busy[agent]
                if tick < finish:
                    continue
                if unit.index not in done:
                    done.add(unit.index)
                    result.unique_completed += 1
                result.completed += 1
                result.makespan = tick
                del busy[agent]
            # Pick something that *looks* undone. "Looks" is the whole problem:
            # another agent may be halfway through it right now, and there is no
            # way to find out.
            open_units = [u for u in units if u.index not in done]
            if not open_units:
                continue
            unit = rng.choice(open_units)
            starters = started_by.setdefault(unit.index, [])
            if starters and any(s != agent for s in starters):
                result.duplicate_work += 1
                result.wasted_ticks += unit.duration
            starters.append(agent)
            busy[agent] = (unit, tick + unit.duration)
            for path in unit.files:
                holds.setdefault(path, []).append((agent, tick, tick + unit.duration))
        if len(done) == len(units) and not busy:
            break

    pairs, overlap = count_file_conflicts(holds)
    result.conflicting_edits = pairs
    result.wasted_ticks += overlap
    return result


# --------------------------------------------------------------------------- #
# Arms 2 and 3: the real thing
# --------------------------------------------------------------------------- #
def run_coordinated(
    units: list[Unit],
    n_agents: int,
    ticks: int,
    seed: int,
    *,
    use_locks: bool,
    label: str,
) -> Result:
    """Drive the real agent-sync domain layer over the same workload.

    ``use_locks=False`` is the task board alone: work is distributed, so nobody
    duplicates a unit, but two units sharing a file can still run at once.
    ``use_locks=True`` adds ``--avoid-conflicts`` plus real file locks.
    """
    from agent_sync import db, locks, messages, render, tasks
    from agent_sync.errors import AgentSyncError

    root = Path(tempfile.mkdtemp(prefix="agent-sync-bench-"))
    os.environ["AGENT_SYNC_ROOT"] = str(root)
    result = Result(label)
    holds: dict[str, list[tuple[str, int, int]]] = {}

    conn = db.connect()
    try:
        agents = [f"agent-{i}" for i in range(n_agents)]
        for agent in agents:
            db.ensure_agent(conn, agent, name=agent)
        by_title = {}
        for unit in units:
            task = tasks.create_task(
                conn, unit.title, files=list(unit.files), priority=unit.priority
            )
            by_title[task.id] = unit

        busy: dict[str, tuple[str, Unit, int]] = {}
        cursors = dict.fromkeys(agents, 0)

        for tick in range(ticks):
            for agent in agents:
                if agent in busy:
                    task_id, unit, finish = busy[agent]
                    if tick < finish:
                        continue
                    tasks.complete_task(conn, agent, task_id)
                    if use_locks:
                        for path in unit.files:
                            locks.release_lock(conn, agent, path, force=True)
                    messages.send_message(conn, agent, "all", f"done {unit.title}")
                    result.completed += 1
                    result.unique_completed += 1
                    result.makespan = tick
                    del busy[agent]

                # One "turn": what must this agent read to stay in sync? Three
                # honest answers, measured separately because they carry
                # different amounts of information:
                #   board  - the whole board (`status --json`), complete
                #   delta  - only what changed since this agent's cursor, complete
                #   header - the SessionStart summary, deliberately lossy
                # The board/delta pair is the comparison that means something.
                result.turns += 1
                result.context_bytes_board += len(
                    render.render_json(render.status_payload(conn, agent))
                )
                result.context_bytes_delta += len(
                    render.render_delta(conn, agent, cursors[agent])
                )
                result.context_bytes_header += len(render.render_compact(conn, agent))
                cursors[agent] = db.latest_seq(conn)

                task = tasks.claim_next_task(
                    conn, agent, avoid_conflicts=use_locks
                )
                if task is None:
                    continue
                unit = by_title[task.id]
                if use_locks:
                    locked, conflicts = tasks.lock_task_files(conn, agent, task.id)
                    if conflicts:
                        # Somebody took a file between the scheduler's check and
                        # ours. Hand the task straight back rather than editing
                        # under their lock.
                        result.blocked_attempts += 1
                        for path in locked:
                            try:
                                locks.release_lock(conn, agent, path, force=True)
                            except AgentSyncError:
                                pass
                        tasks.release_task(conn, agent, task.id)
                        continue
                busy[agent] = (task.id, unit, tick + unit.duration)
                for path in unit.files:
                    holds.setdefault(path, []).append(
                        (agent, tick, tick + unit.duration)
                    )
            if result.unique_completed == len(units) and not busy:
                break
    finally:
        conn.close()
        os.environ.pop("AGENT_SYNC_ROOT", None)
        shutil.rmtree(root, ignore_errors=True)

    pairs, overlap = count_file_conflicts(holds)
    result.conflicting_edits = pairs
    result.wasted_ticks += overlap
    return result


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def render_table(results: list[Result], config: dict) -> str:
    rows = [
        ("units finished", "unique_completed"),
        ("times work was done", "completed"),
        ("duplicate work", "duplicate_work"),
        ("conflicting edits", "conflicting_edits"),
        ("wasted agent-ticks", "wasted_ticks"),
        ("ticks to drain board", "makespan"),
        ("deferred by a lock", "blocked_attempts"),
    ]
    width = max(len(r.arm) for r in results) + 2
    lines = [
        "agent-sync coordination benchmark",
        "",
        f"  seed {config['seed']}, {config['agents']} agents, "
        f"{config['tasks']} units, {config['files']} files, "
        f"{config['ticks']} tick cap",
        "",
        f"{'':<22}" + "".join(f"{r.arm:>{width}}" for r in results),
        "-" * (22 + width * len(results)),
    ]
    for label, key in rows:
        lines.append(
            f"{label:<22}"
            + "".join(f"{getattr(r, key):>{width}}" for r in results)
        )
    lines.append("")
    measured = next((r for r in results if r.turns), None)
    if measured:
        turns = max(measured.turns, 1)
        board = measured.context_bytes_board // turns
        delta = measured.context_bytes_delta // turns
        header = measured.context_bytes_header // turns
        saved = 100 * (1 - delta / max(board, 1))
        lines.append("context an agent reads per turn to stay in sync:")
        lines.append(f"  whole board (status --json)   {board:>6} B")
        lines.append(f"  delta (--changes-since)       {delta:>6} B   ({saved:.0f}% less)")
        lines.append(f"  header (SessionStart summary) {header:>6} B   (lossy by design)")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--agents", type=int, default=DEFAULT_AGENTS)
    parser.add_argument("--tasks", type=int, default=DEFAULT_TASKS)
    parser.add_argument("--files", type=int, default=DEFAULT_FILES)
    parser.add_argument("--ticks", type=int, default=DEFAULT_TICKS)
    parser.add_argument("--json", metavar="PATH", default=None)
    args = parser.parse_args()

    units = build_workload(random.Random(args.seed), args.tasks, args.files)
    results = [
        run_uncoordinated(units, args.agents, args.ticks, args.seed),
        run_coordinated(
            units, args.agents, args.ticks, args.seed,
            use_locks=False, label="tasks only",
        ),
        run_coordinated(
            units, args.agents, args.ticks, args.seed,
            use_locks=True, label="tasks + locks",
        ),
    ]

    config = {
        "seed": args.seed,
        "agents": args.agents,
        "tasks": args.tasks,
        "files": args.files,
        "ticks": args.ticks,
    }
    sys.stdout.write(render_table(results, config))

    if args.json:
        payload = {
            "config": config,
            "workload": {
                "units": len(units),
                "distinct_files": len({f for u in units for f in u.files}),
                "shared_files": sum(
                    1
                    for path in {f for u in units for f in u.files}
                    if sum(1 for u in units if path in u.files) > 1
                ),
            },
            "results": [r.as_dict() for r in results],
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
