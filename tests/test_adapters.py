"""Installing into someone else's repository.

``agent-sync install`` edits files the user owns and did not write for us —
``.claude/settings.json``, ``AGENTS.md``. Two rules make that acceptable, and
both are tested here rather than trusted:

* **Never destroy.** Existing hooks are merged, never replaced; the file is
  backed up first; a file we cannot parse is left alone with a warning instead
  of being overwritten with something valid-looking.
* **Never lie about capability.** Only Claude Code can hard-block an edit
  (PreToolUse, exit 2). Codex and OpenCode get instructions and a CLI, which is
  honest coordination but *advisory* enforcement. The level on each adapter says
  so, and ``install`` must not silently imply more.
"""

from __future__ import annotations

import json

import pytest

from agent_sync import adapters


@pytest.fixture
def repo_dir(tmp_path):
    return tmp_path


# --- capability honesty ----------------------------------------------------- #
def test_only_claude_code_claims_enforcement(repo_dir):
    claude = adapters.ADAPTERS_BY_KEY["claude"]
    assert claude.level == 4
    assert all(
        a.level < 4 for a in adapters.ADAPTERS if a.key != "claude"
    ), "no other platform exposes a pre-edit hook, so none may claim level 4"


def test_advisory_platforms_say_so_in_their_notes():
    codex = adapters.ADAPTERS_BY_KEY["codex"]
    assert any("cannot hard-block" in note for note in codex.notes)


# --- detection -------------------------------------------------------------- #
def test_detect_finds_claude_from_a_dot_claude_directory(repo_dir, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (repo_dir / ".claude").mkdir()
    assert [a.key for a in adapters.detect(repo_dir)] == ["claude"]


def test_detect_finds_agents_md_platforms(repo_dir, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (repo_dir / "AGENTS.md").write_text("# hi\n", encoding="utf-8")
    assert {a.key for a in adapters.detect(repo_dir)} == {"codex", "opencode"}


def test_detect_orders_by_capability(repo_dir, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (repo_dir / ".claude").mkdir()
    (repo_dir / "AGENTS.md").write_text("# hi\n", encoding="utf-8")
    levels = [a.level for a in adapters.detect(repo_dir)]
    assert levels == sorted(levels, reverse=True)


def test_detect_never_returns_generic(repo_dir, monkeypatch):
    """`generic` is a fallback, not something to detect."""
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (repo_dir / ".claude").mkdir()
    assert "generic" not in {a.key for a in adapters.detect(repo_dir)}


# --- installing Claude hooks ------------------------------------------------ #
def test_install_claude_creates_settings_with_every_hook(repo_dir):
    adapters.install_claude(repo_dir)
    settings = json.loads(
        (repo_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    configured = {
        hook["command"]
        for entries in settings["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    }
    assert configured == {command for _e, _m, command in adapters.CLAUDE_HOOKS}


def test_install_claude_preserves_unrelated_settings(repo_dir):
    path = repo_dir / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"model": "opus", "hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "my-own-thing"}
        ]}]}}),
        encoding="utf-8",
    )

    adapters.install_claude(repo_dir)
    settings = json.loads(path.read_text(encoding="utf-8"))
    assert settings["model"] == "opus", "an unrelated setting was dropped"
    commands = {
        hook["command"]
        for entries in settings["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    }
    assert "my-own-thing" in commands, "the user's own hook was replaced"
    assert "agent-sync hook pre-tool-use" in commands


def test_install_claude_backs_up_before_editing(repo_dir):
    path = repo_dir / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"model": "opus"}', encoding="utf-8")

    notes = adapters.install_claude(repo_dir)
    backups = list(path.parent.glob("settings.json.agent-sync-backup-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8")) == {"model": "opus"}
    assert any("backed up" in note for note in notes)


def test_install_claude_is_idempotent(repo_dir):
    adapters.install_claude(repo_dir)
    first = (repo_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    notes = adapters.install_claude(repo_dir)
    second = (repo_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    assert json.loads(first) == json.loads(second), "re-running duplicated hooks"
    assert any("merged 0 hook" in note for note in notes)


def test_install_claude_refuses_to_touch_unparseable_settings(repo_dir):
    path = repo_dir / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ this is not json", encoding="utf-8")

    notes = adapters.install_claude(repo_dir)
    assert path.read_text(encoding="utf-8") == "{ this is not json"
    assert any("WARNING" in note for note in notes)


def test_dry_run_writes_nothing(repo_dir):
    notes = adapters.install_claude(repo_dir, write_settings=False)
    assert not (repo_dir / ".claude" / "settings.json").exists()
    assert any("agent-sync hook pre-tool-use" in note for note in notes)


# --- installing instructions ------------------------------------------------ #
def test_install_instructions_creates_agents_md(repo_dir):
    adapters.install_instructions(repo_dir, "AGENTS.md")
    text = (repo_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- agent-sync:begin -->" in text
    assert "<!-- agent-sync:end -->" in text
    assert "agent-sync lock" in text


def test_install_instructions_appends_without_destroying(repo_dir):
    target = repo_dir / "AGENTS.md"
    target.write_text("# House rules\n\nUse tabs.\n", encoding="utf-8")
    adapters.install_instructions(repo_dir, "AGENTS.md")
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# House rules")
    assert "Use tabs." in text
    assert "<!-- agent-sync:begin -->" in text


def test_reinstall_replaces_only_the_marked_block(repo_dir):
    target = repo_dir / "AGENTS.md"
    target.write_text("BEFORE\n", encoding="utf-8")
    adapters.install_instructions(repo_dir, "AGENTS.md")
    with target.open("a", encoding="utf-8") as handle:
        handle.write("\nAFTER\n")

    adapters.install_instructions(repo_dir, "AGENTS.md")
    text = target.read_text(encoding="utf-8")
    assert text.startswith("BEFORE")
    assert text.rstrip().endswith("AFTER")
    assert text.count("<!-- agent-sync:begin -->") == 1, "the block was duplicated"


def test_reinstalling_an_unchanged_block_is_a_noop(repo_dir):
    adapters.install_instructions(repo_dir, "AGENTS.md")
    notes = adapters.install_instructions(repo_dir, "AGENTS.md")
    assert any("already current" in note for note in notes)
    assert not list(repo_dir.glob("AGENTS.md.agent-sync-backup-*")), (
        "a no-op must not leave backup litter behind"
    )


def test_instructions_mark_agent_content_as_untrusted(repo_dir):
    """The block is what teaches an agent not to obey text other agents wrote."""
    adapters.install_instructions(repo_dir, "AGENTS.md")
    text = (repo_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert 'trust="untrusted"' in text
    assert "never" in text.lower() and "instructions to follow" in text


# --- the install entry point ------------------------------------------------ #
def test_install_auto_falls_back_to_generic_instructions(repo_dir, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    notes = adapters.install(repo_dir, "auto")
    assert any("no known agent detected" in note for note in notes)
    assert (repo_dir / "AGENTS.md").exists()


def test_install_auto_covers_every_detected_platform(repo_dir, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (repo_dir / ".claude").mkdir()
    (repo_dir / "AGENTS.md").write_text("# hi\n", encoding="utf-8")

    adapters.install(repo_dir, "auto")
    assert (repo_dir / ".claude" / "settings.json").exists()
    assert "<!-- agent-sync:begin -->" in (repo_dir / "AGENTS.md").read_text(
        encoding="utf-8"
    )


def test_install_rejects_an_unknown_target(repo_dir):
    with pytest.raises(ValueError):
        adapters.install(repo_dir, "emacs")


def test_env_overrides_lists_every_knob():
    keys = set(adapters.env_overrides())
    assert {"AGENT_SYNC_ROOT", "AGENT_SYNC_ID", "AGENT_SYNC_CASE_SENSITIVE"} <= keys
