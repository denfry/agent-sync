"""``agent-sync install`` / ``uninstall`` / ``doctor``: set a repository up.

Everything needed ships inside the package, so a ``pip install`` is enough: the
skill (``SKILL.md``) is bundled as package data and the hook entries are
generated here. Installing is idempotent and *upgrades* earlier installs in
place: hook entries written by any previous agent-sync version are recognised by
their command and rewritten with the current matcher, never duplicated.

Hook commands use the ``agent-sync`` console script when it is on ``PATH``.
Otherwise they call this exact interpreter (``"<python>" -m agent_sync``), which
keeps hooks working from a virtualenv that Claude Code does not activate: a
hook that cannot start fails *open* and silently stops protecting anything, so
``doctor`` treats that as an error.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from . import __version__, db, paths, registry
from .errors import UsageError
from .hooks import HOOK_TOOL_MATCHER

# event -> (matcher, hook subcommand)
HOOK_EVENTS: dict[str, tuple[str, str]] = {
    "SessionStart": ("", "session-start"),
    "UserPromptSubmit": ("", "user-prompt-submit"),
    "PreToolUse": (HOOK_TOOL_MATCHER, "pre-tool-use"),
    "PostToolUse": (HOOK_TOOL_MATCHER, "post-tool-use"),
    "Stop": ("", "stop"),
    "SubagentStop": ("", "subagent-stop"),
    "SessionEnd": ("", "session-end"),
}

GITIGNORE_LINE = ".claude/coordination/"
MCP_SERVER_NAME = "agent-sync"

# Recognises hook commands written by any agent-sync version or install method:
# `agent-sync hook x`, `python -m agent_sync hook x`, `.../scripts/agent-sync hook x`.
_OUR_HOOK = re.compile(r"agent[-_]sync[\"']?\s+hook\s+(?P<event>[a-z-]+)")


# --- command resolution ------------------------------------------------------
def _quote(path: str) -> str:
    return f'"{path}"' if any(c in path for c in ' ()&') else path


def find_on_path(name: str = "agent-sync", *, exclude: Path | None = None) -> str | None:
    """Locate *name* on ``PATH`` without ever matching the current directory.

    ``shutil.which`` on Windows also searches the cwd, so a repository could ship
    its own ``agent-sync.exe`` and have ``doctor`` execute it. Relative and
    empty ``PATH`` entries, the cwd and anything inside *exclude* (the repo being
    set up) are skipped.
    """
    cwd = Path.cwd().resolve()
    blocked = [cwd] + ([exclude.resolve()] if exclude is not None else [])
    exts = [""]
    if os.name == "nt":
        exts = [e.lower() for e in os.environ.get("PATHEXT", ".EXE;.BAT;.CMD").split(";") if e]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        try:
            directory = Path(entry).resolve()
        except OSError:
            continue
        if any(directory == b or b in directory.parents for b in blocked):
            continue
        for ext in exts:
            candidate = directory / f"{name}{ext}"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _safe_target(root: Path, path: Path) -> Path:
    """Return *path* if writing/deleting it cannot escape *root* via symlinks.

    Every component from *root* down to *path* must be a real directory/file
    (not a symlink or junction), so a hostile repository cannot redirect
    ``install``/``uninstall`` to files elsewhere on the machine.
    """
    root = root.resolve()
    try:
        relative = path.relative_to(root) if path.is_absolute() else path
    except ValueError:
        raise UsageError(f"refusing to touch {path}: outside {root}") from None
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink() or (os.name == "nt" and _is_junction(current)):
            raise UsageError(f"refusing to follow symlink {current}")
    return current


def _is_junction(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", None)  # Python 3.12+
    return bool(is_junction and is_junction(path))


def base_command() -> list[str]:
    """The argv prefix hooks and MCP should use to run agent-sync.

    The bare ``agent-sync`` name is used only when the copy on ``PATH`` belongs to
    this same environment. A version check is not enough: an older or
    differently built install with the same version string would silently serve
    the hooks. Fallback: this interpreter, by absolute path.
    """
    exe = find_on_path()
    if exe and _same_environment(exe):
        return ["agent-sync"]
    # Forward slashes work for every shell Claude Code may run hooks with.
    return [Path(sys.executable).as_posix(), "-m", "agent_sync"]


def _same_environment(exe: str) -> bool:
    try:
        exe_dir = Path(exe).resolve().parent
        return exe_dir in {
            Path(sys.executable).resolve().parent,
            (Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")).resolve(),
        }
    except OSError:
        return False


def _command_string(argv: list[str]) -> str:
    return " ".join(_quote(a) for a in argv)


def hook_command(subcommand: str, prefix: list[str] | None = None) -> str:
    return _command_string([*(prefix or base_command()), "hook", subcommand])


# --- skill -------------------------------------------------------------------
def bundled_skill_text() -> str:
    return resources.files("agent_sync").joinpath("skill", "SKILL.md").read_text(
        encoding="utf-8"
    )


def skill_path(root: Path) -> Path:
    return root / ".claude" / "skills" / "agent-sync" / "SKILL.md"


def install_skill(root: Path) -> Path:
    dest = _safe_target(root, skill_path(root))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(bundled_skill_text(), encoding="utf-8")
    return dest


# --- settings.json -----------------------------------------------------------
def settings_file(root: Path, *, local: bool = False) -> Path:
    name = "settings.local.json" if local else "settings.json"
    return root / ".claude" / name


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (json.JSONDecodeError, ValueError) as exc:
        raise UsageError(f"{path} is not valid JSON ({exc}); fix it and retry") from None
    if not isinstance(data, dict):
        raise UsageError(f"{path} must contain a JSON object")
    return data


def _write_json(path: Path, data: dict, root: Path) -> None:
    path = _safe_target(root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates a fresh, exclusively-owned file, so a pre-planted symlink
    # at a predictable temp name can never be followed.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _strip_our_hooks(hooks: dict) -> None:
    """Remove every agent-sync hook entry, dropping groups left empty."""
    for event in list(hooks):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            inner = [
                h
                for h in group.get("hooks", [])
                if not (isinstance(h, dict) and _OUR_HOOK.search(str(h.get("command", ""))))
            ]
            if inner:
                kept_groups.append({**group, "hooks": inner})
            elif not group.get("hooks"):
                kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]


def merge_hooks(settings: dict, prefix: list[str] | None = None) -> dict:
    """Return *settings* with current agent-sync hooks (old ones replaced)."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    _strip_our_hooks(hooks)
    for event, (matcher, sub) in HOOK_EVENTS.items():
        hooks.setdefault(event, []).append(
            {
                "matcher": matcher,
                "hooks": [{"type": "command", "command": hook_command(sub, prefix)}],
            }
        )
    settings["hooks"] = hooks
    return settings


def remove_hooks(settings: dict) -> dict:
    hooks = settings.get("hooks")
    if isinstance(hooks, dict):
        _strip_our_hooks(hooks)
        if not hooks:
            del settings["hooks"]
    return settings


# --- .mcp.json -----------------------------------------------------------------
def mcp_file(root: Path) -> Path:
    return root / ".mcp.json"


def merge_mcp(config: dict, prefix: list[str] | None = None) -> dict:
    argv = [*(prefix or base_command()), "mcp"]
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[MCP_SERVER_NAME] = {"command": argv[0], "args": argv[1:]}
    config["mcpServers"] = servers
    return config


# --- .gitignore ----------------------------------------------------------------
def ensure_gitignore(root: Path) -> bool:
    """Add the coordination dir to ``.gitignore``. Returns True if it changed."""
    path = _safe_target(root, root / ".gitignore")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    wanted = {GITIGNORE_LINE, GITIGNORE_LINE.rstrip("/"), "/" + GITIGNORE_LINE}
    if any(line.strip() in wanted for line in text.splitlines()):
        return False
    sep = "" if not text or text.endswith("\n") else "\n"
    path.write_text(
        f"{text}{sep}# agent-sync coordination state (machine-local)\n{GITIGNORE_LINE}\n",
        encoding="utf-8",
    )
    return True


# --- install / uninstall ---------------------------------------------------------
def install(
    root: Path,
    *,
    hooks: bool = True,
    local: bool = False,
    mcp: bool = False,
    gitignore: bool = True,
) -> list[str]:
    """Set up *root*; returns human-readable lines describing what was done."""
    done: list[str] = []
    done.append(f"skill      -> {install_skill(root)}")
    db_file = _safe_target(root, root / ".claude" / paths.COORD_DIRNAME / paths.DB_FILENAME)
    db.connect(db_file).close()  # creates the directory, file and schema
    done.append(f"database   -> {db_file}")
    if gitignore and ensure_gitignore(root):
        done.append(f"gitignore  -> added {GITIGNORE_LINE}")
    if hooks:
        target = settings_file(root, local=local)
        _write_json(target, merge_hooks(_load_json(target)), root)
        done.append(f"hooks      -> {target}  (command: {hook_command('<event>')})")
    if mcp:
        target = mcp_file(root)
        _write_json(target, merge_mcp(_load_json(target)), root)
        done.append(f"mcp server -> {target}")
    return done


def uninstall(root: Path, *, purge: bool = False) -> list[str]:
    done: list[str] = []
    for local in (False, True):
        target = settings_file(root, local=local)
        if target.exists():
            before = _load_json(target)
            after = remove_hooks(json.loads(json.dumps(before)))
            if after != before:
                _write_json(target, after, root)
                done.append(f"removed hooks from {target}")
    target = mcp_file(root)
    if target.exists():
        config = _load_json(target)
        servers = config.get("mcpServers")
        if isinstance(servers, dict) and MCP_SERVER_NAME in servers:
            del servers[MCP_SERVER_NAME]
            _write_json(target, config, root)
            done.append(f"removed MCP server from {target}")
    skill_dir = _safe_target(root, skill_path(root).parent)
    if skill_dir.exists():
        shutil.rmtree(skill_dir)
        done.append(f"removed skill {skill_dir}")
    coord = _safe_target(root, root / ".claude" / paths.COORD_DIRNAME)
    if purge and coord.exists():
        shutil.rmtree(coord)
        done.append(f"deleted coordination data {coord}")
    elif coord.exists():
        done.append(f"kept coordination data {coord} (use --purge to delete)")
    return done


# --- doctor --------------------------------------------------------------------------
OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    level: str
    detail: str
    fix: str | None = None

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, *args, **kwargs) -> None:
        self.checks.append(Check(*args, **kwargs))

    @property
    def failed(self) -> bool:
        return any(c.level == FAIL for c in self.checks)


def installed_plugins_file() -> Path:
    """Claude Code's record of installed plugins."""
    return Path.home() / ".claude" / "plugins" / "installed_plugins.json"


def plugin_skill() -> Path | None:
    """SKILL.md of an installed ``agent-sync`` Claude Code plugin, if any."""
    try:
        data = json.loads(installed_plugins_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    plugins = data.get("plugins", data) if isinstance(data, dict) else {}
    if not isinstance(plugins, dict):
        return None
    for key, entries in plugins.items():
        if not str(key).startswith("agent-sync@"):
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            base = entry.get("installPath") if isinstance(entry, dict) else None
            if not isinstance(base, str):
                continue
            for candidate in (Path(base) / "SKILL.md",
                              Path(base) / "skills" / "agent-sync" / "SKILL.md"):
                if candidate.is_file():
                    return candidate
    return None


def user_settings_file() -> Path:
    """Claude Code's per-user settings, which also apply to every project."""
    return Path.home() / ".claude" / "settings.json"


def _configured_hooks(root: Path) -> dict[str, list[tuple[str, str, Path]]]:
    """event -> [(matcher, command, settings file)] for agent-sync hooks found."""
    found: dict[str, list[tuple[str, str, Path]]] = {}
    candidates = [
        settings_file(root),
        settings_file(root, local=True),
        user_settings_file(),
    ]
    for path in candidates:
        try:
            data = _load_json(path)
        except UsageError:
            continue
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            continue
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for hook in group.get("hooks", []):
                    command = str(hook.get("command", "")) if isinstance(hook, dict) else ""
                    if _OUR_HOOK.search(command):
                        found.setdefault(event, []).append(
                            (str(group.get("matcher", "")), command, path)
                        )
    return found


def _command_runs(command: str) -> bool:
    """Whether the program at the start of a hook command can be found."""
    match = re.match(r'\s*(?:"([^"]+)"|(\S+))', command)
    if not match:
        return False
    program = match.group(1) or match.group(2)
    if os.path.isabs(program):
        return Path(program).exists()
    return find_on_path(program) is not None


def _version_of(executable: str) -> str | None:
    """``X.Y.Z`` reported by ``<executable> --version``, or ``None``."""
    import subprocess

    try:
        out = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+\.\d+\.\d+\S*)", out)
    return match.group(1) if match else None


def _matcher_covers(matcher: str, tool: str) -> bool:
    if matcher in ("", "*"):
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return tool in matcher.split("|")


def doctor(root: Path) -> Report:
    report = Report()
    report.add("version", OK, f"agent-sync {__version__} on Python {sys.version.split()[0]}")

    # database
    db_file = root / ".claude" / paths.COORD_DIRNAME / paths.DB_FILENAME
    try:
        _safe_target(root, db_file)
        if not db_file.exists():
            report.add("database", WARN, f"{db_file} does not exist yet",
                       "run `agent-sync install` (any command also creates it)")
        else:
            # Read-only: doctor must not create or migrate anything.
            conn = sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True)
            try:
                conn.execute("SELECT count(*) FROM agents").fetchone()
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                conn.close()
            report.add("database", OK, f"{db_file} (journal={journal})")
    except UsageError as exc:
        report.add("database", FAIL, exc.message, "remove the symlink under .claude/")
    except (sqlite3.Error, OSError) as exc:
        report.add("database", FAIL, f"{db_file}: {exc}", "check permissions on .claude/")

    # identity
    source = db.identity_source()
    if source == "per-repo local file":
        report.add(
            "identity", WARN,
            "no session id or AGENT_SYNC_ID: every shell here shares one identity",
            "normal outside Claude Code; set AGENT_SYNC_ID per agent otherwise",
        )
    else:
        report.add("identity", OK, f"{db.resolve_agent_id()} via {source}")

    # hooks
    configured = _configured_hooks(root)
    missing = [e for e in HOOK_EVENTS if e not in configured]
    if missing:
        report.add(
            "hooks", FAIL if "PreToolUse" in missing else WARN,
            f"not configured: {', '.join(missing)}",
            "run `agent-sync install`",
        )
    else:
        report.add("hooks", OK, f"all {len(HOOK_EVENTS)} events configured")
    for event, entries in configured.items():
        for _matcher, command, path in entries:
            if not _command_runs(command):
                report.add(
                    f"hook {event}", FAIL,
                    f"command cannot start: {command} ({path})",
                    "re-run `agent-sync install` from the environment agent-sync is in",
                )
    for event in ("PreToolUse", "PostToolUse"):
        for matcher, _command, path in configured.get(event, []):
            uncovered = [
                t for t in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell")
                if not _matcher_covers(matcher, t)
            ]
            if uncovered:
                report.add(
                    f"hook {event}", WARN,
                    f"matcher {matcher!r} in {path} skips {', '.join(uncovered)}",
                    "re-run `agent-sync install` to upgrade the matcher",
                )

    # skill
    installed = skill_path(root)
    plugin = plugin_skill()
    if not installed.exists() and plugin is not None:
        if plugin.read_text(encoding="utf-8") == bundled_skill_text():
            report.add("skill", OK, f"{plugin} (Claude Code plugin)")
        else:
            report.add("skill", WARN, f"plugin copy {plugin} differs from this version",
                       "run `claude plugin update agent-sync@<marketplace>`, or "
                       "`agent-sync install` for a copy in this repo")
    elif not installed.exists():
        report.add("skill", WARN, "not installed in this repo", "run `agent-sync install`")
    elif installed.read_text(encoding="utf-8") != bundled_skill_text():
        report.add("skill", WARN, f"{installed} differs from this version",
                   "run `agent-sync install` to update it")
    else:
        report.add("skill", OK, str(installed))
    on_path = find_on_path(exclude=root)
    if on_path is None:
        report.add(
            "PATH", WARN,
            "`agent-sync` is not on PATH, so the skill's shell commands will fail",
            "install with pipx/uv tool, or add the environment's Scripts/bin dir to PATH",
        )
    else:
        other = _version_of(on_path)
        if other is not None and other != __version__:
            report.add(
                "PATH", WARN,
                f"`agent-sync` on PATH ({on_path}) is version {other}, not {__version__}",
                "upgrade that installation so hooks and the skill run the same code",
            )
        else:
            report.add("PATH", OK, on_path)

    # gitignore
    gi = root / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if (root / ".git").exists() and GITIGNORE_LINE.rstrip("/") not in text:
        report.add("gitignore", WARN, "coordination state is not git-ignored",
                   "run `agent-sync install` (adds .claude/coordination/)")
    else:
        report.add("gitignore", OK, "coordination state ignored")

    # registry
    if registry.enabled():
        report.add("registry", OK, f"{registry.registry_path()} (cross-project presence)")
    else:
        report.add("registry", OK, "disabled by AGENT_SYNC_GLOBAL=0")
    return report
