# Changelog

All notable changes to this project are documented here. This project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Entries below the
marker are generated automatically from [Conventional Commits](https://www.conventionalcommits.org/)
by [Python Semantic Release](https://python-semantic-release.readthedocs.io/) — do
not edit them by hand.

<!-- version list -->

## v0.5.1 (2026-12-10)

### Bug Fixes

- **doctor**: Recognise the skill installed by a Claude Code plugin
  ([#16](https://github.com/denfry/agent-sync/pull/16),
  [`e0555dc`](https://github.com/denfry/agent-sync/commit/e0555dc55984d3b7b8042a1f1c74e026fbf49853))


## v0.5.0 (2026-12-10)

### Bug Fixes

- Address review findings in shell parsing, MCP identity and cross-project trust
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **hooks**: Understand Git Bash drive paths on Windows; show presence in console
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **install**: Never run executables from the repo or follow symlinks out of it
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **install**: Pin hooks to the installing environment and write settings safely
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Apply a heredoc opener where its command line ends
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Close shell-parse bypasses and sanitize remote status
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Linear heredoc scan and fail-closed lexing of unclosed quotes
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Model comments inside PowerShell subexpressions; never narrow cd in the
  quotes-ignored reading ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Model PowerShell strings fully and add a quotes-ignored reading
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Read shell commands line by line too; parse PowerShell quoting
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Stop stripping heredoc bodies; handle ANSI-C quotes and comments
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **security**: Track quote state across lines and cd control flow in shell parsing
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

### Continuous Integration

- Bump actions/checkout from 6.0.3 to 7.0.1 ([#14](https://github.com/denfry/agent-sync/pull/14),
  [`2d76f9b`](https://github.com/denfry/agent-sync/commit/2d76f9b3057704a8be56592c393bb7d8f8f8f7f0))

- Bump actions/setup-python from 6.2.0 to 7.0.0
  ([#13](https://github.com/denfry/agent-sync/pull/13),
  [`8bb570e`](https://github.com/denfry/agent-sync/commit/8bb570e31d59b1c8624ade6325dd721f1f704ffe))

- Bump pypa/gh-action-pypi-publish from 1.14.0 to 1.14.1
  ([#12](https://github.com/denfry/agent-sync/pull/12),
  [`0c22f64`](https://github.com/denfry/agent-sync/commit/0c22f646830e79f2171aad9dd6916f44f6fcdec4))

- Bump python-semantic-release/publish-action from 10.5.3 to 10.6.1
  ([#10](https://github.com/denfry/agent-sync/pull/10),
  [`3305605`](https://github.com/denfry/agent-sync/commit/3305605da50e8fe8c8ee4df84a81b252658e0daf))

- Bump python-semantic-release/python-semantic-release
  ([#11](https://github.com/denfry/agent-sync/pull/11),
  [`d7ea8b5`](https://github.com/denfry/agent-sync/commit/d7ea8b5c5838ce9526609288c6fb18b190695ed8))

### Documentation

- Document install/doctor, MCP server, cross-project awareness, leases and presence
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

### Features

- Install/doctor, shell-aware locks, leases, MCP server and cross-project awareness
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- Shell-aware lock enforcement, lock leases, richer presence, cross-project registry
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **cli**: Built-in install, uninstall and doctor with bundled skill
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

- **mcp**: Stdio MCP server exposing coordination as tools
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))

### Performance Improvements

- **shell**: Lex the command prefix only on lines that contain <<
  ([#15](https://github.com/denfry/agent-sync/pull/15),
  [`5175d89`](https://github.com/denfry/agent-sync/commit/5175d89658ec63d83b749d58d8c9d01ceed45328))


## v0.4.0 (2026-06-16)

### Bug Fixes

- **paths**: Share one coordination DB across git worktrees
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

### Documentation

- Document new coordination primitives and protocols
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

### Features

- Coordination primitives — blocking locks, append, JSON, task DAG, worktree DB fix
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **cli**: Add append, whoami, JSON output, and wire all new flags
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **db**: Add migrations, task_deps, configurable staleness, identity source
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **hooks**: Garbage-collect stale state on SessionStart
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **locks**: Add blocking lock --wait and named resource locks
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **messages**: Add reply threading (--reply-to) and message ack
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))

- **tasks**: Add task dependencies (DAG) and auto-lock files on claim
  ([#5](https://github.com/denfry/agent-sync/pull/5),
  [`ac15631`](https://github.com/denfry/agent-sync/commit/ac15631b5e8a8aa1c71f1088228ad9aed6238421))


## v0.3.0 (2026-06-15)

### Documentation

- Add PyPI badge and update install instructions
  ([`bd34424`](https://github.com/denfry/agent-sync/commit/bd3442462cfcb8bbe19af34fc6e055f744dd3bdd))

- Remove emoji and tighten README opening for SEO
  ([`3e16323`](https://github.com/denfry/agent-sync/commit/3e16323563b2597004d7de61adb70ca59c46bec5))

### Features

- **hooks**: Auto-claim next task on SessionStart when AGENT_SYNC_AUTO_CLAIM is set
  ([`f8d9a4f`](https://github.com/denfry/agent-sync/commit/f8d9a4f3fa4449a03d3a5744c01c272e43252653))


## v0.2.1 (2026-06-15)

### Bug Fixes

- Publish initial release to PyPI
  ([`7ae656b`](https://github.com/denfry/agent-sync/commit/7ae656b82d663398e52c4bac493e3ec2636a17e4))


## v0.2.0 (2026-06-14)

### Continuous Integration

- Bump actions/checkout from 4.3.1 to 6.0.3 ([#2](https://github.com/denfry/agent-sync/pull/2),
  [`9f8ecb2`](https://github.com/denfry/agent-sync/commit/9f8ecb23015b564cfea13263ad8e3917339f0d39))

- Bump actions/setup-python from 5.6.0 to 6.2.0 ([#3](https://github.com/denfry/agent-sync/pull/3),
  [`269e7b6`](https://github.com/denfry/agent-sync/commit/269e7b6c66d05e6877f02f780fcf68508e4e09ca))

- Bump amannn/action-semantic-pull-request from 5.5.3 to 6.1.1
  ([#1](https://github.com/denfry/agent-sync/pull/1),
  [`0c6ef41`](https://github.com/denfry/agent-sync/commit/0c6ef41cfe7b8e722767202af1cd9c3f9a4a4bb9))

### Features

- **console**: Live operator console for watching and steering agents
  ([`74bdd4c`](https://github.com/denfry/agent-sync/commit/74bdd4cdac25e4c8f64fbb846589d8295b2e76e9))


## v0.1.2 (2026-06-14)

### Bug Fixes

- **render**: Frame coordination state as untrusted data to block cross-agent prompt injection
  ([`f8f9b46`](https://github.com/denfry/agent-sync/commit/f8f9b46c297edc25af5b8f5a81d841db7e432155))

### Continuous Integration

- Publish to PyPI via Trusted Publishing on release
  ([`f8e473a`](https://github.com/denfry/agent-sync/commit/f8e473a06a37b1150130997662717fb4c64ff071))

### Documentation

- **security**: Document trust/identity model and advisory lock enforcement
  ([`04820b8`](https://github.com/denfry/agent-sync/commit/04820b82414156fd49d51446a7db885013efdc35))


## v0.1.1 (2026-06-14)

### Bug Fixes

- Derive agent identity from session id alone, not cwd
  ([`97ff5d7`](https://github.com/denfry/agent-sync/commit/97ff5d73256bed7e40e2b6f71ddfef64ce75f919))

### Continuous Integration

- Pin GitHub Actions to commit SHAs
  ([`647a47b`](https://github.com/denfry/agent-sync/commit/647a47b76dc4ba374222a75751491f23b9f50990))


## v0.1.0 (2026-06-14)

- Initial public MVP.
- Stdlib-only `agent-sync` CLI backed by a per-repo SQLite database at
  `.claude/coordination/state.sqlite`.
- Agents, tasks (+ files), file locks with TTL, messages, decisions, and an
  activity log.
- Commands: `init`, `register`, `heartbeat`, `status` (`--compact`), `tasks`,
  `create-task`, `claim-task`, `complete-task`, `block-task`, `lock`, `unlock`,
  `locks`, `send`, `inbox`, `read-message`, `decision`, `log`, `gc`, and `hook`.
- Claude Code hooks: `session-start`, `pre-tool-use` (blocks conflicting edits
  with exit code 2), `post-tool-use`, `session-end`.
- `/agent-sync` skill with `SKILL.md`, a cross-platform launcher, and an
  installer.
- Examples (`settings.json`, `CLAUDE.md`, `workflow.md`), tests, and CI for
  Python 3.10–3.12.
