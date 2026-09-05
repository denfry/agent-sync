# Architecture audit

Findings from an adversarial review of agent-sync's coordination guarantees,
carried out by writing multi-process tests that try to break them rather than by
reading the code and reasoning about it. Every entry below was **reproduced
before it was fixed** and has a test that fails on the old code.

The audit's organising question was not "is this code correct?" but:

> Which failures of this system are **silent**?

That question does most of the work here, because agent-sync's failure surface is
unusually quiet. Hooks wrap their bodies in `except Exception: return 0` and fail
*open* — a hook that cannot open the database, or that computes the wrong lock
key, does not warn anyone; it waves the edit through. So a broken lock check and
a repository where nobody happens to be editing the same file produce **exactly
the same observable output**: no message, no error, work proceeding. Four of the
findings below (P0-1, P0-2, P1-1, P1-4) were invisible for that reason. None of
them would have produced a bug report; they would have produced occasional
mysterious lost work, months later, blamed on the model.

Severity is about what an agent can *do wrong* as a result, not about how hard
the bug was to find:

| | Meaning |
|---|---|
| **P0** | A lock or task guarantee can be bypassed. Two agents can edit the same file with no warning. |
| **P1** | Work can be taken, lost, or duplicated, but not silently corrupted. |
| **P2** | Wrong or misleading state that a human can notice and recover from. |

---

## P0-1 — Concurrent cold start fails, and hooks fail open

**Symptom.** With 24 processes opening a brand-new coordination database at the
same instant, **17 of them died** with `sqlite3.OperationalError: database is
locked`.

**Cause.** `connect()` ran `PRAGMA journal_mode=WAL` on every open. That pragma
must briefly take an *exclusive* lock to rewrite the database header, and SQLite
does **not** route that acquisition through the busy handler — so `busy_timeout`,
which is the thing everyone reaches for, does not help at all. The first process
to arrive wins; everyone else fails immediately rather than waiting.

**Why it was P0 and not "an error at startup".** The CLI would have shown a
traceback, which is survivable. The hooks would not: every handler ends in
`except Exception: return 0`, deliberately, so that a broken agent-sync can never
wedge a user's editing session. A PreToolUse hook that cannot open the database
therefore returns 0 — *allow* — and the edit proceeds against a file another
agent holds. **The observable symptom of a completely disabled lock check was no
symptom at all.**

**Fix.** `busy_timeout` is set first, before anything else touches the file. The
WAL switch is retried against a short deadline and falls back to the existing
journal mode rather than raising, since a working database in `delete` mode
coordinates correctly — just with more contention. `synchronous=NORMAL` is set as
WAL's documented companion: a *process* crash (which is what agent-sync actually
recovers from) still cannot lose a committed transaction.

Regression guard: `tests/stress/test_cold_start.py` — 24 processes, cold and
warm, must all get a working handle.

---

## P0-2 — Lock keys never matched inside a linked git worktree

**Symptom.** In a linked `git worktree`, the PreToolUse hook allowed **every**
edit to **every** locked file. Not intermittently — always.

**Cause.** One function was answering two different questions. `repo_root()`
deliberately collapses every linked worktree onto the *main* worktree, so all
branches of one repo share a single `state.sqlite` and can therefore see each
other. That is correct, and it is what makes cross-branch coordination possible
at all. The mistake was using it to answer a different question: *which tree is
this path relative to?*

The consequences composed badly:

- `agent-sync lock src/app.py`, run from `/repo-linked`, resolved `src/app.py`
  against `/repo` — which silently *succeeds*, producing the key `src/app.py`.
- The hook was handed the absolute path `/repo-linked/src/app.py` by Claude Code.
  That path cannot be made relative to `/repo`, so normalization fell through to
  its escape hatch and stored the raw absolute string.

Two keys for one file, never equal, so the lookup found nothing and the hook
returned 0. Both halves looked right in isolation; only the comparison was wrong,
and nothing compares the comparison.

**Fix.** `checkout_root()` now answers "which working tree am I editing" and does
*not* collapse worktrees. Keys taken in a linked worktree are namespaced
`@<worktree>/<path>`, which also fixes the mirror-image bug: the same relative
path in two worktrees is two physically distinct files, and locking one must not
block the other. Cross-worktree overlap on one path is a *merge-time* concern, so
`agent-sync risk` reports it as advice rather than enforcing it as a lock.

Regression guard: `tests/stress/test_worktree_domains.py` reproduces the original
shape — real repo, real linked worktree, absolute path in a hook payload — plus
`tests/test_paths_worktree.py` for the key derivation itself.

---

## P1-1 — Case-insensitive filesystems gave one file two locks

On Windows and macOS `src/App.tsx` and `src/app.tsx` are the same file, but they
were two lock keys, so two agents could each hold "their" lock and edit
simultaneously. Lookups now fold case where the platform folds it, overridable
with `AGENT_SYNC_CASE_SENSITIVE` for a case-sensitive volume on those platforms.

Silent, like the P0s: everyone involved is told they hold the lock.

---

## P1-2 — Ownership evaporated on `/clear` and on compaction

**Symptom.** An agent's locks vanished and its task could be claimed by someone
else, *mid-edit*, with the session still open and working.

**Cause.** Conflict checks asked `is_active(agent)`. Claude Code fires
`SessionEnd` when the user runs `/clear` and when the context compacts, and the
handler parks the agent as `idle` — which is honest about liveness and completely
wrong about ownership. The window is still open, the model is still working, and
under the old rule every lock it held became free *instantly*.

**Fix.** Two questions, two functions. `is_active()` asks "is anyone home right
now?" and is used for display and for choosing whom to message. `holds_resources()`
asks "does this agent still own its locks and claimed task?" — it holds through
`idle` and is released only by *time*: once an agent has not checked in for
`stale_after()` (15 minutes) it is presumed crashed and everything becomes
reclaimable. `offline` — an explicit exit — never holds.

This is the trade-off that matters most in the whole system, so it is stated
plainly: a crashed agent blocks others for up to 15 minutes. The alternative —
releasing early — corrupts live work. Blocking is recoverable and visible;
corruption is neither.

Tests: `tests/test_ownership.py`, and the crash half in
`tests/stress/test_crash_recovery.py`.

---

## P1-3 — Any agent could complete or block any task

`complete-task` and `block-task` had no ownership check at all. Any agent could
close any other agent's in-flight work, which destroys the board's only record of
who is doing what — and the victim finds out by being handed the same task again,
or not at all.

Now refused when a *different, live* agent owns the task, with `--force` as the
override. The operator console forces deliberately: a human steering the board
outranks an agent's claim.

---

## P1-4 — `NotebookEdit` was not treated as a file edit

The hook read `tool_input.file_path`; `NotebookEdit` sends `notebook_path`. Every
notebook edit was therefore invisible to the lock check — and a notebook is
precisely the kind of single large file that two agents collide on.

Silent, again: the notebook is not a text file, so a clobbered cell does not even
show up as a merge conflict.

---

## P2-1 — `append` mishandled a lock the caller already held

`agent-sync append` takes the file's lock, appends, and releases. Called by an
agent that *already* held that lock for a longer edit, it released it on the way
out — silently dropping protection the agent was still relying on.

Fixed once during the audit (only release what this call took), and again after
the stress suite caught the remainder: the command still *re-acquired* the lock,
which overwrote its `reason` and reset its TTL. An agent holding `src/app.py` for
a four-hour refactor and appending a note came back to a one-hour lock labelled
"append". A lock the caller already holds is now left entirely alone.

Test: `tests/stress/test_append.py`.

---

## P2-2 — Dependency cycles were silent poison

A cycle in the task graph means every task in it waits forever, and `claim-next`
skips them all without a word — indistinguishable from an empty board. Creating
one is now refused, and `doctor` reports cycles that a database written by an
older client already contains.

---

## P2-3 — Message ordering broke ties on a random id

Listings ordered by `created_at` and broke ties with the message id, which is
random. Two messages written in the same clock tick could therefore swap places
between two reads, and a reply could render above the message it answered. Every
listing now orders by insertion (`rowid`).

---

## P2-4 — Task ordering had no total tiebreak

Found while writing the scheduler tests, and the same class of bug as P2-3 in a
place the earlier fix did not reach. `claim-next` ranked by priority, then
`created_at`, then the random task id; several other listings had no third key at
all.

This is not theoretical on Windows, where `created_at` has ~16 ms resolution: a
burst of tasks created by one script shares a timestamp, so the board handed them
out in an order nobody could predict from looking at it. The ranking test failed
about half the time before the fix. Ordering now falls back to insertion order
(`rowid`) everywhere.

---

## What the audit checked and found *correct*

Worth recording, because "we tested it and it held" is a result:

- **Lock acquisition under contention.** 12 processes, one file, one instant:
  exactly one winner, eleven `LockConflict`s, one row in the table. The
  `BEGIN IMMEDIATE` transaction was already doing its job.
- **`claim-next` under contention.** 16 processes, 10 tasks: ten distinct claims,
  six honest "nothing available". No task was ever handed out twice.
- **Blocking waiters.** 8 processes queuing on one file with `--wait`: every one
  eventually acquired, and the recorded critical sections never overlapped.
- **Crash integrity.** Six writers `SIGKILL`ed mid-transaction:
  `PRAGMA integrity_check` clean, no event without its state change, no state
  change without its event, and the next process could still write.
- **Delivery accounting.** Eight concurrent push hooks for one agent: several
  *saw* the same pending message (a read, which cannot conflict), exactly one
  *recorded* each delivery.

---

## Method

- Tests are **separate OS processes**, not threads. agent-sync's correctness
  claim is about independent processes serializing through SQLite; a threaded
  test shares a connection and proves nothing about that.
- Workers spin until a shared **wall-clock barrier** before acting, so they
  collide on purpose rather than by luck.
- Assertions are about **impossible states** ("two agents own one task"), never
  about who won a race. A test that asserts a winner is a test that will be
  deleted the first time it flakes.
- Crashes are `os._exit(9)` and `TerminateProcess`/`SIGKILL` — no `finally`, no
  atexit, no SessionEnd. That is what a closed laptop lid does.

See [INVARIANTS.md](INVARIANTS.md) for the properties themselves and the test
that enforces each one.
