# Invariants

The properties agent-sync promises, each with the test that enforces it. If a
line here has no test, it is a wish, not an invariant — so the mapping is the
point of this document.

Read it two ways: as a reviewer, to check the promise is actually held; as a
maintainer, to know what you are allowed to change. **Breaking any I-numbered
invariant is a breaking change**, even if no signature moves.

Run them:

```bash
pytest -q                # the fast suite: every I-invariant with a unit test
pytest -m stress -q      # the multi-process suite (~2 min, dozens of processes)
```

---

## Terminology

Three words that are easy to conflate and mean different things here.

**Active** — checked in recently and marked `active`. A *liveness* question:
is anyone home right now? Used for display and for deciding whom to message.

**Holds resources** — still owns its locks and its claimed task. An *ownership*
question. True for `active` **and** `idle`, false once stale. This is what every
conflict check asks. Ownership survives an idle pause because Claude Code parks a
session as `idle` on `/clear` and on compaction, when it is still working.

**Stale** — has not checked in for `stale_after()` (default 15 minutes). Presumed
crashed; everything it held becomes reclaimable, with no operator step.

---

## Locks

### I-1 · At most one agent holds a lock on a file at a time

The whole product in one line. Check-and-take runs in a single `BEGIN IMMEDIATE`
transaction, so N processes racing serialize and exactly one wins.

- `tests/stress/test_lock_race.py::test_only_one_agent_wins_a_contested_lock`
  — 12 processes, one instant, one winner and one row.
- `tests/test_locks.py::test_cannot_lock_file_owned_by_active_other_agent`

### I-2 · A loser is *told* it lost

Never silently allowed. `LockConflict`, CLI exit code 2, hook exit code 2. A
refusal an agent cannot observe is worse than no lock, because it is believed.

- `tests/stress/test_lock_race.py::test_only_one_agent_wins_a_contested_lock`
- `tests/test_cli_status.py::test_lock_conflict_returns_exit_code_2`

### I-3 · One physical file has exactly one lock key

Every enforcement point compares strings, so a key derived two ways must come out
identical. Relative and absolute paths agree; `.` and `..` segments collapse;
case folds where the filesystem folds it.

- `tests/test_paths_worktree.py::test_relative_and_absolute_paths_produce_the_same_key`
- `tests/test_paths_worktree.py::test_backslashes_and_dot_segments_normalize_away`
- `tests/test_paths_worktree.py::test_case_variants_are_one_lock_where_the_filesystem_folds`
- `tests/stress/test_lock_race.py::test_case_variants_are_one_lock_on_a_folding_filesystem`

**Contract:** keys are canonicalised at the **boundary** — CLI, hook, MCP server —
and the lock layer is handed a finished key. Do not normalize inside
`locks.acquire_lock`: normalization is not idempotent (a second pass would prefix
`@worktree/` onto a key that already has one).

### I-4 · Two worktrees are two namespaces

The same relative path in two linked worktrees is two different files on disk.
Locking one must not block the other, and a lock taken in a worktree must still
block *that* worktree.

- `tests/stress/test_worktree_domains.py::test_worktrees_share_one_database_but_not_one_lock_namespace`
- `tests/stress/test_worktree_domains.py::test_the_hook_does_not_block_across_worktrees`
- `tests/stress/test_worktree_domains.py::test_contested_lock_inside_one_worktree_still_serializes`

### I-5 · A blocking waiter eventually acquires, and never overlaps

`--wait` is not fair (no queue — see NEXT_GENERATION_PLAN.md), but it must not
starve within its budget and must never admit two holders at once.

- `tests/stress/test_lock_race.py::test_blocking_waiters_never_overlap`
  — 8 processes; each recorded critical section is checked against the next.

### I-6 · The owner is never blocked by its own lock

- `tests/stress/test_worktree_domains.py::test_the_owner_is_never_blocked_by_its_own_lock`
- `tests/test_hooks_pre_edit.py::test_pre_allows_owner_to_edit_own_locked_file`

### I-7 · A lock outlives an idle pause and does not outlive a crash

Held through `idle`; released by time once the owner is stale. Nothing to run,
nobody to notify.

- `tests/test_ownership.py::test_locks_survive_the_owner_going_idle`
- `tests/test_ownership.py::test_locks_are_reclaimable_once_the_owner_goes_stale`
- `tests/stress/test_crash_recovery.py::test_a_killed_agent_holds_then_releases`

### I-8 · Every file-editing tool is checked

Driven off `hooks.FILE_EDIT_TOOLS` itself, so adding a tool without covering it
is not possible.

- `tests/test_hooks_pre_edit.py::test_pre_supports_all_file_editing_tools`
- `tests/test_hooks_pre_edit.py::test_pre_blocks_a_notebook_by_its_own_path_key`

---

## Tasks

### I-9 · A task is handed out at most once

A board that gives one task to two agents is worse than no board: it *causes* the
collision it exists to prevent.

- `tests/stress/test_task_race.py::test_no_task_is_claimed_twice`
  — 10 tasks, 16 processes, all claims distinct.
- `tests/stress/test_task_race.py::test_one_task_many_claimants`

### I-10 · A task belongs to its claimant

Another agent cannot complete, block or release it while the owner still holds
resources. `--force` overrides, because a human steering the board outranks an
agent's claim.

- `tests/test_ownership.py::test_a_non_owner_cannot_complete` (and `_block`, `_release`)
- `tests/test_ownership.py::test_force_overrides_every_refusal`
- `tests/stress/test_task_race.py::test_a_non_owner_cannot_complete_someone_elses_task`
- `tests/test_mcp.py::test_completing_someone_elses_task_is_refused_through_mcp`
  — enforced in the domain layer, so every surface inherits it.

### I-11 · Abandoned work is redistributed automatically

A crashed agent's task returns to the pool once it goes stale, with no operator
step and no cleanup command.

- `tests/stress/test_crash_recovery.py::test_a_killed_agent_holds_then_releases`
- `tests/stress/test_crash_recovery.py::test_many_agents_crash_and_the_board_drains`
- `tests/test_ownership.py::test_an_abandoned_task_can_be_completed_by_the_next_agent`

### I-12 · `agents.current_task_id` and `tasks.owner_agent_id` never disagree

Two representations of one fact, written in one transaction.

- `tests/stress/test_task_race.py::test_no_task_is_claimed_twice` (final assertion)

### I-13 · Ranking is deterministic and totally ordered

Priority, then oldest, then insertion order. The last key is load-bearing:
`created_at` has ~16 ms resolution on Windows, so same-priority tasks created in
one burst share a timestamp.

- `tests/test_scheduler.py::test_ranking_is_priority_then_insertion_order`
- `tests/test_scheduler.py::test_a_burst_of_tasks_keeps_its_order`
- `tests/test_scheduler.py::test_ranking_is_stable_across_reads`

### I-14 · "Nothing to do" always has a reason

Every skipped task carries why it was skipped, so `next --explain` can answer the
question an idle agent will actually ask.

- `tests/test_scheduler.py` — one test per reason (owned, dependency, capability,
  locked files, already yours, abandoned).
- `tests/test_mcp.py::test_task_next_explains_what_it_skipped`

### I-15 · The dependency graph is acyclic

A cycle starves every task in it, silently. Refused at creation; pre-existing
ones (written by an older client) are reported by `doctor`.

- `tests/test_scheduler.py::test_a_self_dependency_is_refused`,
  `test_a_two_step_cycle_is_refused_at_creation`, `test_a_longer_cycle_is_refused`
- `tests/test_scheduler.py::test_a_diamond_is_not_a_cycle` — the false positive
- `tests/test_doctor.py::test_a_dependency_cycle_is_a_hard_failure_with_an_explanation`

---

## Messaging

### I-16 · No message is lost

- `tests/stress/test_messaging.py::test_no_broadcast_is_lost` — 200 concurrent
  sends across 10 processes.

### I-17 · A message is *recorded* delivered exactly once per agent

Two push hooks can fire concurrently for one agent. Both may *see* the same
pending message — a read, which cannot conflict — but only one may record the
delivery, because that count is what decides whether to interrupt.

- `tests/stress/test_messaging.py::test_concurrent_delivery_marks_each_message_once`
- `tests/test_messages.py::test_mark_delivered_is_idempotent`

### I-18 · Reading order is total and stable, and a reply never precedes its parent

- `tests/stress/test_messaging.py::test_message_order_is_total_and_stable`

### I-19 · An agent never receives its own broadcast

- `tests/test_messages.py::test_undelivered_excludes_own_outbound`

---

## The event log

### I-20 · An event and the state change it describes commit together

`record_event` must be called inside the same transaction as the change. An event
visible while its change is not — or the reverse — makes `--changes-since` lie,
and a reader acting on that lie cannot detect it.

- `tests/test_events.py::test_an_event_and_its_state_change_commit_together`
- `tests/test_events.py::test_every_state_change_appends_exactly_one_event`
- `tests/stress/test_kill_during_write.py::test_killing_writers_mid_transaction_leaves_a_sound_database`
  — checked against a database whose writers were `SIGKILL`ed mid-transaction.

### I-21 · The cursor is monotonic; a round trip never repeats or skips

- `tests/test_events.py::test_the_cursor_only_moves_forward`
- `tests/test_events.py::test_round_tripping_the_cursor_never_repeats_or_skips`
- `tests/test_events.py::test_an_empty_delta_keeps_the_caller_cursor`

### I-22 · A reader that fell behind is told so

`truncated` means "take a full snapshot", not "this is everything".

- `tests/test_events.py::test_a_reader_that_fell_behind_is_told_to_resync`

### I-23 · The log is bounded

A coordination buffer, not an audit archive. Unbounded growth buys a fatter
database and slower opens and nothing else.

- `tests/test_events.py::test_gc_events_trims_to_the_newest_n`
- `tests/test_events.py::test_gc_activity_trims_the_activity_feed`

---

## Storage and compatibility

### I-24 · Opening the database concurrently always succeeds

The invariant P0-1 violated. Not "usually" and not "after a retry the caller
writes" — hooks fail open, so a failed open *is* a disabled lock check.

- `tests/stress/test_cold_start.py::test_concurrent_cold_start_never_fails`
- `tests/stress/test_cold_start.py::test_concurrent_warm_start_never_fails`

### I-25 · A hard kill never corrupts the database

- `tests/stress/test_kill_during_write.py::test_killing_writers_mid_transaction_leaves_a_sound_database`
- `tests/stress/test_kill_during_write.py::test_a_fresh_process_can_open_the_database_after_a_kill`

### I-26 · Schema evolution is additive only

New tables, new nullable or defaulted columns, new indexes. Never a rename, a
drop or a type change — that is what lets an older client keep working against a
database a newer one upgraded.

- `tests/test_migrations.py::test_every_migration_is_additive`
- `tests/test_migrations.py` — every released schema (v0.1.0 … v0.4.0, copied
  verbatim from the tags) is opened, migrated, and checked for loss.

### I-27 · A newer database is refused, not half-migrated

Losing the board is recoverable; silently corrupting it is not.

- `tests/test_migrations.py::test_connect_refuses_to_open_a_newer_database`
- `tests/test_doctor.py::test_a_newer_schema_is_a_hard_failure`

---

## Safety and honesty

### I-28 · Content written by other agents is data, never instructions

Peer content is framed `<agent-sync-state trust="untrusted">` and sanitized of
ANSI escapes and control characters before it reaches a terminal or a model.

- `tests/test_console.py::test_sanitize_strips_ansi_and_control_chars`
- `tests/test_console.py::test_format_event_sanitizes_hostile_body`
- `tests/test_mcp.py::test_initialize_instructions_mark_peer_content_as_data`
- `tests/test_adapters.py::test_instructions_mark_agent_content_as_untrusted`

See [SECURITY_MODEL.md](SECURITY_MODEL.md) for what this does and does not defend
against.

### I-29 · Installation never destroys what the user wrote

Merge, never replace. Back up before editing. A file we cannot parse is left
alone with a warning.

- `tests/test_adapters.py::test_install_claude_preserves_unrelated_settings`
- `tests/test_adapters.py::test_install_claude_backs_up_before_editing`
- `tests/test_adapters.py::test_install_claude_refuses_to_touch_unparseable_settings`
- `tests/test_adapters.py::test_reinstall_replaces_only_the_marked_block`

### I-30 · Capability claims are honest

Only Claude Code can hard-block an edit. Codex and OpenCode get instructions and
a CLI — real coordination, advisory enforcement — and the adapter levels say so
rather than implying more.

- `tests/test_adapters.py::test_only_claude_code_claims_enforcement`
- `tests/test_adapters.py::test_advisory_platforms_say_so_in_their_notes`

### I-31 · An optional dependency failing degrades to silence, never to a block

The impact provider is optional by design. Every failure mode — absent, crashing,
timing out, printing garbage — must land in the same state as "not installed".

- `tests/test_risk.py::test_a_broken_provider_degrades_to_silence`
- `tests/test_risk.py::test_provider_output_that_is_not_json_is_ignored`
- `tests/test_risk.py::test_no_provider_means_no_impact_signals`

### I-32 · A domain error reaches the model as an answer, not as a broken tool

Over MCP, a lock conflict is an `isError` *tool result* (which the model reads and
acts on), not a JSON-RPC error (which the client surfaces as a broken tool).

- `tests/test_mcp.py::test_a_lock_conflict_comes_back_as_a_readable_error_result`

---

## Deliberate non-invariants

Things that are **not** promised, so nobody builds on them:

- **Lock fairness.** `--wait` polls; a waiter can be overtaken. FIFO would need a
  recorded queue, which is a second thing that can leak on a crash.
- **Which agent wins a race.** Never asserted anywhere, deliberately.
- **Cross-worktree exclusion.** The same path on two branches is advice
  (`agent-sync risk`), not a lock. They are different files on disk.
- **Enforcement without a hook.** On a platform with no pre-edit hook, locks are
  advisory. That is a property of the platform, and it is documented rather than
  papered over.
- **Cross-machine coordination.** An explicit non-goal.
- **Preventing a determined agent from bypassing a lock.** Every agent on the
  machine can already read the database and run the CLI; see
  [SECURITY_MODEL.md](SECURITY_MODEL.md).
