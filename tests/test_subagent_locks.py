"""Subagent isolation, SubagentStop cleanup, and Windows concurrency tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_sync import cli, db, hooks, installer, locks


def _edit_payload(
    session_id: str,
    agent_id: str | None,
    file_path: str,
    *,
    tool: str = "Edit",
    agent_type: str | None = "general-purpose",
) -> dict:
    payload: dict = {
        "session_id": session_id,
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"file_path": file_path},
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    if agent_type is not None:
        payload["agent_type"] = agent_type
    return payload


def _bash_write_payload(
    session_id: str,
    agent_id: str | None,
    command: str,
    *,
    cwd: str | None = None,
    agent_type: str | None = "general-purpose",
) -> dict:
    payload: dict = {
        "session_id": session_id,
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    if cwd is not None:
        payload["cwd"] = cwd
    if agent_id is not None:
        payload["agent_id"] = agent_id
    if agent_type is not None:
        payload["agent_type"] = agent_type
    return payload


def test_same_session_parallel_subagent_collision(conn, capsys):
    sub1 = db.resolve_agent_id("sess-1", subagent_id="sub-111")
    # Subagent 1 edits and holds a lock on shared.txt.
    assert (
        hooks.hook_pre_tool_use(
            _edit_payload("sess-1", "sub-111", "src/shared.txt"), conn=conn
        )
        == 0
    )
    locks.acquire_lock(conn, sub1, "src/shared.txt", reason="editing config")

    # Subagent 2 in the SAME session tries Edit and Bash write -> both blocked.
    assert (
        hooks.hook_pre_tool_use(
            _edit_payload("sess-1", "sub-222", "src/shared.txt", tool="Write"),
            conn=conn,
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "BLOCKED" in err
    assert "sub-111" in err
    assert sub1 in err
    assert "Do NOT bypass" in err

    assert (
        hooks.hook_pre_tool_use(
            _bash_write_payload("sess-1", "sub-222", "echo hi > src/shared.txt"),
            conn=conn,
        )
        == 2
    )
    err_bash = capsys.readouterr().err
    assert "BLOCKED" in err_bash
    assert "sub-111" in err_bash


def test_same_subagent_multiple_edits_reentrant(conn):
    sub1 = db.resolve_agent_id("sess-1", subagent_id="sub-111")
    db.ensure_agent(conn, sub1, name="general-purpose (sub-111)", session_id="sess-1")
    locks.acquire_lock(conn, sub1, "src/shared.txt")

    for tool in ("Edit", "Write", "MultiEdit"):
        assert (
            hooks.hook_pre_tool_use(
                _edit_payload("sess-1", "sub-111", "src/shared.txt", tool=tool),
                conn=conn,
            )
            == 0
        )


def test_subagent_stop_releases_only_own_locks(conn):
    parent = db.resolve_agent_id("sess-1")
    sub1 = db.resolve_agent_id("sess-1", subagent_id="sub-111")
    sub2 = db.resolve_agent_id("sess-1", subagent_id="sub-222")

    db.ensure_agent(conn, parent, name="parent", session_id="sess-1")
    db.ensure_agent(conn, sub1, name="sub1", session_id="sess-1")
    db.ensure_agent(conn, sub2, name="sub2", session_id="sess-1")

    locks.acquire_lock(conn, parent, "parent.txt")
    locks.acquire_lock(conn, sub1, "shared.txt")
    locks.acquire_lock(conn, sub2, "other.txt")

    assert (
        hooks.hook_subagent_stop(
            {"session_id": "sess-1", "agent_id": "sub-111"}, conn=conn
        )
        == 0
    )

    assert locks.active_lock_for(conn, "shared.txt") is None
    assert locks.active_lock_for(conn, "parent.txt").owner_agent_id == parent
    assert locks.active_lock_for(conn, "other.txt").owner_agent_id == sub2
    # Subagent 2 can now edit shared.txt.
    assert (
        hooks.hook_pre_tool_use(
            _edit_payload("sess-1", "sub-222", "src/shared.txt".replace("src/", "")),
            conn=conn,
        )
        == 0
    )


def test_subagent_stop_without_agent_id_is_noop(conn):
    parent = db.resolve_agent_id("sess-1")
    db.ensure_agent(conn, parent, name="parent", session_id="sess-1")
    locks.acquire_lock(conn, parent, "parent.txt")

    assert hooks.hook_subagent_stop({"session_id": "sess-1"}, conn=conn) == 0
    assert locks.active_lock_for(conn, "parent.txt").owner_agent_id == parent


def test_session_end_cleans_orphaned_subagent_locks(conn):
    sub1 = db.resolve_agent_id("sess-1", subagent_id="sub-111")
    other_sess = db.resolve_agent_id("sess-2")

    db.ensure_agent(conn, sub1, name="sub1", session_id="sess-1")
    db.ensure_agent(conn, other_sess, name="other", session_id="sess-2")
    locks.acquire_lock(conn, sub1, "shared.txt")
    locks.acquire_lock(conn, other_sess, "unrelated.txt")

    assert hooks.hook_session_end({"session_id": "sess-1"}, conn=conn) == 0

    assert locks.active_lock_for(conn, "shared.txt") is None
    assert locks.active_lock_for(conn, "unrelated.txt").owner_agent_id == other_sess


def test_agent_sync_id_env_overrides_subagent_id(monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "custom-worker")
    resolved = db.resolve_agent_id("sess-1", subagent_id="sub-111")
    assert resolved == "custom-worker"


def test_windows_path_and_concurrent_hook_subprocesses(repo):
    (repo / ".git").mkdir()
    (repo / "src").mkdir()
    target_file = repo / "src" / "Shared.py"
    target_file.write_text("x = 1\n", encoding="utf-8")

    # Subagent 1 acquires lock on src/Shared.py via subprocess.
    env = os.environ.copy()
    env["AGENT_SYNC_ROOT"] = str(repo)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    sub1_id = db.resolve_agent_id("sess-race", subagent_id="sub-win-1")
    with db.connect() as conn:
        db.ensure_agent(conn, sub1_id, name="general-purpose (sub-win-1)", session_id="sess-race")
        locks.acquire_lock(conn, sub1_id, "src/Shared.py")

    def _run_hook(agent_id: str, file_path: str) -> subprocess.CompletedProcess[str]:
        payload = json.dumps(
            {
                "session_id": "sess-race",
                "agent_id": agent_id,
                "agent_type": "general-purpose",
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": file_path},
            }
        )
        return subprocess.run(
            [sys.executable, "-m", "agent_sync", "hook", "pre-tool-use"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            cwd=str(repo),
            check=False,
        )

    # Run two real concurrent hook subprocesses using Windows backslashes vs forward slashes.
    win_abs = str(repo / "src" / "Shared.py")
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_hook, "sub-win-1", "src/Shared.py")
        f2 = pool.submit(_run_hook, "sub-win-2", win_abs)
        r1 = f1.result()
        r2 = f2.result()

    assert r1.returncode == 0
    assert r2.returncode == 2
    assert "BLOCKED" in r2.stderr


def test_installer_registers_subagent_stop(repo, monkeypatch, tmp_path_factory):
    (repo / ".git").mkdir()
    fake_home = tmp_path_factory.mktemp("user") / "settings.json"
    monkeypatch.setattr(installer, "user_settings_file", lambda: fake_home)

    assert cli.main(["install", "--target", str(repo)]) == 0
    settings = json.loads(
        (repo / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert "SubagentStop" in settings["hooks"]
    cmd = settings["hooks"]["SubagentStop"][0]["hooks"][0]["command"]
    assert "subagent-stop" in cmd
