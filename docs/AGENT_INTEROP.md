# Agent interoperability

agent-sync coordinates **any** agent that can run a command. What differs between
platforms is not whether coordination works, but how much of it happens *without
the model remembering to do it* — and that difference is worth being honest
about, because a lock that depends on an agent's good intentions is a different
product from one that blocks the edit.

Install with `agent-sync install --target auto`, then verify with
`agent-sync doctor`.

---

## Capability levels

| Level | Platform | What is automatic | What is enforced |
|---|---|---|---|
| **4** | Claude Code | Board injected at session start, messages pushed on every prompt, presence tracked across the session lifecycle | **Edits to locked files are blocked** (PreToolUse, exit 2) |
| **3** | Any MCP client (Codex CLI, OpenCode, Claude Code, others) | Coordination appears in the model's tool list with typed schemas | Nothing hard-blocks, but a tool result is far harder to ignore than a line of instructions |
| **2** | Codex CLI, OpenCode | `AGENTS.md` is read every session, so the rules are always in context | Advisory |
| **1** | Any shell agent, or a human | Nothing | Advisory |

The honest summary: **only Claude Code can stop an edit.** Everywhere else,
agent-sync gives the model the information and the vocabulary to avoid a
collision, and the model has to use it. Levels 2 and 3 are real coordination —
agents genuinely see each other, claim distinct work and exchange messages — but
if you need a wrong edit to be *impossible*, that is level 4 only.

Even at level 4 the enforcement is bounded: the hook covers *tool-driven* edits.
An agent that shells out with `bash -c 'echo x >> src/app.py'` bypasses it. See
[SECURITY_MODEL.md](SECURITY_MODEL.md).

---

## Claude Code (level 4)

```bash
agent-sync install --target claude --write
agent-sync doctor
```

This merges six hooks into `.claude/settings.json` (existing hooks are kept, and
the file is backed up first):

| Hook | Matcher | What it does |
|---|---|---|
| `SessionStart` | — | Registers the agent, runs `gc`, injects the board |
| `UserPromptSubmit` | — | Pushes undelivered messages into context |
| `PreToolUse` | `Edit\|Write\|MultiEdit\|NotebookEdit` | **Blocks** an edit to a file another agent holds (exit 2) |
| `PostToolUse` | same | Logs the edit to the activity feed |
| `Stop` | — | Interrupts if a directed message arrived while working |
| `SessionEnd` | — | Marks the agent idle |

The skill in `skills/agent-sync/` teaches the model *when* to use the commands —
the hooks handle presence and enforcement, the skill handles judgement.

Two things about `SessionEnd` worth knowing, because they shape the whole
ownership model: Claude Code fires it on `/clear` and on context compaction, not
only on exit. So it marks the agent `idle`, never `offline`, and ownership
deliberately survives `idle` (see [INVARIANTS.md](INVARIANTS.md), I-7). Set
`AGENT_SYNC_AUTO_RELEASE_LOCKS=1` only if your sessions are short and single-task.

---

## MCP — any MCP client (level 3)

```bash
agent-sync mcp    # JSON-RPC over this process's stdin/stdout
```

Seventeen tools, each a thin wrapper over the same domain layer the CLI uses —
`agent_status`, `agent_register`, `task_list`, `task_create`, `task_next`,
`task_claim`, `task_complete`, `task_release`, `lock_acquire`, `lock_release`,
`lock_list`, `message_send`, `message_list`, `message_ack`, `decision_record`,
`risk_check`, `doctor`.

Why bother, when the CLI already works everywhere: "can run a command" is not the
same as "will run the right command at the moment it matters". A tool call is a
first-class action with a typed schema and a result the model must read, which is
exactly the failure mode agent-sync exists to fix.

**Claude Code**

```bash
claude mcp add agent-sync -- agent-sync mcp
```

**Codex CLI** — in `~/.codex/config.toml`:

```toml
[mcp_servers.agent-sync]
command = "agent-sync"
args = ["mcp"]
```

**OpenCode** — in `opencode.json`:

```json
{
  "mcp": {
    "agent-sync": { "type": "local", "command": ["agent-sync", "mcp"] }
  }
}
```

**Anything else.** Newline-delimited JSON-RPC 2.0 on stdin/stdout. Protocol
versions `2025-06-18` (default), `2025-03-26`, `2024-11-05`. No socket, no port,
no credentials, no network. Handshake:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"agent_status","arguments":{}}}
```

A lock conflict comes back as an `isError` **tool result**, not a JSON-RPC error:
it is an answer the model should act on, not a broken tool.

---

## Codex CLI and OpenCode (level 2)

```bash
agent-sync install --target codex     # or --target opencode
```

Both read `AGENTS.md` automatically, so the block agent-sync adds there is in
context every session. It is delimited by `<!-- agent-sync:begin -->` /
`:end` markers, so re-running the installer updates only that region and leaves
everything you wrote alone.

Neither platform exposes a third-party pre-edit hook, so a lock cannot hard-block
an edit. What still works, and it is most of the value:

- agents see each other, and who holds what;
- `claim-next` hands out distinct work, so they do not choose overlapping tasks;
- `agent-sync append` is genuinely serialized, because agent-sync performs that
  write itself;
- `agent-sync risk <file>` exits 2 when a file is hard-blocked, so a shell agent
  can branch on it without parsing anything;
- messages and decisions reach everyone.

Pairing level 2 with MCP (level 3) is the recommended setup for these platforms:
`AGENTS.md` for the discipline, MCP for the tool surface.

---

## Any shell agent, or a human (level 1)

```bash
agent-sync install --target generic
```

The full CLI, nothing automatic. The loop, in the order it matters:

```bash
agent-sync register --name reviewer --role "code review"
agent-sync status --compact                       # who else is here
agent-sync claim-next --lock --avoid-conflicts    # take the safest work available
agent-sync risk src/auth.py                       # exit 2 = do not edit
agent-sync lock src/auth.py --wait=60             # or wait for it
# ... edit ...
agent-sync unlock src/auth.py
agent-sync send --to all --message "auth response shape changed"
agent-sync complete-task <id>
```

For a long-running loop, sync deltas instead of re-reading the board:

```bash
agent-sync status --changes-since "$CURSOR" --json
```

---

## Mixed fleets

Every platform shares one `state.sqlite` per repository, so a Claude Code session,
a Codex session and a shell script coordinate with each other with no bridge and
no configuration. Two consequences worth planning around:

**Enforcement is per-agent, not per-repo.** A Claude Code session cannot edit a
file the Codex session holds — the hook blocks it. The Codex session *can* edit a
file the Claude session holds, because nothing on that side blocks it. Give the
level-4 agents the contested files.

**Versions can differ.** Schema evolution is additive, so an older client and a
newer one share a database safely; a database written by a *newer* client is
refused outright rather than half-migrated. See [PROTOCOL.md](PROTOCOL.md).

---

## Git worktrees

The recommended layout for parallel work is one worktree per agent. agent-sync
handles it specifically:

- **One database per repository, not per worktree.** All worktrees resolve to the
  main worktree's `state.sqlite`, so agents on different branches see each other.
- **Lock keys are namespaced per checkout.** A lock taken in a linked worktree is
  stored as `@<worktree>/<path>`, because the same relative path in two worktrees
  is two different files on disk — locking one must not block the other.
- **Cross-worktree overlap is advice, not enforcement.** `agent-sync risk` reports
  the same path held in another checkout as a `medium` signal: safe on disk, a
  merge conflict later.

Getting this wrong was a real lock-bypass bug; see
[ARCHITECTURE_AUDIT.md](ARCHITECTURE_AUDIT.md), P0-2.

---

## Environment variables

| Variable | Purpose |
|---|---|
| `AGENT_SYNC_ID` | Force the agent identity. Highest precedence — use it in scripts and CI. |
| `AGENT_SYNC_ROOT` | Force the coordination root. Mainly for tests; `doctor` warns when it is set. |
| `AGENT_SYNC_STALE_MINUTES` | How long before an agent is presumed crashed (default 15). |
| `AGENT_SYNC_OFFLINE_MINUTES` | How long before it is considered gone (default 120). |
| `AGENT_SYNC_BUSY_TIMEOUT_MS` | SQLite busy timeout. |
| `AGENT_SYNC_CASE_SENSITIVE` | Override filesystem case folding for lock keys. |
| `AGENT_SYNC_AUTO_CLAIM` | Claim a task automatically at session start. |
| `AGENT_SYNC_AUTO_RELEASE_LOCKS` | Release locks on `SessionEnd`. Off by default, and see the warning above. |
| `AGENT_SYNC_IMPACT_CMD` | External impact provider for `risk --impact`. |

`agent-sync doctor` prints the ones that are set.
