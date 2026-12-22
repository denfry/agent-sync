# agent-sync

[![Release](https://github.com/denfry/agent-sync/actions/workflows/release.yml/badge.svg)](https://github.com/denfry/agent-sync/actions/workflows/release.yml)
[![Latest release](https://img.shields.io/github/v/release/denfry/agent-sync?sort=semver)](https://github.com/denfry/agent-sync/releases)
[![PyPI](https://img.shields.io/pypi/v/claude-agent-sync.svg)](https://pypi.org/project/claude-agent-sync/)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**Coordinate multiple AI coding-agent sessions running in the same repository.**

agent-sync is a shared, local coordination layer for independent CLI
coding-agent sessions — Claude Code, and any other agent or shell. It lets them
*see each other, claim tasks, lock files, exchange messages, log activity, and
avoid edit conflicts* — with no server and no network access. It ships as a small
stdlib-only Python CLI (`agent-sync`), a Claude Code **skill** (`/agent-sync`),
and a set of Claude Code **hooks**, and the agent-agnostic CLI works from any
tool.

> **Works with:** Claude Code (skill + hooks) · Cursor, Codex CLI, Gemini CLI and
> any other MCP client (built-in MCP server) · any shell via the `agent-sync`
> command · Python 3.10+ · macOS · Linux · Windows.

## Contents

[Problem](#the-problem) · [Solution](#the-solution) · [Features](#features) ·
[Install](#install) · [Quickstart](#quickstart) · [Example](#example-three-agents) ·
[Commands](#commands) · [Hooks](#hook-setup) · [MCP](#mcp-server) ·
[Several projects](#several-projects-on-one-machine) · [Storage](#data-storage) ·
[Safety](#safety-model) · [Limitations](#limitations) · [Roadmap](#roadmap) ·
[Comparison](#comparison) · [FAQ](#faq) · [Contributing](#contributing)

---

## The problem

You open three Claude Code sessions on the same project — one on the frontend,
one on the backend, one writing tests. Each is its own process with its own
context. They have **no idea the others exist**. So:

- Two sessions edit the same file and silently clobber each other.
- One renames an API while another is still coding against the old shape.
- Nobody knows who is doing what, or what was already decided.

`CLAUDE.md` is static. A human relaying messages between windows doesn't scale.
There is no shared operational state.

## The solution

A single SQLite database inside your repo (`.claude/coordination/state.sqlite`)
acts as shared memory for every session, exposed through:

1. **A CLI** — `agent-sync` — for agents (and humans) to read and update state.
2. **A skill** — `/agent-sync` — that teaches Claude *when and how* to coordinate.
3. **Hooks** — a `PreToolUse` hook that **blocks an edit to a file another active
   agent has locked** (exit code 2), `UserPromptSubmit`/`Stop` hooks that **push
   messages from other agents into this session's context** (so they can't be
   ignored), plus `SessionStart`/`PostToolUse`/`SessionEnd` hooks for presence,
   activity logging, and cleanup.

```text
   ┌────────────┐   ┌────────────┐   ┌────────────┐
   │  frontend  │   │  backend   │   │   tests    │   Claude Code sessions
   └─────┬──────┘   └─────┬──────┘   └─────┬──────┘
         │ agent-sync     │ agent-sync     │ agent-sync   (CLI + hooks)
         └────────────────┼────────────────┘
                          ▼
            .claude/coordination/state.sqlite          (shared state, no server)
            agents · tasks · locks · messages · decisions · activity
```

## Features

- **File locks with leases** — claim a file before editing; the lease renews
  itself while you keep editing that file and lapses after 60 idle minutes
  (configurable), so a crashed session never blocks others forever.
- **Enforcement that covers the shell too** — the `PreToolUse` hook blocks
  `Edit`/`Write`/`MultiEdit`/`NotebookEdit` on a file someone else locked, and
  also recognises the usual ways a `Bash` or `PowerShell` command writes files
  (`>`, `tee`, `sed -i`, `rm`, `mv`, `Set-Content`...).
- **Task board** — create / claim / complete / block tasks; a task owned by an
  active agent can't be stolen.
- **Presence** — agents register and heartbeat; everyone sees which file each
  agent is editing and how far along it is (`agent-sync progress 60`). Stale and
  offline agents decay automatically and stop holding locks.
- **Several projects, kept apart** — locks and tasks never leave their repo, but
  agents see that other projects on the machine have agents working, and can
  message them when you ask (`send --project`).
- **MCP server** — `agent-sync mcp` exposes the same coordination as MCP tools,
  so Cursor, Codex CLI, Gemini CLI and other MCP clients join in.
- **One-command setup and a doctor** — `agent-sync install` sets a repo up (and
  upgrades older installs); `agent-sync doctor` tells you what's wrong.
- **Messaging that reaches busy agents** — send to an agent, a name, a role,
  or `all`. With the hooks installed, messages are **pushed into other sessions'
  context**: injected on every prompt (`UserPromptSubmit`), and a message aimed
  at a *specific* agent even blocks that agent's turn-end (`Stop`) until it reacts
  — so a session deep in a task can't silently ignore it. Still a polled inbox
  (`agent-sync inbox`) for everything else.
- **Decisions & activity log** — record architecture decisions and an audit
  trail of edits.
- **Hooks that actually enforce** — `PreToolUse` fails *closed* on a real lock
  conflict; everything else fails *open* so it never gets in your way.
- **Live operator console** — `agent-sync console` streams who's doing what,
  how agents talk to each other, and lets a human steer in real time (send
  messages/directives, lock files to stop edits, drive the task board).
- **Zero runtime dependencies for the core** — the CLI and hooks are pure
  Python standard library + SQLite. Only the live console needs an extra
  (`pip install "claude-agent-sync[tui]"`).

## Install

```bash
pipx install claude-agent-sync        # or: uv tool install claude-agent-sync
                                      # or: pip install claude-agent-sync
cd your-repo
agent-sync install                    # skill + hooks + .gitignore entry
agent-sync doctor                     # verify; prints a fix for anything wrong
```

`agent-sync install` copies the skill to `.claude/skills/agent-sync/`, merges the
hooks into `.claude/settings.json` (keeping any hooks you already have), adds
`.claude/coordination/` to `.gitignore` and creates the database. It's safe to
re-run: entries from older agent-sync versions are upgraded in place. Options:

| Flag | Effect |
| --- | --- |
| `--local` | Write hooks to `.claude/settings.local.json` (just you, not committed). |
| `--mcp` | Also register the MCP server in `.mcp.json`. |
| `--no-hooks` / `--no-gitignore` | Skip that part. |

`agent-sync uninstall` removes the hooks, MCP entry and skill again (add
`--purge` to delete the coordination data too). Restart open Claude Code sessions
after installing so they pick up the hooks.

A tool installer (pipx, uv) is the smoothest option because it puts
`agent-sync` on `PATH` for every shell. If you install into a virtualenv
instead, `install` writes hook commands that call that environment's Python by
absolute path, so hooks keep working even when the venv isn't activated; the
skill's shell commands still need `agent-sync` on `PATH` (`doctor` checks both).

The optional live console needs one extra: `pip install "claude-agent-sync[tui]"`.

<details>
<summary>From a source checkout</summary>

```bash
pip install -e ".[dev]"                     # editable install with test tools
agent-sync install --target /path/to/repo
# or, without installing the package at all:
python scripts/install-local.py --write-settings
```
</details>

## Quickstart

```bash
agent-sync init                                   # create the database (optional; auto-runs)
agent-sync register --name frontend --role "React UI"
agent-sync create-task "Update login UI" --file src/login.tsx
agent-sync claim-task "Update login UI"
agent-sync lock src/login.tsx --reason "editing login page"
agent-sync status                                 # full view
agent-sync status --compact                       # terse Markdown for Claude's context
agent-sync send --to all --message "Login UI task started"
agent-sync decision "Use SQLite for coordination state"
agent-sync complete-task "Update login UI"
agent-sync unlock src/login.tsx
agent-sync gc                                      # drop expired locks, re-status agents
```

## Example: three agents

In real use each agent is a separate Claude Code window. To simulate them in one
shell, set `AGENT_SYNC_ID` per command (in Claude Code, identity is derived
automatically from the session).

```bash
# everyone registers
AGENT_SYNC_ID=frontend agent-sync register --name frontend --role "React UI"
AGENT_SYNC_ID=backend  agent-sync register --name backend  --role "API + DB"
AGENT_SYNC_ID=tests    agent-sync register --name tests    --role "pytest + e2e"

# backend claims a task and locks its files
AGENT_SYNC_ID=backend agent-sync create-task "Add /login endpoint" --file src/api/auth.py
AGENT_SYNC_ID=backend agent-sync claim-task  "Add /login endpoint"
AGENT_SYNC_ID=backend agent-sync lock src/api/auth.py --reason "writing /login"

# tests tries to edit the locked file -> the PreToolUse hook blocks it (exit 2)
printf '{"tool_name":"Edit","tool_input":{"file_path":"src/api/auth.py"}}' \
  | AGENT_SYNC_ID=tests agent-sync hook pre-tool-use
# [agent-sync] BLOCKED: src/api/auth.py is locked by backend ...

# backend announces the contract and finishes
AGENT_SYNC_ID=backend agent-sync send --to all --message "/login returns {token,user} in body"
AGENT_SYNC_ID=backend agent-sync complete-task "Add /login endpoint"
AGENT_SYNC_ID=backend agent-sync unlock src/api/auth.py
```

See [`examples/workflow.md`](examples/workflow.md) for the full narrative.

## Live console

Besides the agent sessions, a human can open a live, interactive view of the
whole coordination layer and steer it as it happens:

```bash
pip install "claude-agent-sync[tui]"   # one-time: the console needs this extra
agent-sync console
```

```text
agent-sync console — live coordination view. Type 'help', 'quit' to leave.
agents (2 active / 2 total):
  backend [active] API + DB
  tests   [active] pytest + e2e
locks (1):
  src/api/auth.py → backend — writing /login
------------------------------------------------------------
12:01:03 act  backend      Edit src/api/auth.py
12:01:04 msg  backend      →all: /login returns {token,user}
12:01:06 who  frontend     joined [active]
12:01:09 lock backend      released src/api/auth.py
operator> directive all "freeze feature work — hotfix on main"
directive -> 3 active agent(s)
operator> lock src/api/auth.py refactor incoming
locked src/api/auth.py (until 2026-06-14T13:01:00+00:00)
```

The feed tails new activity, inter-agent messages, presence changes, and lock
events; the `operator>` prompt lets you act as a first-class participant:

| Operator command | Effect |
| --- | --- |
| `send <to> <msg>` | Message an id/name/role/`all`. A **directed** message is pushed forcefully (the `Stop` hook makes that agent react before it can end its turn). |
| `directive <to> <msg>` | Like `send`, but `directive all` fans out a *directed* copy to every active agent, so each is forced to react this turn. |
| `lock <path> [reason]` | Lock a file — the `PreToolUse` hook blocks other agents' edits to it **immediately**, on their next attempt. The one truly real-time lever. |
| `unlock <path>` | Release a lock (the operator can break anyone's). |
| `task new\|done\|block` | Drive the task board (`task block <ref> :: <reason>`). |
| `decision <text>` | Record a shared decision. |
| `status` · `msgs` | Print a snapshot / recent messages. `help` lists everything. |

The console acts as a reserved `operator` identity: it registers as active so
its locks are enforced and its messages reach agents like any other, but it is
kept out of the "active agents" count so it never looks like a code-editing peer.
When you quit, the operator goes idle and its locks stop holding the repo.
Influence reaches a *running* agent at its next turn (messages) or on its next
edit (locks); there is no mid-tool-call interrupt — see [Limitations](#limitations).

## Commands

| Command | What it does |
| --- | --- |
| `agent-sync init` | Create the database and tables (auto-runs on any command). |
| `agent-sync register --name N [--role R]` | Register / update the current agent. |
| `agent-sync whoami [--json]` | Show your resolved agent id and how it was determined. |
| `agent-sync heartbeat` | Mark the current agent active now (use during long quiet stretches to avoid going stale). |
| `agent-sync status [--compact] [--json]` | Show agents, tasks, locks, messages, activity (`--json` for machine-readable state). |
| `agent-sync tasks [--json]` | List all tasks. |
| `agent-sync create-task "T" [--description D] [--file P ...] [--priority N] [--depends-on T ...]` | Create a task (optionally blocked on other tasks). |
| `agent-sync claim-task T [--lock] [--force]` | Claim a task by id or title (`--lock` locks its files; `--force` overrides unmet dependencies). |
| `agent-sync claim-next [--lock]` | Auto-claim the next available task (highest priority first; skips dependency-blocked tasks; reclaims tasks abandoned by crashed sessions). |
| `agent-sync complete-task T` | Mark a task done (reports any dependents it unblocks). |
| `agent-sync block-task T --reason R` | Mark a task blocked. |
| `agent-sync lock FILE [--reason R] [--ttl MIN] [--wait[=SEC]]` | Lock a file (default TTL 60 min; `--wait` blocks until free). |
| `agent-sync renew FILE \| --resource KEY \| --all [--ttl MIN]` | Extend locks you hold (edits renew them automatically). |
| `agent-sync lock --resource KEY [...]` | Lock an arbitrary named resource instead of a file path. |
| `agent-sync unlock FILE \| --resource KEY [--force]` | Release a lock (owner only, unless `--force`). |
| `agent-sync append FILE [--content T] [--wait[=SEC]] [--no-newline]` | Atomically append to a shared file under a lock (body from `--content` or stdin). |
| `agent-sync locks [--all] [--json]` | List live locks (`--all` includes expired). |
| `agent-sync send --to R --message M [--reply-to ID]` | Send to an id, name, role, or `all` (optionally threaded). |
| `agent-sync send --project P --to R --message M` | Send to agents in **another** project on this machine (only when the user asks). |
| `agent-sync projects [--all] [--json]` | List agents working in other projects (read-only). |
| `agent-sync progress [PERCENT] [--note T] [--clear]` | Report how far along your current work is. |
| `agent-sync inbox [--all] [--json]` | Show unread (or all) messages addressed to you. |
| `agent-sync read-message ID` | Show a message and mark it read. |
| `agent-sync ack ID` | Acknowledge a message so its sender knows it was handled. |
| `agent-sync decision "..."` | Record a shared decision. |
| `agent-sync log "message" [--type T] [--file P]` | Append an activity entry (message is positional; `--message` still accepted). |
| `agent-sync gc` | Re-status stale agents and drop expired locks (also runs automatically on `SessionStart`). |
| `agent-sync console [--interval S] [--name N]` | Live operator console: stream activity and steer agents (needs the `tui` extra). |
| `agent-sync install [--local] [--mcp] [--target DIR]` | Set a repo up: skill, hooks, `.gitignore`, optional MCP entry. |
| `agent-sync uninstall [--purge]` | Remove what `install` added (`--purge` also deletes the data). |
| `agent-sync doctor [--json]` | Check the setup and print fixes. |
| `agent-sync mcp [--root DIR]` | Run the MCP server over stdio. |
| `agent-sync hook {session-start,user-prompt-submit,pre-tool-use,post-tool-use,stop,subagent-stop,session-end}` | Hook entry points (read JSON from stdin). |

Run `agent-sync --help` or `agent-sync <command> --help` for details.

## Hook setup

`agent-sync install` writes these for you. To do it by hand, merge the `hooks`
block from [`examples/settings.json`](examples/settings.json) into your repo's
`.claude/settings.json`:

| Event | Matcher | Behaviour |
| --- | --- | --- |
| `SessionStart` | (all) | Garbage-collect stale agents/expired locks; register/heartbeat the agent; inject compact status into context. With `AGENT_SYNC_AUTO_CLAIM=1`, also hand a free agent its next task (`claim-next`). |
| `UserPromptSubmit` | (all) | Push any undelivered messages (directed + broadcast) into context for this turn. |
| `PreToolUse` | `Edit\|Write\|MultiEdit\|NotebookEdit\|Bash\|PowerShell` | **Block (exit 2)** if a file the call writes is locked by another active agent. Shell commands are parsed best-effort. Also stops a subagent's `agent-sync lock` (and similar) in Bash if it would act as the parent session, and prints the corrected command. |
| `PostToolUse` | same | Log the write, set the agent's current file, renew its lease on that file. |
| `Stop` | (all) | **Block turn-end** (`decision: block`) while a message addressed to *this* agent is still undelivered, so it reacts before stopping. |
| `SubagentStop` | (all) | Mark the finished subagent offline and release its locks (never the parent session's). |
| `SessionEnd` | (all) | Mark the agent offline, which frees its locks and tasks for others right away (rows are kept unless `AGENT_SYNC_AUTO_RELEASE_LOCKS=1`). Locks left by the session's subagents are released. |

If `agent-sync` isn't on `PATH`, use
[`examples/settings.skill-path.json`](examples/settings.skill-path.json), which
calls the bundled launcher: `python .claude/skills/agent-sync/scripts/agent-sync ...`.

### Subagents

Subagents of one Claude Code session share its session id. Hooks also receive an
`agent_id`, which agent-sync uses to treat each subagent as its own agent.

- Shell commands can't see the `agent_id`. If a subagent runs `agent-sync lock`,
  `unlock`, `renew`, `append`, `claim-task` or `claim-next` in Bash without its own
  id, the `PreToolUse` hook stops the command and prints it again with the right
  `AGENT_SYNC_ID`. The subagent then runs that version.
- A subagent's lock blocks its siblings and the parent session. A lock held by the
  parent does not block its own subagents.
- Subagents have to take locks themselves. Editing a file does not lock it.
- `SubagentStop` may not fire when a subagent is stopped early, for example with
  `TaskStop`. Its locks then stay until the session ends, the subagent goes stale,
  or the TTL expires. To free one by hand, run `agent-sync unlock FILE --force`.

If you set the repo up with an older version, run `agent-sync install` again to add
the `SubagentStop` hook.

**Opt-in behaviours.** Two flags are off by default; enable them by setting
environment variables where the hooks run (for example an `"env"` block in
`.claude/settings.json`):

- `AGENT_SYNC_AUTO_CLAIM=1` — `SessionStart` pulls the next task from the queue
  for any agent that isn't already working on one, so work distributes itself
  without a human dealing it out.
- `AGENT_SYNC_AUTO_RELEASE_LOCKS=1` — `SessionEnd` releases the agent's locks
  immediately instead of leaving them to expire.

**Tuning.** A couple of thresholds can be overridden via the environment:

- `AGENT_SYNC_ID` — act as a specific agent id; otherwise identity is
  auto-detected from the Claude Code session. `agent-sync whoami` shows the
  resolved id and its source. If you set it for a whole Claude Code session, all
  its subagents count as one agent. A subagent should use the id the hook prints
  (see [Subagents](#subagents)).
- `AGENT_SYNC_STALE_MINUTES` / `AGENT_SYNC_OFFLINE_MINUTES` — how long without a
  check-in before an agent is considered stale (default 15) / offline (default
  120). Lower them for short-lived sessions, raise them for long quiet ones.
- `AGENT_SYNC_ROOT` — force the coordination root directory (otherwise the repo
  root is auto-discovered).
- `AGENT_SYNC_LOCK_TTL_MINUTES` — default lock lifetime (60).
- `AGENT_SYNC_LOCK_AUTO_RENEW=0` — stop edits from renewing your lock leases.
- `AGENT_SYNC_GLOBAL=0` — turn off the cross-project registry (no other projects
  are shown and nothing is published). `AGENT_SYNC_HOME` moves it (default
  `~/.agent-sync`).

## MCP server

`agent-sync mcp` runs a Model Context Protocol server over stdio, built on the
standard library like the rest of the tool. It exposes `status`, `register`,
`list_tasks`, `create_task`, `claim_task`, `claim_next`, `complete_task`,
`block_task`, `lock` (with an optional bounded wait), `unlock`, `renew`,
`list_locks`, `send`, `inbox`, `read_message`, `ack`, `decision`, `progress`,
`list_projects` and `heartbeat`, plus `agent-sync://status` resources.

Register it with your client; the command is the same everywhere:

```jsonc
// Claude Code: .mcp.json (or `agent-sync install --mcp`)
// Cursor: .cursor/mcp.json  ·  Gemini CLI: .gemini/settings.json
{ "mcpServers": { "agent-sync": { "command": "agent-sync", "args": ["mcp"] } } }
```

```toml
# Codex CLI: ~/.codex/config.toml
[mcp_servers.agent-sync]
command = "agent-sync"
args = ["mcp"]
```

The server coordinates the repository it is started in. If your client starts
MCP servers somewhere else, add `"--root", "/path/to/repo"` to the args.

Each server process is one agent (`AGENT_SYNC_ID` or the Claude Code session id
when present), and it goes offline when the client disconnects. Only Claude Code
has hooks, so in other clients locks are respected because the tools tell the
model to, not because an edit gets blocked. Mixing clients in one repo works:
a lock taken from Cursor still blocks Claude Code's edits.

## Several projects on one machine

Run two agents in each of three repos and you get three separate coordination
databases: an agent only locks, claims and messages inside its own repo. On top
of that, each agent mirrors its presence (name, role, status, project) into a
small per-user registry, `~/.agent-sync/registry.sqlite`. So in `status`:

```text
- other projects (read-only; contact only if the user asks): shop-api (2 active), blog (2 active)
```

`agent-sync projects` lists those agents. When you want two projects to talk
("tell the shop-api agents the new schema is live"), the agent sends a message
into the other project:

```bash
agent-sync send --project shop-api --to backend --message "schema v3 is live"
```

It lands in `shop-api`'s own database and is pushed to its agents by their hooks,
with the sender shown as `frontend@web` and the message marked as coming from
another project. Such a message never blocks an agent's turn-end the way a
local directed message does. Nothing else crosses over: no locks, tasks or files. The skill tells agents to do this only on your request. Set
`AGENT_SYNC_GLOBAL=0` to switch the registry off.

## Data storage

All state lives in **`.claude/coordination/state.sqlite`** inside the target
repo, created automatically on first use. Tables:

- `agents` — id, name, role, session, cwd, status, current task, timestamps.
- `tasks` + `task_files` + `task_deps` — the task board, the files each task
  touches, and dependency edges between tasks.
- `locks` — one row per locked path or named resource, with owner, `kind` and
  `expires_at` (TTL).
- `messages` — sender, recipient (id/name/role/`all`), body, read/ack state,
  optional reply-to thread parent.
- `message_deliveries` — per-(message, agent) record of which messages have been
  pushed into which agent's context (so a broadcast reaches each agent once).
- `decisions` — recorded decisions.
- `activity` — an append-only audit log of edits and events.

Outside the repo there is one more file, the cross-project presence registry
(`~/.agent-sync/registry.sqlite`, see [above](#several-projects-on-one-machine)).

SQLite runs in WAL mode with a busy timeout, and every write uses a short
`BEGIN IMMEDIATE` transaction, so several Claude Code processes can hit the same
database concurrently. `agent-sync install` adds `.claude/coordination/` to
your `.gitignore`.

## Safety model

- **Local-only.** No network calls, no telemetry, no external service. State is a
  file in your repo.
- **Fail open, except for locks.** Hooks tolerate malformed/empty input and never
  crash your session — the *one* deliberate exception is `PreToolUse`, which fails
  **closed** (exit 2) on a genuine lock conflict, which is exactly when you want
  the edit blocked.
- **TTLs prevent deadlock.** Locks expire (60 min default) and locks held by
  stale/offline agents are ignored, so a crashed session can't wedge the repo.
- **Owner-only unlock.** Releasing someone else's lock requires `--force` (the
  operator console always uses force — the human is in charge).
- **Untrusted text stays data.** State injected into an agent's LLM context is
  wrapped in an `<agent-sync-state trust="untrusted">` frame; the live console
  additionally strips control/ANSI bytes from agent-authored values before
  printing them, so a hostile name or message can't hijack your terminal.
- **No secrets.** Tasks, messages, and decisions are plaintext shared state — do
  not put tokens, passwords, or keys in them. See [SECURITY.md](SECURITY.md).

## Limitations

- Coordination is **advisory**. The `PreToolUse` hook enforces locks for the
  file-editing tools and recognises common shell writes, but it can't see
  through variables, globs, `cd` into another directory mid-command, or a script
  that writes files itself (`python gen.py`). Locks are a cooperation tool, not
  OS-level file locking.
- In MCP clients other than Claude Code nothing intercepts edits, so locks
  depend on the model following the tool instructions.
- When a subagent calls agent-sync through PowerShell, a script, or MCP, the call
  acts as the parent session. A lock taken that way does not protect the file from
  other subagents of the same session.
- The MCP server keeps the session id it started with. After `/clear` in Claude
  Code, hooks see a new session id, so an MCP-held lock would then belong to
  "someone else". Use the skill/CLI in Claude Code, or set `AGENT_SYNC_ID`.
- Identity is auto-detected per Claude Code session: it's `AGENT_SYNC_ID` if set,
  else a hash of the session id (from a hook payload or the
  `CLAUDE_CODE_SESSION_ID` env var Claude Code exports into every shell), else a
  per-repo local id. Because hooks and the skill both key off the same session
  id, they resolve to the same agent — so you never get blocked from editing a
  file *you* locked. Outside Claude Code with none of those set, all sessions in
  a repo share the local id and look like one agent. Inside a
  subagent, hooks also use its `agent_id`; see [Subagents](#subagents).
- One machine. Projects on the same machine can see and message each other;
  there is no cross-machine coordination.
- Messaging is **pushed** by the `UserPromptSubmit`/`Stop` hooks (so a message
  lands in another agent's context at its next prompt or turn-end), but it is not
  a real-time bus: there's no mid-tool-call interrupt, and locks/tasks/presence
  are still observed by polling `status`. Without the hooks installed (e.g. a bare
  CLI agent), messaging falls back to a polled `inbox`.

## Roadmap

- [x] An MCP server exposing the same state as tools/resources — [`agent-sync mcp`](#mcp-server).
- [x] Richer presence (per-agent current file, progress %).
- [x] Auto-release of locks on `SessionEnd` (agents go offline; optional row cleanup).
- [x] A live console for watching and steering agents — [`agent-sync console`](#live-console).
- [x] Lock leases with renewal and configurable policies.
- [x] Awareness of agents in other projects on the same machine.
- [ ] Hook adapters for other agents that grow a hook API (today they use MCP).
- [ ] Cross-machine coordination (shared database over the network).

## Comparison

| Approach | Shared live state? | Blocks conflicting edits? | Setup | Best for |
| --- | --- | --- | --- | --- |
| **Plain `CLAUDE.md`** | No (static text) | No | Trivial | Conventions, not coordination |
| **Human relays chat** | In your head | No | None | 2 windows, low traffic |
| **Git worktrees** | No (isolated trees) | Avoids conflicts by isolation | Medium | Big independent features |
| **agent-sync** | Yes (SQLite) | Yes (PreToolUse hook) | One install | Several agents, one repo |
| **agent-sync via MCP** | Yes (SQLite) | Cooperative (tool instructions) | MCP config | Cursor, Codex, Gemini and other MCP clients |

`agent-sync` composes with git worktrees: use worktrees to isolate big
features and `agent-sync` to lock the shared/generated files they still touch.

## FAQ

**Do I need a server or database engine?** No. It's a single SQLite file managed
by Python's stdlib `sqlite3`. Nothing to run.

**What if two agents start at the same time?** Writes use `BEGIN IMMEDIATE` and a
busy timeout, so they serialize. Claiming a task or lock is atomic; the loser
gets a clear conflict error.

**A session crashed and left a lock.** Locks expire after their TTL, and locks
owned by stale/offline agents are ignored immediately. Run `agent-sync gc` to
clean up now.

**Does this work with agents other than Claude Code?** Yes. Point any MCP client
at `agent-sync mcp` (see [MCP server](#mcp-server)), or call the CLI from any
shell. The hooks that hard-block edits are Claude Code-specific; everything else
is shared, so a Cursor agent and a Claude Code agent coordinate through the same
database.

**Something isn't working.** Run `agent-sync doctor`. It checks the database,
your identity, that every hook is configured and can actually start, that the
hook matcher covers shell tools, and that the skill is current.

**Will the hook block my own edits?** No — you can always edit files *you* have
locked. It only blocks edits to files locked by *other active* agents.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, running tests, coding
conventions, and how to add commands and hooks. Security policy:
[SECURITY.md](SECURITY.md). Changes are tracked in [CHANGELOG.md](CHANGELOG.md).

## Maintainer

Built and maintained by [@denfry](https://github.com/denfry). Issues and pull
requests welcome — start with [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE).
