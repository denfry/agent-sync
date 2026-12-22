"""Tests for ``agent-sync`` commands that a subagent runs in its own shell."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_sync import clicalls, db, hooks, locks

SRC = Path(__file__).resolve().parents[1] / "src"
SID = "sess-1"
ME = "agent-x--sub--1"


def _payload(agent: str | None, tool: str, session: str = SID, **tool_input) -> dict:
    payload = {"session_id": session, "tool_name": tool, "tool_input": tool_input}
    if agent is not None:
        payload |= {"agent_id": agent, "agent_type": "general-purpose"}
    return payload


def _hook(conn, payload) -> tuple[int, str]:
    err = io.StringIO()
    return hooks.hook_pre_tool_use(payload, conn=conn, err=err), err.getvalue()


def _edit(conn, agent, file="src/a.py", session=SID) -> int:
    return _hook(conn, _payload(agent, "Edit", session, file_path=file))[0]


def _suggested(message: str) -> str:
    return message.split("Run this instead:\n", 1)[1].split("\nUse the same id", 1)[0]


@pytest.mark.parametrize(
    "command",
    [
        "agent-sync lock f",
        "agent-sync.exe lock f",
        "python -m agent_sync lock f",
        "python .claude/skills/agent-sync/scripts/agent-sync lock f",
        "agent-sync unlock f",
        "agent-sync renew f",
        "agent-sync append log --content x",
        "agent-sync claim-task T --lock",
        "agent-sync claim-next",
        "cd src && agent-sync lock f",
        "(agent-sync lock f)",
        "if agent-sync lock f; then echo ok; fi",
        "echo hi | agent-sync append log",
        "agent-sync append log <<EOF\ndon't\nEOF",
        "AGENT_SYNC_ID=sub-frontend agent-sync lock f",
        "export AGENT_SYNC_ID=sub-frontend; agent-sync lock f",
        f"AGENT_SYNC_ID={ME} agent-sync lock f && agent-sync lock g",
        f"AGENT_SYNC_ID={ME}; agent-sync lock f",  # assigned but not exported
    ],
)
def test_misidentified_calls_are_found_and_fixed(command):
    assert clicalls.misidentified(command, ME)
    fixed = clicalls.with_agent_id(command, ME)
    assert fixed is not None
    assert not clicalls.misidentified(fixed, ME)


@pytest.mark.parametrize(
    "command",
    [
        'grep -r "agent-sync lock" .',
        'echo "agent-sync lock f"',
        "echo agent-sync lock f",
        'git commit -m "fix agent-sync lock"',
        "cat <<EOF\nagent-sync lock f\nEOF",
        "agent-sync status",
        "agent-sync locks",
        "agent-sync complete-task T",
        "agent-sync lock --help",
        "agent-sync",
        "",
        f"AGENT_SYNC_ID={ME} agent-sync lock f",
        f"export AGENT_SYNC_ID={ME}; agent-sync lock f && agent-sync lock g",
        'AGENT_SYNC_ID="$MY_ID" agent-sync lock f',  # only the shell knows the value
    ],
)
def test_other_commands_are_left_alone(command):
    assert not clicalls.misidentified(command, ME)


@pytest.fixture
def run_shell(repo, tmp_path_factory, monkeypatch):
    """Run a command in a real Bash with ``agent-sync`` on PATH, as Claude would."""
    bin_dir = tmp_path_factory.mktemp("bin")
    posix = bin_dir / "agent-sync"
    posix.write_text(
        f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" -m agent_sync "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    posix.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)

    bash = shutil.which("bash")
    # On Windows, System32\\bash.exe is WSL, which cannot run this Python.
    if bash is None or "system32" in bash.lower():
        pytest.skip("bash is not available")

    def _run(command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [bash, "-c", command],
            capture_output=True, text=True, cwd=repo, timeout=60, check=False,
        )

    return _run


def test_suggested_command_works_in_a_real_shell(conn, run_shell):
    file = "src/it's a file.py"
    code, message = _hook(conn, _payload("A", "Bash", command=f'agent-sync lock "{file}"'))
    assert code == 2
    # The hook names the agent; the CLI would use the directory name.
    me = db.resolve_agent_id(SID, subagent_id="A")
    assert db.get_agent(conn, me).name == "general-purpose (A)"

    rerun = _suggested(message)
    assert _hook(conn, _payload("A", "Bash", command=rerun))[0] == 0
    done = run_shell(rerun)
    assert done.returncode == 0, done.stderr
    assert locks.active_lock_for(conn, file).owner_agent_id == me
    assert db.get_agent(conn, me).name == "general-purpose (A)"

    assert _edit(conn, "A", file) == 0
    assert _edit(conn, "B", file) == 2
    assert _edit(conn, None, file) == 2

    _, message = _hook(conn, _payload("A", "Bash", command=f'agent-sync unlock "{file}"'))
    assert run_shell(_suggested(message)).returncode == 0
    assert _edit(conn, "B", file) == 0


def test_lock_recorded_for_the_parent_does_not_block_its_subagents(conn, run_shell):
    """Covers calls the hook cannot catch, such as those from a script or MCP."""
    assert run_shell("agent-sync lock src/a.py").returncode == 0
    assert [_edit(conn, who) for who in ("A", "B", None)] == [0, 0, 0]
    assert _edit(conn, None, session="sess-2") == 2
    assert _edit(conn, "A", session="sess-2") == 2


def test_powershell_calls_are_not_intercepted(conn):
    """Claude Code can refuse a corrected command, because it would set $env:."""
    call = _payload("A", "PowerShell", command="agent-sync lock src/a.py")
    assert _hook(conn, call) == (0, "")


def test_file_held_by_the_parent(conn, run_shell):
    assert run_shell("agent-sync lock src/a.py").returncode == 0
    _, message = _hook(conn, _payload("A", "Bash", command="agent-sync lock src/a.py"))
    assert f"parent session [{db.resolve_agent_id(SID)}]" in message
    assert run_shell(_suggested(message)).returncode == 2
    assert _edit(conn, "A") == 0


def test_subagent_edit_renews_the_parent_lease(conn):
    parent = db.resolve_agent_id(SID)
    db.ensure_agent(conn, parent, name="parent")
    before = locks.acquire_lock(conn, parent, "src/a.py", ttl_minutes=5).expires_at
    hooks.hook_post_tool_use(_payload("A", "Edit", file_path="src/a.py"), conn=conn)
    assert locks.active_lock_for(conn, "src/a.py").expires_at > before


def test_main_session_commands_are_not_touched(conn):
    assert _hook(conn, _payload(None, "Bash", command="agent-sync lock f")) == (0, "")


def test_session_wide_agent_sync_id(conn, monkeypatch):
    """With AGENT_SYNC_ID set for the session, parent and subagents share one id."""
    monkeypatch.setenv("AGENT_SYNC_ID", "worker")
    db.ensure_agent(conn, "worker", name="worker", session_id=SID)
    locks.acquire_lock(conn, "worker", "src/a.py")
    assert _hook(conn, _payload("A", "Bash", command="agent-sync lock f"))[0] == 0
    hooks.hook_subagent_stop({"session_id": SID, "agent_id": "A"}, conn=conn)
    assert locks.active_lock_for(conn, "src/a.py") is not None
    hooks.hook_session_end({"session_id": SID}, conn=conn)
    assert [lk.owner_agent_id for lk in locks.owned_locks(conn, "worker")] == ["worker"]


def test_hook_fails_open_when_detection_breaks(conn, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(clicalls, "misidentified", boom)
    assert _hook(conn, _payload("A", "Bash", command="agent-sync lock f"))[0] == 0
