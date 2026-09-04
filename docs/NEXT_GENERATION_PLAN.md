# agent-sync — next-generation plan

Scored by **impact × confidence ÷ (effort + regression risk)**, not by how
interesting the idea is. A multi-agent coordination system is only worth having
if agents can trust its state under concurrency and crashes, so correctness work
outranks every feature below it.

Status legend: `[x]` shipped on this branch · `[ ]` planned · `[~]` in progress.

---

## NOW — landing in this cycle

### Correctness (all evidence-backed; see [ARCHITECTURE_AUDIT.md](ARCHITECTURE_AUDIT.md))

- [x] **P0-1 Concurrent cold start failed.** `PRAGMA journal_mode=WAL` needs a
  brief exclusive lock that SQLite does *not* route through the busy handler.
  17 of 24 processes opening a fresh database simultaneously died with
  `database is locked`; hooks swallow exceptions and fail open, so the practical
  result was a **silently skipped lock check**. Fixed: busy timeout first, WAL
  switch retried with a deadline and a safe fallback.
- [x] **P0-2 Worktree lock keys never matched.** In a linked worktree the CLI
  stored `src/app.py` while the PreToolUse hook stored a raw absolute path, so
  the hook waved every locked edit through. Fixed with `checkout_root()` and
  `@<worktree>/` key namespacing.
- [x] **P1 Case-insensitive filesystems.** `src/App.tsx` and `src/app.tsx` are
  one file on Windows/macOS but were two lock keys.
- [x] **P1 Ownership evaporated on `/clear` and compaction.** `SessionEnd` parks
  a still-working session as `idle`, which under the old `is_active` rule
  released every lock instantly. Split into `holds_resources()` (ownership,
  survives idle, released by staleness) vs `is_active()` (liveness).
- [x] **P1 Any agent could complete or block any task.** Now refused unless
  `--force`.
- [x] **P1 `NotebookEdit` was not treated as a file edit.**
- [x] **P2 `append` released a lock the caller already held.**
- [x] **P2 Dependency cycles silently starved the board.** Refused on creation,
  reported by `doctor`.
- [x] **P2 Message ordering broke ties by random id**, so a reply could render
  before the message it answered.
- [x] Schema/protocol versioning with a fail-safe refusal for newer databases.
- [x] Bounded event and activity logs (they were unbounded).

### Capabilities

- [x] Event log with a monotonic cursor + `status --changes-since` / `events`
  (delta sync instead of re-reading the board every turn).
- [x] Scheduler 2.0: deterministic ranking, capability matching,
  `--avoid-conflicts`, `next --explain`, `release-task`.
- [x] `agent-sync risk` — conflict prediction, with an **optional** external
  impact provider.
- [x] `agent-sync doctor`.
- [x] `agent-sync install --target claude|codex|opencode|generic|auto` with
  honest capability levels and config backups.
- [x] `agent-sync mcp` — stdio MCP server reusing the same domain layer.
- [x] Operator console: inspect agent, reassign, unblock, dependency tree,
  refused-edit (contention) feed, gc.

### Remaining in this cycle

- [~] **Adversarial multi-process test suite** (`tests/stress/`): lock race,
  task race, crash recovery, worktree domains, messaging, high-contention
  append, cold-start regression guard, kill-during-write integrity.
- [ ] Fast unit tests for every new invariant (worktree keys, case folding,
  `holds_resources`, ownership refusal, cycles, delta sync, doctor, adapters,
  risk, MCP wire protocol).
- [ ] [INVARIANTS.md](INVARIANTS.md) — the invariants, each mapped to the test
  that enforces it.
- [ ] [SECURITY_MODEL.md](SECURITY_MODEL.md) — trust boundaries, prompt
  injection, path traversal, terminal escapes, what agent-sync does *not*
  defend against.
- [ ] [BENCHMARKS.md](BENCHMARKS.md) + committed raw results from a
  deterministic simulation comparing: no coordination / tasks only / tasks +
  locks + messaging.
- [ ] [EVENTS.md](EVENTS.md), [PROTOCOL.md](PROTOCOL.md),
  [AGENT_INTEROP.md](AGENT_INTEROP.md).
- [ ] README rewrite: the problem in the first screen, a reproducible 3-agent
  demo, honest capability table.
- [ ] Skill update for the new commands; CI job for the stress suite; migration
  test from every previously released schema.

---

## NEXT — earned, but not this cycle

- **Lock queue with fairness.** `--wait` currently polls, so under sustained
  contention a waiter can starve while luckier callers slip in. A recorded
  waiter queue would make acquisition FIFO. Deferred because the observed
  contention pattern (a handful of agents, minute-scale locks) does not yet
  produce starvation, and a queue adds a second thing that can leak on a crash.
- **Cross-worktree advisory locks.** Today the same relative path in two
  worktrees is a `medium` risk signal. A soft "someone else is changing this
  file on another branch" claim would surface merge conflicts earlier.
- **Impact provider as a first-class plugin point.** One documented env contract
  exists; a small registry (name, command, parser) would let more than one tool
  supply the signal.
- **`agent-sync watch`** — long-lived event tail for a TUI or an external
  integration, over the cursor that already exists.
- **Per-agent delivery cursors for messages**, replacing the
  `message_deliveries` table with a single `last_delivered_seq` per agent. Fewer
  rows and one fewer race, but it is a non-additive change and needs a protocol
  bump.
- **Structured task results.** Completing a task carries no payload; a small
  free-text/JSON result would let a dependent task read what its dependency
  actually produced.

---

## LATER — plausible, unproven

- Priority ageing so low-priority work cannot starve forever.
- Critical-path hints (longest dependency chain first) — needs evidence that a
  real board is deep enough for it to matter.
- Task groups / parent-child decomposition.
- A read-only web or TUI dashboard beyond the current console.
- Multi-repo coordination (one agent working across several checkouts).

---

## REJECTED — and why

- **A daemon / background service.** Would fix polling latency and enable push
  notifications, and it is the wrong trade: agent-sync's operational promise is
  that it has no moving parts, cannot be "down", and needs no lifecycle
  management. SQLite plus short transactions already gives correct
  serialization; a daemon would add a process to supervise, a socket to secure,
  and a new class of split-brain bug.
- **Vendoring a dependency graph (imports, ASTs, call edges).** Real indirect
  conflict detection needs a language-aware index. Building one inside
  agent-sync would double the project's size and duplicate tools that already do
  it well. The optional provider contract gets most of the value at ~40 lines.
- **Requiring `codebase-index`.** Same reasoning inverted: the coordination
  guarantees must hold with nothing else installed.
- **Making the TUI a hard dependency.** The console is genuinely useful, and it
  is still an extra. Core coordination stays standard-library only so
  `pipx install claude-agent-sync` cannot fail on a terminal stack.
- **A cryptographic identity/permission model between agents.** Every agent on
  the machine can already read the database and run the CLI; signing messages
  would be security theatre, not a boundary. The trust model is documented
  instead — see SECURITY_MODEL.md.
- **Enforcing locks by making files read-only on disk.** Tempting (it would
  catch agents that bypass the hook), but it fights the editor, the build, git,
  and every tool that legitimately writes; a crashed agent would leave a
  read-only tree behind. Advisory locks with hook enforcement fail in a
  recoverable direction.
- **Cross-machine / networked coordination.** Explicit non-goal. Local, small,
  composable.
- **Auto-resolving edit conflicts.** agent-sync's job is to *prevent* the
  collision, not to merge after one. Merging is git's job.
- **Making `--avoid-conflicts` the default for `claim-next`.** It is the right
  behaviour for unattended auto-claim (where it *is* the default) but as a
  global default it silently changes what an existing pipeline is handed. Opt-in
  in the CLI, on by default in the hook.

---

## Version recommendation

Deferred to the final report, and it will be argued from the diff: this cycle
fixes two lock-bypass bugs and changes ownership semantics, which is more than a
patch and less than a promise of long-term API stability.
