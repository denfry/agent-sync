# Benchmarks

What each layer of coordination actually removes, measured rather than asserted.

```bash
python scripts/benchmark.py
python scripts/benchmark.py --agents 6 --tasks 40 --files 8   # high contention
```

Raw results for three configurations are committed under
[`docs/benchmarks/`](benchmarks/), regenerable byte-for-byte from the seed.

---

## What is measured, and what is not

**Not speed.** agent-sync does not make a model think faster, and any number
claiming otherwise would be measuring the model, not the tool. What it removes is
*collisions*, and collisions are countable:

- **duplicate work** — two agents doing the same unit;
- **conflicting edits** — two agents holding one file over overlapping time,
  which is exactly the situation where one write lands on top of another and
  neither agent finds out;
- **wasted agent-time** — ticks spent on either of the above;
- **context cost** — bytes an agent must read per turn to stay in sync.

**Two of the three arms are real code.** "Tasks only" and "tasks + locks" drive
the actual `agent_sync` scheduler against a real SQLite database, so what is
measured is the shipped implementation. Only the uncoordinated arm is simulated,
because "no coordination" has no code to run.

**The uncoordinated arm is a construction.** It models each agent independently
picking from a shared plan — the common setup, and the one this project exists
because of — but the exact collision rate falls out of how much the workload's
files overlap. That is a parameter here and a property of your repository in
reality. Read the *shape* of the result (which layer removes which failure), not
the absolute numbers.

**Determinism.** Every arm draws from a seeded RNG; durations, priorities and
file assignments are generated once and shared by all three, so the arms differ
only in coordination strategy. Every arm stops the moment its board is drained,
so trailing idle time is never mistaken for a difference between strategies.

---

## Result 1 — the default board

4 agents, 40 units, 25 files, seed 20260905
([raw](benchmarks/default.txt) · [json](benchmarks/default.json))

| | no coordination | tasks only | tasks + locks |
|---|---:|---:|---:|
| units finished | 40 | 40 | 40 |
| times work was done | **53** | 40 | 40 |
| duplicate work | **13** | 0 | 0 |
| conflicting edits | **71** | **23** | **0** |
| wasted agent-ticks | 308 | 62 | 0 |
| ticks to drain board | 64 | 48 | 48 |

Three things worth reading off this.

**The task board removes duplicate work completely, and that is the bigger win.**
13 of 53 units of effort — a quarter of everything the uncoordinated fleet did —
was a second agent redoing work someone else was already doing. Nobody involved
could have noticed: the plan says the task is open because the agent doing it had
no way to say otherwise.

**A task board alone does not stop file collisions.** 23 remain. Two *different*
tasks legitimately touching one file is normal in any real repository, and
distributing the tasks does nothing about it. This is the gap locks exist for,
and it is the number that justifies the lock layer existing at all.

**Here, locks cost nothing.** Same 48 ticks to drain the board, zero conflicts.
With enough independent work available, `--avoid-conflicts` simply picks a
different task rather than waiting. That is not free in general — see the next
result.

---

## Result 2 — high contention, where coordination costs something

6 agents, 40 units, **8 files**, seed 20260905
([raw](benchmarks/high-contention.txt) · [json](benchmarks/high-contention.json))

| | no coordination | tasks only | tasks + locks |
|---|---:|---:|---:|
| duplicate work | 18 | 0 | 0 |
| conflicting edits | **194** | **86** | **0** |
| wasted agent-ticks | 723 | 244 | 0 |
| ticks to drain board | 53 | **33** | **72** |

This is the honest one, and it is why it is in this document.

Squeeze six agents onto eight files and locks become **2.2× slower** to drain the
board (33 → 72 ticks). The agents are serialized because they genuinely cannot
work in parallel: there are more agents than there are independent things to
edit. The uncoordinated arm "finishes" faster only by producing 194 conflicting
edits and 18 duplicated units — output that a human then has to reconcile, at a
cost this simulation does not attempt to price.

The design conclusion is not "locks are slow", it is **more agents than
independent work is not a configuration worth running**. If your fleet looks like
this result, the fix is fewer agents or better-partitioned tasks, and
`agent-sync risk` and `next --explain` will tell you which. The tool makes the
contention visible instead of converting it into merge conflicts.

---

## Result 3 — a larger board

8 agents, 120 units, 60 files, seed 20260905
([raw](benchmarks/large-board.txt) · [json](benchmarks/large-board.json))

| | no coordination | tasks only | tasks + locks |
|---|---:|---:|---:|
| duplicate work | 32 | 0 | 0 |
| conflicting edits | 126 | 43 | 0 |
| wasted agent-ticks | 567 | 107 | 0 |
| ticks to drain board | 90 | 69 | 71 |

At a realistic ratio of agents to work, the pattern from result 1 holds and the
lock layer costs 2 ticks out of 71 (~3%) to eliminate 43 conflicting edits. This
is the regime agent-sync is designed for.

---

## Context cost

Measured on every turn of the coordinated arms — three answers to "what must an
agent read to stay in sync?", carrying different amounts of information:

| Board | whole board (`status --json`) | delta (`--changes-since`) | saving |
|---|---:|---:|---:|
| 40 units | 22,949 B | 828 B | **96%** |
| 40 units, high contention | 23,245 B | 1,053 B | **95%** |
| 120 units | 66,478 B | 1,194 B | **98%** |

Both carry complete information — the delta is not a summary, it is everything
that happened since the reader's cursor. The whole board grows with the board;
the delta grows with *activity since your last turn*, which is why the saving
widens as the board gets bigger.

The SessionStart header (`status --compact`, 578–689 B) is a third thing and is
deliberately lossy: a one-line summary plus the first few claimable tasks, cheap
enough to inject unconditionally at the start of every session.

---

## Notes on reading these numbers

- **"Deferred by a lock" is 0 in every run.** That counter fires when a file is
  taken between the scheduler's conflict check and the actual lock. In a
  single-process simulation those two steps are adjacent, so the window never
  opens. Across real processes it does open, which is why the code handles it
  (hand the task straight back rather than edit under someone's lock) — and why
  `tests/stress/` exists to exercise that path for real.
- **Ticks are not seconds.** A tick is one scheduling opportunity per agent. Real
  turns take minutes and vary enormously; the ratios are the meaningful part.
- **The simulation has no failures.** No agent crashes, no lock expires, nothing
  goes stale. Those paths are covered by `tests/stress/test_crash_recovery.py`
  rather than being priced here.
- **Reproduce them:** `python scripts/benchmark.py --json out.json`. Same seed,
  same numbers, any machine.
