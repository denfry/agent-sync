"""``agent-sync doctor`` — the answer to "is coordination actually working?"

Every failure mode this project has is silent by construction. Hooks fail open,
so a broken lock check looks exactly like a repo where nobody is editing the same
file. A missing PreToolUse hook looks like agents being polite. A dependency
cycle looks like an empty task board.

``doctor`` exists to make those states *loud*, so the two properties worth
testing are: it reports a real problem as a real problem (severity, not just
prose), and it says what to do about it.
"""

from __future__ import annotations

import json

from agent_sync import db, doctor, locks, tasks


def _by_name(checks):
    return {c.name: c for c in checks}


def test_a_healthy_repo_passes(conn, repo):
    (repo / ".claude").mkdir(exist_ok=True)
    checks = _by_name(doctor.run_checks(conn))
    assert checks["python"].status == doctor.OK
    assert checks["schema"].status == doctor.OK
    assert checks["integrity"].status == doctor.OK
    assert checks["task-graph"].status == doctor.OK


def test_the_report_names_the_schema_and_protocol(conn):
    checks = _by_name(doctor.run_checks(conn))
    assert f"schema v{db.SCHEMA_VERSION}" in checks["schema"].detail
    assert db.PROTOCOL_VERSION in checks["schema"].detail


def test_a_newer_schema_is_a_hard_failure(conn):
    """Refusing is the point: a half-migrated database is worse than an error."""
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 5}")
    check = _by_name(doctor.run_checks(conn))["schema"]
    assert check.status == doctor.FAIL
    assert "pip install -U" in check.fix


def test_a_dependency_cycle_is_a_hard_failure_with_an_explanation(conn):
    a = tasks.create_task(conn, "a")
    b = tasks.create_task(conn, "b", depends_on=[a.id])
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO task_deps (task_id, depends_on_id) VALUES (?, ?)", (a.id, b.id)
        )

    check = _by_name(doctor.run_checks(conn))["task-graph"]
    assert check.status == doctor.FAIL
    assert "waits forever" in check.detail, (
        "a cycle looks exactly like an empty board; say why it matters"
    )
    assert check.fix


def test_abandoned_lock_rows_are_a_warning_not_a_failure(conn, make_agent):
    make_agent("a")
    locks.acquire_lock(conn, "a", "src/app.py", ttl_minutes=1)
    with db.transaction(conn):
        conn.execute(
            "UPDATE locks SET expires_at = ?",
            ((db.now() - db.stale_after()).isoformat(),),
        )

    check = _by_name(doctor.run_checks(conn))["locks"]
    assert check.status == doctor.WARN
    assert "agent-sync gc" in check.fix


def test_a_dangling_dependency_edge_is_a_warning(conn):
    task = tasks.create_task(conn, "orphaned")
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO task_deps (task_id, depends_on_id) VALUES (?, ?)",
            (task.id, "task-that-never-existed"),
        )
    check = _by_name(doctor.run_checks(conn))["task-deps"]
    assert check.status == doctor.WARN
    assert "treated as satisfied" in check.detail


def test_missing_claude_hooks_are_reported(conn, repo):
    check = _by_name(doctor.run_checks(conn))["claude-hooks"]
    assert check.status == doctor.WARN
    assert "advisory rather than enforced" in check.detail
    assert "install --target claude" in check.fix


def test_a_missing_pre_tool_use_hook_is_a_failure(conn, repo):
    """Every other hook is convenience; this one is the enforcement point."""
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    from agent_sync import adapters

    kept = [
        {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
        for _event, matcher, command in adapters.CLAUDE_HOOKS
        if "pre-tool-use" not in command
    ]
    settings.write_text(
        json.dumps({"hooks": {"SessionStart": kept}}), encoding="utf-8"
    )

    check = _by_name(doctor.run_checks(conn))["claude-hooks"]
    assert check.status == doctor.FAIL


def test_fully_installed_hooks_pass(conn, repo):
    from agent_sync import adapters

    adapters.install_claude(repo)
    check = _by_name(doctor.run_checks(conn))["claude-hooks"]
    assert check.status == doctor.OK


def test_the_root_override_is_flagged(conn, repo):
    """Tests set it constantly; a user who set it by accident coordinates alone."""
    check = _by_name(doctor.run_checks(conn))["root-override"]
    assert check.status == doctor.WARN
    assert "Unset it" in check.fix


def test_worst_status_is_the_worst_of_any_check():
    ok = doctor.Check("a", doctor.OK, "")
    warn = doctor.Check("b", doctor.WARN, "")
    fail = doctor.Check("c", doctor.FAIL, "")
    assert doctor.worst_status([ok]) == doctor.OK
    assert doctor.worst_status([ok, warn]) == doctor.WARN
    assert doctor.worst_status([ok, warn, fail]) == doctor.FAIL


def test_render_shows_fixes_only_for_problems(conn, repo):
    checks = [
        doctor.Check("fine", doctor.OK, "all good", fix="never shown"),
        doctor.Check("broken", doctor.FAIL, "it is broken", fix="do the thing"),
    ]
    text = doctor.render(checks)
    assert "never shown" not in text
    assert "fix: do the thing" in text
    assert "Broken" in text


def test_checks_are_json_serialisable(conn):
    json.dumps([c.as_dict() for c in doctor.run_checks(conn)])
