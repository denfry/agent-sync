"""Shell-aware lock enforcement, lock leases, presence and session end."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_sync import cli, db, hooks, locks
from agent_sync.models import AGENT_OFFLINE


def _bash(command: str, cwd: str | None = None) -> dict:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    return payload


# --- PreToolUse covers shell tools and NotebookEdit -------------------------
def test_bash_redirect_into_locked_file_is_blocked(conn, make_agent, monkeypatch, capsys):
    make_agent("agent-a", name="backend")
    locks.acquire_lock(conn, "agent-a", "src/x.py", reason="busy")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    assert hooks.hook_pre_tool_use(_bash("echo hi > src/x.py"), conn=conn) == 2
    err = capsys.readouterr().err
    assert "src/x.py" in err and "shell command" in err


def test_bash_reading_locked_file_is_allowed(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    assert hooks.hook_pre_tool_use(_bash("cat src/x.py > /tmp/copy"), conn=conn) == 0


def test_bash_relative_target_resolves_against_hook_cwd(
    conn, repo, make_agent, monkeypatch
):
    (repo / "src").mkdir()
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    payload = _bash("sed -i 's/a/b/' x.py", cwd=str(repo / "src"))
    assert hooks.hook_pre_tool_use(payload, conn=conn) == 2


@pytest.mark.skipif(hooks.os.name != "nt", reason="MSYS paths only exist on Windows")
def test_git_bash_drive_paths_are_understood(conn, repo, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    posix = repo.as_posix()  # e.g. C:/Users/.../repo
    msys = f"/{posix[0].lower()}{posix[2:]}"
    assert hooks.hook_pre_tool_use(_bash(f"echo hi > {msys}/src/x.py"), conn=conn) == 2
    assert hooks.hook_pre_tool_use(_bash("echo hi > src/x.py", cwd=msys), conn=conn) == 2


def test_powershell_set_content_is_blocked(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "notes.md")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    payload = {
        "tool_name": "PowerShell",
        "tool_input": {"command": "Set-Content -Path notes.md -Value x"},
    }
    assert hooks.hook_pre_tool_use(payload, conn=conn) == 2


def test_notebook_edit_is_enforced(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "nb.ipynb")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    payload = {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": "nb.ipynb"}}
    assert hooks.hook_pre_tool_use(payload, conn=conn) == 2


def test_owner_may_write_own_lock_from_shell(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    assert hooks.hook_pre_tool_use(_bash("echo hi >> src/x.py"), conn=conn) == 0


# --- PostToolUse: presence + lease renewal ---------------------------------
def _expire_in(conn, key: str, minutes: int) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE locks SET expires_at = ? WHERE file_path = ?",
            (db.iso_in(minutes), key),
        )


def test_edit_renews_own_lease_and_sets_current_file(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    _expire_in(conn, "src/x.py", 2)
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    payload = {"tool_name": "Edit", "tool_input": {"file_path": "src/x.py"}}
    assert hooks.hook_post_tool_use(payload, conn=conn) == 0
    lock = locks.active_lock_for(conn, "src/x.py")
    assert db.parse_iso(lock.expires_at) > db.now() + timedelta(minutes=50)
    assert db.get_agent(conn, "agent-a").current_file == "src/x.py"


def test_auto_renew_can_be_disabled(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    _expire_in(conn, "src/x.py", 2)
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    monkeypatch.setenv("AGENT_SYNC_LOCK_AUTO_RENEW", "0")
    hooks.hook_post_tool_use(
        {"tool_name": "Write", "tool_input": {"file_path": "src/x.py"}}, conn=conn
    )
    lock = locks.active_lock_for(conn, "src/x.py")
    assert db.parse_iso(lock.expires_at) < db.now() + timedelta(minutes=3)


def test_touch_lease_never_shortens_or_revives(conn, make_agent):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "long.py", ttl_minutes=500)
    assert locks.touch_lease(conn, "agent-a", "long.py") is False
    locks.acquire_lock(conn, "agent-a", "gone.py", ttl_minutes=-1)
    assert locks.touch_lease(conn, "agent-a", "gone.py") is False


def test_touch_lease_ignores_other_owners(conn, make_agent):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py", ttl_minutes=1)
    assert locks.touch_lease(conn, "agent-b", "src/x.py") is False


def test_lock_ttl_env_sets_default(conn, make_agent, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_LOCK_TTL_MINUTES", "5")
    make_agent("agent-a")
    lock = locks.acquire_lock(conn, "agent-a", "a.py")
    assert db.parse_iso(lock.expires_at) < db.now() + timedelta(minutes=6)


@pytest.mark.parametrize("bad", ["0", "-3", "abc"])
def test_invalid_lock_ttl_env_falls_back(monkeypatch, bad):
    monkeypatch.setenv("AGENT_SYNC_LOCK_TTL_MINUTES", bad)
    assert db.default_lock_ttl() == db.DEFAULT_LOCK_TTL_MINUTES


# --- renew command -----------------------------------------------------------
def test_renew_cli_extends_own_lock(repo, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    cli.main(["lock", "a.py", "--ttl", "1"])
    assert cli.main(["renew", "a.py", "--ttl", "90"]) == 0
    assert "Renewed `a.py`" in capsys.readouterr().out
    conn = db.connect()
    try:
        lock = locks.active_lock_for(conn, "a.py")
        assert db.parse_iso(lock.expires_at) > db.now() + timedelta(minutes=80)
    finally:
        conn.close()


def test_renew_all_and_foreign_lock(repo, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    cli.main(["lock", "a.py"])
    cli.main(["lock", "--resource", "db"])
    capsys.readouterr()
    assert cli.main(["renew", "--all"]) == 0
    assert capsys.readouterr().out.count("Renewed") == 2
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    assert cli.main(["renew", "a.py"]) == 2  # LockConflict exit code


def test_renew_missing_lock_is_not_found(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    assert cli.main(["renew", "nothing.py"]) != 0


@pytest.mark.parametrize("ttl", ["0", "-5", "x"])
def test_cli_rejects_non_positive_ttl(repo, monkeypatch, ttl):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    with pytest.raises(SystemExit):
        cli.main(["lock", "a.py", "--ttl", ttl])


# --- append keeps a lock you already held ------------------------------------
def test_append_does_not_release_a_lock_you_already_held(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    cli.main(["lock", "log.md", "--reason", "long edit"])
    assert cli.main(["append", "log.md", "--content", "line"]) == 0
    conn = db.connect()
    try:
        lock = locks.active_lock_for(conn, "log.md")
        assert lock is not None and lock.reason == "long edit"
    finally:
        conn.close()
    assert (repo / "log.md").read_text(encoding="utf-8") == "line\n"


def test_append_releases_its_own_temporary_lock(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    assert cli.main(["append", "log.md", "--content", "line"]) == 0
    conn = db.connect()
    try:
        assert locks.active_lock_for(conn, "log.md") is None
    finally:
        conn.close()


# --- progress / presence -----------------------------------------------------
def test_progress_shows_in_status(repo, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    cli.main(["register", "--name", "alice"])
    assert cli.main(["progress", "40%", "--note", "wiring routes"]) == 0
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "40%" in out and "wiring routes" in out


def test_progress_resets_when_task_changes(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    cli.main(["create-task", "one"])
    cli.main(["create-task", "two"])
    cli.main(["claim-task", "one"])
    cli.main(["progress", "70"])
    cli.main(["claim-task", "one"])  # re-claiming the same task keeps progress
    conn = db.connect()
    try:
        assert db.get_agent(conn, "agent-a").progress == 70
    finally:
        conn.close()
    cli.main(["complete-task", "one"])
    conn = db.connect()
    try:
        assert db.get_agent(conn, "agent-a").progress is None
    finally:
        conn.close()


def test_progress_rejects_out_of_range(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    with pytest.raises(SystemExit):
        cli.main(["progress", "140"])


def test_progress_needs_an_argument(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    assert cli.main(["progress"]) != 0


# --- SessionEnd --------------------------------------------------------------
@pytest.mark.parametrize(
    "reason", ["clear", "resume", "logout", "prompt_input_exit", "other", None]
)
def test_session_end_marks_offline_and_frees_locks(conn, make_agent, monkeypatch, reason):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "a.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    payload = {"reason": reason} if reason else {}
    assert hooks.hook_session_end(payload, conn=conn) == 0
    assert db.get_agent(conn, "agent-a").status == AGENT_OFFLINE
    assert locks.active_lock_for(conn, "a.py") is None  # owner inactive


def test_session_end_auto_release_deletes_rows(conn, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "a.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-a")
    monkeypatch.setenv("AGENT_SYNC_AUTO_RELEASE_LOCKS", "1")
    hooks.hook_session_end({}, conn=conn)
    assert locks.list_locks(conn, include_expired=True) == []


def test_cd_then_relative_write_hits_the_lock(conn, repo, make_agent, monkeypatch):
    make_agent("agent-a")
    locks.acquire_lock(conn, "agent-a", "src/x.py")
    monkeypatch.setenv("AGENT_SYNC_ID", "agent-b")
    payload = _bash("cd src && sed -i 's/a/b/' x.py", cwd=str(repo))
    assert hooks.hook_pre_tool_use(payload, conn=conn) == 2
