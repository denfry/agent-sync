"""``agent-sync install`` / ``uninstall`` / ``doctor``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_sync import cli, installer

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def target(repo, monkeypatch, tmp_path_factory):
    (repo / ".git").mkdir()
    fake_home = tmp_path_factory.mktemp("user") / "settings.json"
    monkeypatch.setattr(installer, "user_settings_file", lambda: fake_home)
    return repo


def _settings(root: Path) -> dict:
    return json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))


def _our_commands(settings: dict) -> list[str]:
    return [
        h["command"]
        for groups in settings.get("hooks", {}).values()
        for g in groups
        for h in g["hooks"]
        if "hook" in h["command"] and "agent" in h["command"]
    ]


def test_bundled_skill_matches_repo_skill():
    repo_copy = (PROJECT / "skills" / "agent-sync" / "SKILL.md").read_text(encoding="utf-8")
    assert installer.bundled_skill_text() == repo_copy


def test_install_sets_everything_up(target, capsys):
    assert cli.main(["install", "--target", str(target)]) == 0
    assert (target / ".claude" / "skills" / "agent-sync" / "SKILL.md").exists()
    assert (target / ".claude" / "coordination" / "state.sqlite").exists()
    assert ".claude/coordination/" in (target / ".gitignore").read_text(encoding="utf-8")
    settings = _settings(target)
    assert set(settings["hooks"]) == set(installer.HOOK_EVENTS)
    pre = settings["hooks"]["PreToolUse"][0]
    assert "Bash" in pre["matcher"] and "NotebookEdit" in pre["matcher"]


def test_install_is_idempotent(target):
    cli.main(["install", "--target", str(target)])
    cli.main(["install", "--target", str(target)])
    assert len(_our_commands(_settings(target))) == len(installer.HOOK_EVENTS)
    gitignore = (target / ".gitignore").read_text(encoding="utf-8")
    assert gitignore.count(".claude/coordination/") == 1


def test_install_upgrades_old_entries_and_keeps_user_hooks(target):
    old = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Edit|Write|MultiEdit",
                 "hooks": [{"type": "command", "command": "agent-sync hook pre-tool-use"}]},
                {"matcher": "Bash",
                 "hooks": [{"type": "command", "command": "./my-guard.sh"}]},
            ],
            "Stop": [
                {"matcher": "",
                 "hooks": [{"type": "command",
                            "command": "python .claude/skills/agent-sync/scripts/agent-sync hook stop"}]},
            ],
        },
        "permissions": {"allow": ["Bash(ls)"]},
    }
    (target / ".claude").mkdir()
    (target / ".claude" / "settings.json").write_text(json.dumps(old), encoding="utf-8")
    cli.main(["install", "--target", str(target)])
    settings = _settings(target)
    assert settings["permissions"] == {"allow": ["Bash(ls)"]}
    commands = _our_commands(settings)
    assert len(commands) == len(installer.HOOK_EVENTS)  # old entries replaced
    pre_cmds = [h["command"] for g in settings["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert "./my-guard.sh" in pre_cmds


def test_install_local_and_mcp(target):
    cli.main(["install", "--target", str(target), "--local", "--mcp"])
    assert (target / ".claude" / "settings.local.json").exists()
    assert not (target / ".claude" / "settings.json").exists()
    mcp = json.loads((target / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["agent-sync"]["args"][-1] == "mcp"


def test_install_refuses_invalid_settings_json(target):
    (target / ".claude").mkdir()
    (target / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
    assert cli.main(["install", "--target", str(target)]) != 0
    assert (target / ".claude" / "settings.json").read_text(encoding="utf-8") == "{not json"


def test_uninstall_removes_only_ours(target):
    (target / ".claude").mkdir()
    (target / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"Stop": [{"matcher": "", "hooks": [
            {"type": "command", "command": "./notify.sh"}]}]}}),
        encoding="utf-8",
    )
    cli.main(["install", "--target", str(target), "--mcp"])
    assert cli.main(["uninstall", "--target", str(target)]) == 0
    settings = _settings(target)
    assert settings == {"hooks": {"Stop": [{"matcher": "", "hooks": [
        {"type": "command", "command": "./notify.sh"}]}]}}
    assert not (target / ".claude" / "skills" / "agent-sync").exists()
    assert "agent-sync" not in json.loads((target / ".mcp.json").read_text())["mcpServers"]
    assert (target / ".claude" / "coordination").exists()  # data kept without --purge


def test_uninstall_purge_deletes_data(target):
    cli.main(["install", "--target", str(target)])
    cli.main(["uninstall", "--target", str(target), "--purge"])
    assert not (target / ".claude" / "coordination").exists()


def test_doctor_fails_without_hooks(target, capsys):
    assert cli.main(["doctor", "--target", str(target)]) == 1
    assert "agent-sync install" in capsys.readouterr().out


def test_doctor_passes_after_install(target, capsys, monkeypatch):
    monkeypatch.setattr(installer, "_command_runs", lambda command: True)
    cli.main(["install", "--target", str(target)])
    capsys.readouterr()
    assert cli.main(["doctor", "--target", str(target), "--json"]) == 0
    checks = {c["name"]: c["level"] for c in json.loads(capsys.readouterr().out)}
    assert checks["hooks"] == "ok"
    assert checks["gitignore"] == "ok"


def test_doctor_flags_unstartable_hook_and_narrow_matcher(target, capsys):
    cli.main(["install", "--target", str(target)])
    path = target / ".claude" / "settings.json"
    settings = _settings(target)
    group = settings["hooks"]["PreToolUse"][0]
    group["matcher"] = "Edit|Write"
    group["hooks"][0]["command"] = '"/nonexistent/python" -m agent_sync hook pre-tool-use'
    path.write_text(json.dumps(settings), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["doctor", "--target", str(target), "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)
    details = " ".join(c["detail"] for c in checks if c["name"] == "hook PreToolUse")
    assert "cannot start" in details and "Bash" in details


def test_hook_command_falls_back_to_interpreter(monkeypatch):
    monkeypatch.setattr(installer, "find_on_path", lambda *a, **k: None)
    command = installer.hook_command("stop")
    assert "-m agent_sync hook stop" in command


def test_find_on_path_ignores_cwd_and_repo(target, monkeypatch):
    fake = target / ("agent-sync.exe" if installer.os.name == "nt" else "agent-sync")
    fake.write_text("x")
    fake.chmod(0o755)
    monkeypatch.chdir(target)
    monkeypatch.setenv("PATH", f"{target}{installer.os.pathsep}.")
    assert installer.find_on_path(exclude=target) is None


def test_install_refuses_symlinked_skill_dir(target, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (target / ".claude").mkdir()
    try:
        (target / ".claude" / "skills").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this system")
    assert cli.main(["install", "--target", str(target)]) != 0
    assert list(outside.iterdir()) == []


def test_doctor_does_not_create_the_database(target, capsys):
    cli.main(["doctor", "--target", str(target), "--json"])
    assert not (target / ".claude" / "coordination" / "state.sqlite").exists()
    checks = {c["name"]: c["level"] for c in json.loads(capsys.readouterr().out)}
    assert checks["database"] == "warn"


def _fake_plugin(tmp_path, monkeypatch, text):
    install = tmp_path / "plugin-cache" / "agent-sync" / "1"
    install.mkdir(parents=True)
    (install / "SKILL.md").write_text(text, encoding="utf-8")
    record = tmp_path / "installed_plugins.json"
    record.write_text(json.dumps(
        {"version": 2, "plugins": {"agent-sync@m": [{"installPath": str(install)}]}}
    ), encoding="utf-8")
    monkeypatch.setattr(installer, "installed_plugins_file", lambda: record)


def test_doctor_accepts_the_skill_from_a_plugin(target, tmp_path, monkeypatch, capsys):
    _fake_plugin(tmp_path, monkeypatch, installer.bundled_skill_text())
    cli.main(["doctor", "--target", str(target), "--json"])
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)}
    assert checks["skill"]["level"] == "ok"
    assert "plugin" in checks["skill"]["detail"]


def test_doctor_flags_a_stale_plugin_skill(target, tmp_path, monkeypatch, capsys):
    _fake_plugin(tmp_path, monkeypatch, "old skill")
    cli.main(["doctor", "--target", str(target), "--json"])
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)}
    assert checks["skill"]["level"] == "warn"
