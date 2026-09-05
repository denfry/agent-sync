# Protocol and compatibility

agent-sync is installed **per machine**, not per repository, so two agents working
in one repo can easily be running two different versions — a `pipx`-installed
0.4.0 in one terminal and a `pip install -e .` checkout in another. Everything in
this document exists so that situation is boring rather than dangerous.

Two version numbers, answering different questions:

| | Question | Where it lives | Current |
|---|---|---|---|
| **Schema version** | Does this database have the tables and columns I need? | SQLite `PRAGMA user_version` and the `meta` table | `2` |
| **Protocol version** | Does this JSON payload mean what I think it means? | `meta`, and every machine-readable payload | `1.1` |
| Package version | Which release is this? | `pyproject.toml`, `__version__` | see CHANGELOG |

`agent-sync doctor` prints all three.

---

## The compatibility rule

> **Schema evolution is additive only.**
> New tables, new nullable or defaulted columns, new indexes. Never a rename,
> never a drop, never a type change.

That single rule is what makes mixed versions safe, in both directions:

- **An older client against a newer database.** It never meets a column it cannot
  write (everything added is nullable or defaulted), and its own
  `CREATE TABLE IF NOT EXISTS` pass is a no-op. It simply does not see the new
  features.
- **A newer client against an older database.** It migrates in place on first
  open: the DDL pass is idempotent, and missing columns are added by
  `ALTER TABLE`.

The rule has real teeth. A `NOT NULL` column with no default cannot be added to a
table that already has rows, so a migration like that would fail on exactly the
databases that matter — the ones with data in them. `tests/test_migrations.py::test_every_migration_is_additive`
checks the migration list for that shape, and the rest of that file migrates from
**every released schema**, copied verbatim out of the v0.1.0 … v0.4.0 tags.

### When the rule must break

Then the schema version bumps, and `MIN_READABLE_SCHEMA` moves with it so an old
database is refused rather than silently misread. Nothing in agent-sync's history
has needed this yet.

---

## Refusing the future

A database stamped **newer** than this client understands is refused outright:

```
IncompatibleSchema: coordination database is at schema v3 but this agent-sync
only understands v2. Upgrade agent-sync (pip install -U claude-agent-sync) —
refusing to write to it.
```

This is the deliberate asymmetry. Upgrading a database is safe because the newer
client knows what the old shape means; *writing* to a newer database is not,
because the older client does not know what the new shape requires. Losing the
board is recoverable — it is regenerable local state. Silently corrupting it, so
that agents coordinate on a lie, is not.

`agent-sync doctor` reports the same condition as a hard `FAIL` before anything
tries to write.

---

## Protocol version 1.1

The protocol version covers the **machine-readable surfaces**: `--json` payloads,
the MCP tool results, and the event stream. It follows semver-ish rules:

- **Patch / minor** (1.1 → 1.2): fields added, new event types, new enum values.
  A consumer that reads only the fields it knows keeps working.
- **Major** (1.x → 2.0): a field removed, renamed, or given a different meaning.

The consumer contract that makes minor bumps safe:

1. **Ignore fields you do not recognise.** They will appear.
2. **Do not assume a key is present** in an event's `data` object.
3. **Check `protocol_version`** if you depend on a specific field; every payload
   carries it.
4. **Order by `seq`, never by a timestamp.** Timestamps have ~16 ms resolution on
   Windows and routinely tie.

### Stable payload fields

Everything below is covered by the protocol version. Full shapes:
[EVENTS.md](EVENTS.md) for the event stream.

**`status --json`**

```
protocol_version, schema_version, cursor, checkout
you { id, name, status, holds_resources, registered, current_task_id, capabilities }
active_agent_count
agents[] { id, name, role, status, holds_resources, checkout, current_task_id }
locks[]  { file_path, owner_agent_id, owner_name, reason, created_at,
           expires_at, kind, checkout, is_resource }
open_task_count
tasks[]  { id, title, description, status, owner_agent_id, priority,
           created_at, updated_at, completed_at, requires, blocked_reason,
           created_by, files[], depends_on[], blocked_by_deps }
unread
```

**`status --changes-since N --json`**

```
protocol_version, since, cursor, latest, truncated, count, unread, events[]
```

`cursor` is what you feed back next time — not `max(seq)`, and not `latest`.

**MCP tool results.** Every tool returns MCP's standard
`{content: [{type: "text", text: "<json>"}], structuredContent: {...}}`. Domain
errors (a lock conflict, an unclaimable task) come back as `isError: true` *tool
results*, not JSON-RPC errors, because they are answers the model must read and
act on rather than transport failures.

---

## Exit codes

The CLI's contract with scripts and hooks:

| Code | Raised by | Meaning |
|---|---|---|
| `0` | — | Success |
| `1` | `TaskConflict`, `NotFound` | The request was understood and refused, or the thing does not exist |
| `2` | `LockConflict`, `UsageError` | **Blocked.** A file is locked by another agent, or the command was malformed |
| `3` | `IncompatibleSchema` | The database was written by a newer client; nothing was touched |

`2` is the load-bearing one: it is the code Claude Code's PreToolUse hook uses to
*block* a tool call, so `agent-sync lock` and the hook agree on what "refused"
means with no translation layer in between. `agent-sync risk` also exits `2` when
its worst verdict is `blocked`, which makes it usable directly as a guard:

```bash
agent-sync risk src/auth.py && edit-the-file
```

A task-ownership refusal exits `1` rather than `2` on purpose: it is a decision
the agent should read and route around, not a hard stop on a tool call.

---

## Identity

An agent's id is resolved once per invocation, in this order:

1. `AGENT_SYNC_ID` — explicit, wins over everything. Use it in scripts and CI.
2. `CLAUDE_CODE_SESSION_ID`, then the legacy `CLAUDE_SESSION_ID` — one identity
   per Claude Code session, which is the natural unit.
3. `.claude/coordination/current-agent` — a generated per-repo id, persisted so a
   lone session keeps a stable identity across calls.

`agent-sync whoami` prints the id and which of the three it came from — worth
checking first when an agent seems to be talking to itself or holding nothing.

Ids are **not** stable across sessions by design. A new Claude Code session is a
new agent; its predecessor's locks are released by staleness, not inherited.

---

## MCP protocol versions

The MCP server speaks `2025-06-18` (default), `2025-03-26` and `2024-11-05`. It
echoes the client's requested version when it recognises it and answers with its
default otherwise. Transport is newline-delimited JSON-RPC over the process's own
stdin/stdout — no socket, no port. See [AGENT_INTEROP.md](AGENT_INTEROP.md).

---

## Changing the protocol: a checklist

1. Is the schema change **additive**? If not, stop and bump `SCHEMA_VERSION` and
   `MIN_READABLE_SCHEMA` together.
2. Add the column to `SCHEMA` **and** to `MIGRATIONS` — the first is for new
   databases, the second for existing ones. Neither one implies the other.
3. Nullable, or `NOT NULL` with a `DEFAULT`. There is no third option that works
   on a table with rows.
4. Adding a payload field or an event type: bump the protocol **minor**.
   Removing, renaming, or redefining one: bump the **major**, and add a refusal
   path.
5. Add the released schema to `tests/legacy_schemas/` at the next tag, so the
   migration tests keep covering what actually shipped.
6. Update [EVENTS.md](EVENTS.md) and this file in the same commit as the code.
