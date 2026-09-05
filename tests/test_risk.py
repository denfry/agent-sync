"""``agent-sync risk`` — conflict prediction before the edit, not after it.

A lock answers "is this file taken *right now*". That is a narrow question. The
expensive collisions are the ones a lock does not see: another agent's task
declares this file but they have not locked it yet; someone edited it ten
minutes ago and their change is not merged; the same path is being changed on
another branch, which is fine on disk and a merge conflict later.

``risk`` collects those into one graded answer. The grading is the point —
``blocked`` means stop, everything else means *think*, and an agent that treats
every signal as a stop sign is as useless as one that ignores them all.

The impact provider (indirect conflicts through a dependency graph) is
deliberately optional and deliberately forgiving: agent-sync does not build a
language-aware index, and every failure of an external provider degrades to "we
learned nothing", which is the same state as not having one installed.
"""

from __future__ import annotations

import json
import sys

import pytest

from agent_sync import locks, messages, risk, tasks


def _verdict(report, file_key):
    return next(f for f in report["files"] if f["file"] == file_key)


def test_an_untouched_file_is_clear(conn, make_agent):
    make_agent("me")
    report = risk.assess(conn, ["src/quiet.py"], "me")
    assert report["worst"] == "clear"
    assert _verdict(report, "src/quiet.py")["safe_to_edit"] is True
    assert _verdict(report, "src/quiet.py")["signals"] == []


def test_a_lock_by_another_agent_blocks(conn, make_agent):
    make_agent("holder", name="holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/app.py", reason="refactor")

    report = risk.assess(conn, ["src/app.py"], "me")
    entry = _verdict(report, "src/app.py")
    assert report["worst"] == "blocked"
    assert entry["safe_to_edit"] is False
    assert entry["signals"][0]["kind"] == "lock"
    assert "holder" in entry["signals"][0]["detail"]
    assert "refactor" in entry["signals"][0]["detail"]


def test_your_own_lock_is_not_a_risk(conn, make_agent):
    make_agent("me")
    locks.acquire_lock(conn, "me", "src/app.py")
    assert risk.assess(conn, ["src/app.py"], "me")["worst"] == "clear"


def test_a_file_declared_by_someone_elses_task_is_high(conn, make_agent):
    """The collision a lock cannot see: claimed work that has not started."""
    make_agent("planner", name="planner")
    make_agent("me")
    task = tasks.create_task(conn, "rewrite auth", files=["src/auth.py"])
    tasks.claim_task(conn, "planner", task.id)

    entry = _verdict(risk.assess(conn, ["src/auth.py"], "me"), "src/auth.py")
    assert entry["verdict"] == "high"
    assert entry["safe_to_edit"] is True, "high means think, not stop"
    assert entry["signals"][0]["kind"] == "task"
    assert task.id in entry["signals"][0]["detail"]


def test_an_unclaimed_task_is_not_a_signal(conn, make_agent):
    make_agent("me")
    tasks.create_task(conn, "someday", files=["src/auth.py"])
    assert risk.assess(conn, ["src/auth.py"], "me")["worst"] == "clear"


def test_a_task_owned_by_a_stale_agent_is_not_a_signal(
    conn, make_agent, age_agent
):
    make_agent("gone")
    make_agent("me")
    task = tasks.create_task(conn, "abandoned", files=["src/auth.py"])
    tasks.claim_task(conn, "gone", task.id)
    age_agent("gone", minutes=20)

    assert risk.assess(conn, ["src/auth.py"], "me")["worst"] == "clear"


def test_a_recent_edit_by_another_agent_is_medium(conn, make_agent):
    make_agent("editor", name="editor")
    make_agent("me")
    messages.log_activity(
        conn, "editor", "edit", "Edit src/app.py", file_path="src/app.py"
    )

    entry = _verdict(risk.assess(conn, ["src/app.py"], "me"), "src/app.py")
    assert entry["verdict"] == "medium"
    assert entry["signals"][0]["kind"] == "recent-edit"


def test_your_own_recent_edit_is_not_a_signal(conn, make_agent):
    make_agent("me")
    messages.log_activity(conn, "me", "edit", "Edit src/app.py", file_path="src/app.py")
    assert risk.assess(conn, ["src/app.py"], "me")["worst"] == "clear"


def test_the_same_path_in_another_worktree_is_a_merge_time_warning(
    conn, make_agent
):
    """Separate files on disk, so not blocked — but they meet at merge time."""
    make_agent("brancher", name="brancher")
    make_agent("me")
    locks.acquire_lock(conn, "brancher", "@feature/src/app.py")

    entry = _verdict(risk.assess(conn, ["src/app.py"], "me"), "src/app.py")
    assert entry["verdict"] == "medium"
    assert entry["safe_to_edit"] is True
    assert entry["signals"][0]["kind"] == "cross-worktree"
    assert "merge conflict later" in entry["signals"][0]["detail"]


def test_the_worst_signal_wins_and_signals_are_ordered(conn, make_agent):
    make_agent("holder", name="holder")
    make_agent("editor", name="editor")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/app.py")
    messages.log_activity(
        conn, "editor", "edit", "Edit src/app.py", file_path="src/app.py"
    )

    entry = _verdict(risk.assess(conn, ["src/app.py"], "me"), "src/app.py")
    assert [s["severity"] for s in entry["signals"]] == ["blocked", "medium"]
    assert entry["verdict"] == "blocked"


def test_worst_across_files_is_the_worst_of_any_file(conn, make_agent):
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/locked.py")
    report = risk.assess(conn, ["src/quiet.py", "src/locked.py"], "me")
    assert report["worst"] == "blocked"
    assert _verdict(report, "src/quiet.py")["verdict"] == "clear"


# --- the optional impact provider ------------------------------------------ #
@pytest.fixture
def fake_impact(tmp_path, monkeypatch):
    """A stand-in provider: prints a JSON impact set for any file."""

    def _install(payload):
        script = tmp_path / "provider.py"
        script.write_text(
            f"import json; print(json.dumps({payload!r}))", encoding="utf-8"
        )
        monkeypatch.setenv(
            "AGENT_SYNC_IMPACT_CMD", f'"{sys.executable}" "{script}" {{file}}'
        )

    return _install


def test_no_provider_means_no_impact_signals(conn, make_agent, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_IMPACT_CMD", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    make_agent("me")
    report = risk.assess(conn, ["src/app.py"], "me", use_impact=True)
    assert report["impact_provider"] is False
    assert "no impact provider available" in risk.render(report)


def test_impact_provider_surfaces_an_indirect_conflict(
    conn, make_agent, fake_impact
):
    """`src/app.py` is free, but a file that depends on it is locked."""
    fake_impact({"impacted": [{"path": "src/consumer.py"}]})
    make_agent("holder", name="holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/consumer.py")

    entry = _verdict(
        risk.assess(conn, ["src/app.py"], "me", use_impact=True), "src/app.py"
    )
    assert entry["verdict"] == "high"
    assert entry["signals"][0]["kind"] == "impact"
    assert "src/consumer.py" in entry["signals"][0]["detail"]


def test_a_broken_provider_degrades_to_silence(conn, make_agent, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_IMPACT_CMD", "definitely-not-a-real-command {file}")
    make_agent("me")
    report = risk.assess(conn, ["src/app.py"], "me", use_impact=True)
    assert report["worst"] == "clear", "a provider failure must never block an edit"


def test_provider_output_that_is_not_json_is_ignored(conn, make_agent, tmp_path, monkeypatch):
    script = tmp_path / "noise.py"
    script.write_text("print('not json at all')", encoding="utf-8")
    monkeypatch.setenv(
        "AGENT_SYNC_IMPACT_CMD", f'"{sys.executable}" "{script}" {{file}}'
    )
    make_agent("me")
    assert risk.assess(conn, ["src/app.py"], "me", use_impact=True)["worst"] == "clear"


def test_impact_is_not_consulted_unless_asked(conn, make_agent, fake_impact):
    fake_impact({"impacted": [{"path": "src/consumer.py"}]})
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/consumer.py")

    report = risk.assess(conn, ["src/app.py"], "me")
    assert report["impact_provider"] is None
    assert report["worst"] == "clear"


def test_report_is_json_serialisable(conn, make_agent):
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/app.py")
    json.dumps(risk.assess(conn, ["src/app.py"], "me"))
