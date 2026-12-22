# Contributing to agent-sync

Thanks for your interest! This is a small, dependency-free project and we'd like
to keep it that way. The runtime uses **only the Python standard library**.

## Dev setup

Requires Python 3.10+.

```bash
git clone https://github.com/denfry/agent-sync
cd agent-sync
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"                               # editable install + pytest
```

The skill lives in two places: `skills/agent-sync/SKILL.md` (for plugin/skill
installs from the repo) and `src/agent_sync/skill/SKILL.md` (bundled in the
wheel for `agent-sync install`). Edit the first and copy it over; a test fails
if they differ.

You can also work without installing: a bare `pytest` works because
`pyproject.toml` sets `pythonpath = ["src"]`, and the scripts in `scripts/` add
`src/` to `sys.path` themselves.

## Running tests

```bash
pytest                 # full suite
pytest -q              # quiet
pytest -s              # show the benchmark comparison table
pytest tests/test_locks.py -k expired      # a subset
```

A quick end-to-end smoke check of the whole command flow:

```bash
python scripts/dev-smoke-test.py
```

Tests must:

- run against a temporary directory (use the `repo`/`conn` fixtures);
- never touch the real home directory or working tree;
- never require network access or Claude Code to be installed.

## Project layout

```text
src/agent_sync/
  paths.py      filesystem layout + repo discovery (no internal deps)
  errors.py     typed errors + their exit codes
  models.py     dataclasses + status constants
  db.py         connection, schema, time helpers, agent records, staleness
  locks.py      file locks with TTL and lease renewal
  tasks.py      task lifecycle
  messages.py   messages, decisions, activity log
  git_utils.py  best-effort git info (never raises)
  render.py     verbose + compact status renderers
  shellwrites.py best-effort write-target detection for shell commands
  clicalls.py   finds agent-sync calls a subagent makes without its own id
  registry.py   per-user cross-project presence registry + cross-project send
  hooks.py      Claude Code hook handlers
  installer.py  install / uninstall / doctor (bundles skill/SKILL.md)
  mcp_server.py stdio MCP server (JSON-RPC, stdlib only)
  cli.py        argparse parsing + command handlers (thin)
```

Keep the **DB layer separate from CLI parsing**: rules and persistence live in
`db.py` / `locks.py` / `tasks.py` / `messages.py`; `cli.py` only parses arguments
and prints. New behaviour should be unit-testable by calling a domain function
with a `conn`, without going through `argparse`.

## Coding conventions

- Standard library only for runtime code. Dev-only deps (pytest) go in the
  `dev` optional-dependencies group.
- Timestamps are UTC ISO-8601 strings via `db.now_iso()`; parse with
  `db.parse_iso()`.
- Every write goes through `with db.transaction(conn): ...`.
- Hooks **fail open** (return 0) on unexpected input — except a real lock
  conflict in `pre-tool-use`, which **fails closed** (returns 2).
- Type hints throughout; `from __future__ import annotations` at the top.
- Optional linting with `ruff` (config in `pyproject.toml`): `ruff check .`.

## How to add a command

1. Add a domain function in the appropriate module (e.g. `tasks.py`) that takes
   a `sqlite3.Connection` and returns a dataclass — put the logic and the test
   here.
2. Add a `cmd_<name>(args)` handler in `cli.py` that opens a connection, calls
   the domain function, prints a human-readable result, and returns an exit code.
3. Register a subparser for it in `build_parser()` and wire `set_defaults(func=...)`.
4. Add tests (domain-level in the module's test file, plus a CLI smoke test in
   `tests/test_cli_status.py` if useful).
5. Update the commands table in `README.md` and add a `CHANGELOG.md` entry.

## How to add a hook

1. Add a `hook_<event>(payload, *, conn=None, ...)` function in `hooks.py` that
   returns an exit code. Read identity from `payload`/env; tolerate empty input.
2. Register it in the `HANDLERS` dict so `agent-sync hook <event>` dispatches to
   it.
3. Add it to `installer.HOOK_EVENTS`, `examples/settings.json` and the legacy
   skill installer's `HOOK_EVENTS`.
4. Add tests in `tests/test_hooks_*.py`, passing the payload and a `conn`
   directly (no subprocess).

## Commit messages

This project uses [Conventional Commits](https://www.conventionalcommits.org/).
The commit type drives the next version bump, so it matters:

| Prefix | Example | Effect |
| --- | --- | --- |
| `fix:` | `fix: don't crash on an empty inbox` | patch release (`0.1.0` → `0.1.1`) |
| `perf:` | `perf: batch lock lookups` | patch release |
| `feat:` | `feat: add --json to status` | minor release (`0.1.0` → `0.2.0`) |
| `feat!:` / `BREAKING CHANGE:` in body | | minor while `< 1.0`, major afterwards |
| `docs:` `chore:` `refactor:` `test:` `ci:` `build:` `style:` | | no release |

PRs are **squash-merged**, so the **PR title** must be a valid Conventional
Commit — a CI check (`PR Title`) enforces this.

## Release process

Releases are **fully automated** — maintainers never bump the version or tag by
hand. When commits land on `main`, the `Release` workflow:

1. runs the full CI suite (ruff lint + tests on Python 3.10–3.12);
2. computes the next version from the Conventional Commits since the last tag;
3. updates the version in `pyproject.toml` and `src/agent_sync/__init__.py` and
   prepends a section to `CHANGELOG.md`;
4. commits the bump as `chore(release): vX.Y.Z [skip ci]`, tags `vX.Y.Z`, and
   publishes a GitHub Release with the built sdist/wheel attached.

If nothing since the last release warrants a bump (only `docs`/`chore`/etc.), no
release is made.

On a real release the package is also published to **PyPI** via
[Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC — no API
token or secret is stored). This needs a one-time setup on PyPI.

### PyPI Trusted Publisher (one-time)

At <https://pypi.org/manage/project/claude-agent-sync/settings/publishing/> (or
the "pending publisher" form before the project's first upload) add a GitHub
publisher with:

| Field | Value |
| --- | --- |
| Owner | `denfry` |
| Repository | `agent-sync` |
| Workflow name | `release.yml` |
| Environment | `pypi` |

No token goes into the repo. Then **enable publishing** by setting the
repository variable `PYPI_PUBLISH` to `true`
(`gh variable set PYPI_PUBLISH --body true`, or *Settings → Secrets and variables
→ Actions → Variables*). Until that variable is `true` the `Publish to PyPI` job
is skipped, so releases stay green — versioning, changelog, tag, and the GitHub
Release still happen on every qualifying commit.

## Reporting bugs / proposing features

Open an issue with a minimal reproduction (the `agent-sync` commands you ran and
what you expected). For security concerns, see [SECURITY.md](SECURITY.md).
