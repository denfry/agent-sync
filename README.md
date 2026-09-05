# agent-sync

[![Release](https://github.com/denfry/agent-sync/actions/workflows/release.yml/badge.svg)](https://github.com/denfry/agent-sync/actions/workflows/release.yml)
[![Latest release](https://img.shields.io/github/v/release/denfry/agent-sync?sort=semver)](https://github.com/denfry/agent-sync/releases)
[![PyPI](https://img.shields.io/pypi/v/claude-agent-sync.svg)](https://pypi.org/project/claude-agent-sync/)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**Three AI coding agents in one repo don't know the others exist.**

Two of them edit `src/auth.py` at the same time and one silently overwrites the
other. A third spends twenty minutes on a task someone already finished. Nobody
did anything wrong — each session is its own process with its own context, and
there is no shared state for any of them to check.

agent-sync gives them one: a SQLite file in your repo that lets independent
sessions **see each other, claim distinct work, lock files, and talk**. No
server, no network, no daemon. Standard library only.

```bash
pip install claude-agent-sync
cd your-repo && agent-sync install --target auto --write && agent-sync doctor
```

> Claude Code · Codex CLI · OpenCode · any MCP client · any shell agent
> Python 3.10+ · macOS · Linux · Windows

[Try it in 60 seconds](#try-it-in-60-seconds) · [What it gives you](#what-it-gives-you) ·
[Honest capability table](#what-actually-gets-enforced) · [Commands](#commands) ·
[Docs](#documentation) · [Limitations](#limitations)

---

## Try it in 60 seconds

Two agents, one file, one collision — reproducible in a single shell. In real use
each agent is its own window and identity is automatic; here `AGENT_SYNC_ID`
stands in for that.

```bash
mkdir /tmp/demo && cd /tmp/demo && git init -q . && mkdir -p src/api && touch src/api/auth.py

AGENT_SYNC_ID=backend agent-sync register --name backend --role "API + DB"
AGENT_SYNC_ID=tests   agent-sync register --name tests   --role "pytest"

AGENT_SYNC_ID=backend agent-sync create-task "Add /login endpoint" --file src/api/auth.py
AGENT_SYNC_ID=backend agent-sync claim-next --lock
```
```text
Claimed task `task-7a145f66`: Add /login endpoint [in_progress]  files: src/api/auth.py
  locked: src/api/auth.py
```

Now the other agent tries to edit that file. This is the exact JSON Claude Code
sends its `PreToolUse` hook:

```bash
printf '{"tool_name":"Edit","tool_input":{"file_path":"src/api/auth.py"}}' \
  | AGENT_SYNC_ID=tests agent-sync hook pre-tool-use; echo "exit=$?"
```
```text
[agent-sync] BLOCKED: src/api/auth.py is locked by backend [backend] until
2026-09-05T09:08:14+00:00 (task task-7a145f66).
Wait for it with `agent-sync lock src/api/auth.py --wait=60`, or coordinate:
`agent-sync send --to backend --message "..."`.
exit=2
```

Exit code 2 is how Claude Code blocks a tool call. The edit never happens.

The other agent does not have to guess what to do instead:

```bash
AGENT_SYNC_ID=tests agent-sync next --explain
```
```text
Nothing claimable right now.

skipped:
  `task-7a145f66` Add /login endpoint: owned by a live agent — backend
```

Full three-agent narrative: [`examples/workflow.md`](examples/workflow.md).

---

## What it gives you

**A task board that hands out distinct work.** `claim-next` is atomic, so twenty
simultaneous callers take twenty *different* tasks. It ranks deterministically
(priority, then oldest, then insertion order), skips work blocked by a
dependency or needing a capability this session lacks, and with
`--avoid-conflicts` skips work whose files someone else is holding. When there is
nothing to do, `next --explain` says why.

**File locks that actually block.** Under Claude Code, the `PreToolUse` hook
refuses an edit to a file another agent holds. Locks have a TTL, are released
automatically when their owner goes stale, and namespace correctly across git
worktrees.

**Messages that reach a busy agent.** Send to an id, name, role, or `all`.
Messages are *pushed* into other sessions' context on their next prompt, and a
message aimed at a specific agent blocks that agent's turn-end until it reacts —
so a session deep in a task cannot silently ignore it.

**Conflict prediction before the edit.** `agent-sync risk src/auth.py` weighs
locks, other agents' declared files, recent edits, and cross-worktree overlap
into one graded answer, and exits 2 when it is a hard block:

```text
BLOCKED  src/api/auth.py
         [lock] locked by backend until 2026-09-05T09:08:14+00:00 (task task-7a145f66)
         [task] declared by backend's task task-7a145f66 ('Add /login endpoint')
```

**Delta sync instead of re-reading the board.** `status --changes-since <cursor>`
returns only what happened since your last turn — 96–98% less context than the
full board ([measured](docs/BENCHMARKS.md)).

**Crash recovery with nothing to run.** A killed session's locks and task return
to the pool once it goes stale. No cleanup command, no supervisor, no daemon.

**Diagnostics for a system whose failures are silent.** `agent-sync doctor`
checks Python, PATH, repo and worktree resolution, schema version, WAL,
integrity, stale state, dependency cycles, hook wiring and environment
overrides — because a missing hook and a quiet repo otherwise look identical.

**A live operator console.** `agent-sync console` streams what agents are doing
and lets a human steer: message, reassign, unblock, break a lock, walk a
dependency tree.

---

## What actually gets enforced

The important distinction, stated plainly rather than buried: **only Claude Code
can stop an edit.** Everywhere else agent-sync gives the model the information
and the vocabulary to avoid a collision, and the model has to use it.

| Level | Platform | Automatic | Enforced |
|---|---|---|---|
| **4** | Claude Code | Board injected at session start, messages pushed each prompt, presence tracked | **Edits to locked files are blocked** (PreToolUse, exit 2) |
| **3** | Any MCP client (Codex CLI, OpenCode, Claude Code, …) | Coordination appears as typed tools in the model's tool list | Nothing hard-blocks — but a tool result is much harder to ignore than a line of instructions |
| **2** | Codex CLI, OpenCode | `AGENTS.md` is read every session, so the rules are always in context | Advisory |
| **1** | Any shell agent, or a human | Nothing | Advisory |

Even at level 4 the enforcement covers *tool-driven* edits. An agent that shells
out with `bash -c 'echo x >> src/app.py'` bypasses it. That is deliberate:
enforcing locks by making files read-only on disk would fight the editor, the
build, and git, and a crashed agent would leave a read-only tree behind. Advisory
locks with hook enforcement fail in a recoverable direction.

`agent-sync install --target auto --write` sets up whatever it finds;
`agent-sync doctor` tells you what you actually got.

---

## Install

```bash
pip install claude-agent-sync                     # or: pipx install claude-agent-sync
pip install "claude-agent-sync[tui]"              # + the live operator console
pip install "git+https://github.com/denfry/agent-sync"   # latest unreleased
```

Then, inside your repository:

```bash
agent-sync install --target auto --write   # detects Claude Code / Codex / OpenCode
agent-sync doctor                          # verify what is actually wired up
```

`install` **merges** into existing config, never replaces it, and backs up any
file it touches. Run it without `--write` to see what it would do.

For MCP clients:

```bash
claude mcp add agent-sync -- agent-sync mcp     # Claude Code
```
```toml
# ~/.codex/config.toml
[mcp_servers.agent-sync]
command = "agent-sync"
args = ["mcp"]
```

Per-platform configuration: [docs/AGENT_INTEROP.md](docs/AGENT_INTEROP.md).

---

## Git worktrees

The recommended layout for parallel work — one worktree per agent — is handled
specifically:

- **One database per repository, not per worktree**, so agents on different
  branches see each other.
- **Lock keys are namespaced per checkout** (`@feature/src/app.py`), because the
  same relative path in two worktrees is two different files on disk. Locking one
  must not block the other.
- **Cross-worktree overlap is advice, not a lock**: `agent-sync risk` flags the
  same path held on another branch as a merge-time concern.

---

## Commands

| Command | What it does |
| --- | --- |
| `register --name N [--role R] [--capability C]` | Register / update the current agent. |
| `whoami [--json]` | Your resolved agent id and how it was determined. |
| `status [--compact] [--json] [--changes-since N]` | The board, a terse header, or only what changed. |
| `events [--since N] [--type T] [--json]` | The raw coordination event stream. |
| `create-task "T" [--file P] [--priority N] [--depends-on T] [--requires C]` | Create a task. |
| `depend A B` | Add a dependency edge (refuses a cycle). |
| `claim-task T [--lock] [--force]` · `claim-next [--lock] [--avoid-conflicts]` | Take work by name, or take the best available. |
| `next [--explain]` | What `claim-next` would give you, and why not otherwise. |
| `complete-task T` · `block-task T --reason R` · `release-task T` | Finish, park, or hand work back. |
| `tasks [--json]` | List tasks with dependency state. |
| `lock FILE [--reason R] [--ttl MIN] [--wait[=SEC]]` · `lock --resource KEY` | Lock a file or a named resource. |
| `unlock FILE [--force]` · `locks [--all] [--json]` | Release; list. |
| `append FILE [--content T] [--wait[=SEC]]` | Atomically append under a lock. |
| `risk FILE... [--impact] [--json]` | Is it safe to edit? Exit 2 if hard-blocked. |
| `send --to R --message M [--reply-to ID]` · `inbox` · `read-message ID` · `ack ID` · `thread ID` | Messaging. |
| `decision "..."` · `log "..."` | Shared decisions; activity log. |
| `gc` | Re-status stale agents, drop expired locks, trim old logs. |
| `doctor` | Diagnose this installation. |
| `install --target claude\|codex\|opencode\|generic\|auto [--write]` | Wire up an integration. |
| `console` | Live operator console (needs the `tui` extra). |
| `mcp` | Run the MCP server on stdio. |
| `hook {session-start,user-prompt-submit,pre-tool-use,post-tool-use,stop,session-end}` | Hook entry points. |

`agent-sync <command> --help` for details.

---

## Documentation

| | |
|---|---|
| [INVARIANTS.md](docs/INVARIANTS.md) | The 32 properties agent-sync promises, each mapped to the test that enforces it |
| [ARCHITECTURE_AUDIT.md](docs/ARCHITECTURE_AUDIT.md) | Every bug an adversarial review found, why each was silent, and how it was fixed |
| [SECURITY_MODEL.md](docs/SECURITY_MODEL.md) | Trust boundaries, prompt injection, and what agent-sync explicitly does **not** defend against |
| [BENCHMARKS.md](docs/BENCHMARKS.md) | What each coordination layer removes, measured — including where locks cost 2.2× |
| [PROTOCOL.md](docs/PROTOCOL.md) | Schema/protocol versioning, mixed-version safety, exit codes |
| [EVENTS.md](docs/EVENTS.md) | All 18 event types and the delta-sync cursor contract |
| [AGENT_INTEROP.md](docs/AGENT_INTEROP.md) | Per-platform setup and what each one can enforce |
| [NEXT_GENERATION_PLAN.md](docs/NEXT_GENERATION_PLAN.md) | What is planned, what was rejected, and why |

---

## How it works

```text
   ┌────────────┐   ┌────────────┐   ┌────────────┐
   │  frontend  │   │  backend   │   │   tests    │   independent sessions
   └─────┬──────┘   └─────┬──────┘   └─────┬──────┘
         │ CLI · hooks · MCP              │
         └────────────────┼────────────────┘
                          ▼
            .claude/coordination/state.sqlite          (shared state, no server)
   agents · tasks · task_deps · locks · messages · decisions · activity · events
```

Every write runs in a short `BEGIN IMMEDIATE` transaction, so independent
processes serialize through SQLite. WAL mode, a busy timeout, and a retried WAL
switch mean a dozen sessions can start at the same instant without one of them
failing to open the database — which matters more than it sounds, because hooks
fail *open*: a failed open is a disabled lock check with no error message.

Add `.claude/coordination/` to `.gitignore` (this project's already does).

---

## Limitations

- **Coordination is advisory.** The hook enforces locks for tool-driven edits; a
  shell command bypasses it. Locks are cooperation, not OS-level file locking.
- **`--wait` is not fair.** It polls, so a waiter can be overtaken under
  sustained contention. A recorded queue is on the plan, deferred because it is a
  second thing that can leak on a crash.
- **A crashed agent blocks others for up to 15 minutes**, until it goes stale.
  This is a deliberate trade: releasing sooner corrupts live work, because
  Claude Code parks a *still working* session as idle on `/clear` and on
  compaction. Blocking is recoverable and visible; corruption is neither. Tune
  with `AGENT_SYNC_STALE_MINUTES`.
- **Single repo, single machine.** No cross-repo or cross-machine coordination —
  an explicit non-goal.
- **Not a security boundary.** Every agent that can run agent-sync can already
  edit the repo and the database. See [SECURITY_MODEL.md](docs/SECURITY_MODEL.md).
- **More agents than independent work is slower, not faster.** Six agents on
  eight files takes 2.2× longer *with* locks than without — because they cannot
  actually work in parallel. agent-sync makes that visible instead of turning it
  into merge conflicts. [Measured here.](docs/BENCHMARKS.md)

---

## Comparison

| Approach | Shared live state | Blocks conflicting edits | Distributes work | Best for |
| --- | --- | --- | --- | --- |
| **Plain `CLAUDE.md`** | No (static text) | No | No | Conventions, not coordination |
| **A human relaying messages** | In your head | No | Manually | Two windows, low traffic |
| **Git worktrees alone** | No (isolated trees) | Avoids by isolation | No | Big independent features |
| **agent-sync** | Yes (SQLite) | Yes (hook, Claude Code) | Yes (atomic task board) | Several agents, one repo |

agent-sync composes with worktrees: use worktrees to isolate features, and
agent-sync to coordinate the shared and generated files they still both touch.

---

## FAQ

**Do I need a server?** No. One SQLite file, managed by Python's stdlib. Nothing
to run, nothing that can be "down".

**What if two agents start at the same instant?** They serialize. This is tested
with 24 real processes opening a brand-new database simultaneously — it used to
fail for 17 of them, which is [P0-1](docs/ARCHITECTURE_AUDIT.md).

**A session crashed holding a lock.** It is released automatically once the agent
goes stale (15 minutes). `agent-sync gc` does it now; the console can break a
specific lock immediately.

**Will the hook block my own edits?** No. You can always edit files you hold.

**Does it work outside Claude Code?** Yes — the CLI and the MCP server work
anywhere. What differs is enforcement; see [the table above](#what-actually-gets-enforced).

**Two agents are running different versions.** Fine. Schema evolution is additive
only, and every released schema is covered by a migration test. A database
written by a *newer* client is refused rather than half-migrated.
[PROTOCOL.md](docs/PROTOCOL.md)

---

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) for dev setup and conventions;
[SECURITY.md](SECURITY.md) for the security policy;
[CHANGELOG.md](CHANGELOG.md) for changes.

```bash
pytest -q           # fast suite (333 tests)
pytest -m stress    # multi-process concurrency and crash suite (~2 min)
```

New behaviour needs a line in [INVARIANTS.md](docs/INVARIANTS.md) and the test
that enforces it.

## Maintainer

Built and maintained by [@denfry](https://github.com/denfry).

## License

[MIT](LICENSE).
