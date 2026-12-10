"""Write-target detection for shell commands (Bash / PowerShell tools)."""

from __future__ import annotations

import pytest

from agent_sync.shellwrites import write_targets


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo hi > src/a.py", ["src/a.py"]),
        ("echo hi >> src/a.py", ["src/a.py"]),
        ("echo hi >src/a.py", ["src/a.py"]),
        ("make 2> build.log", ["build.log"]),
        ("cmd &> out.txt", ["out.txt"]),
        ("cat a.txt | tee b.txt", ["b.txt"]),
        ("cat a.txt | tee -a b.txt c.txt", ["b.txt", "c.txt"]),
        ("sed -i 's/a/b/' src/a.py", ["src/a.py"]),
        ("sed -i.bak -e 's/a/b/' x.py y.py", ["x.py", "y.py"]),
        ("perl -pi -e 's/a/b/' x.pl", ["x.pl"]),
        ("rm -f a.txt b.txt", ["a.txt", "b.txt"]),
        ("mv old.py new.py", ["old.py", "new.py"]),
        ("cp src/a.py dst/a.py", ["dst/a.py"]),
        ("touch new.txt", ["new.txt"]),
        ("dd if=/dev/zero of=disk.img bs=1", ["disk.img"]),
        ("cd src && echo x > a.py; ls", ["a.py"]),
        ("sudo tee /etc/hosts", ["/etc/hosts"]),
        ("FOO=1 rm a.txt", ["a.txt"]),
    ],
)
def test_posix_write_targets(command, expected):
    assert write_targets(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat a.txt",
        "grep -r foo src",
        "sed 's/a/b/' a.txt",  # not in place: writes stdout only
        "python script.py",
        "git status",
        "echo hi 2>&1",
        "echo hi > /dev/null",
        "echo 'unbalanced",
        "rm *.tmp",  # globs are not resolved
        "echo $X > $OUT",  # variables are not resolved
        "",
    ],
)
def test_commands_without_detectable_writes(command):
    assert write_targets(command) == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Set-Content -Path src/a.py -Value 'x'", ["src/a.py"]),
        ("Set-Content src/a.py 'x'", ["src/a.py"]),
        ("'x' | Out-File -FilePath log.txt", ["log.txt"]),
        ("Add-Content notes.md 'line'", ["notes.md"]),
        ("Remove-Item -Force old.txt", ["old.txt"]),
        ("Move-Item a.txt b.txt", ["a.txt", "b.txt"]),
        ("Copy-Item -Path a.txt -Destination b.txt", ["b.txt"]),
        ("Copy-Item a.txt b.txt", ["b.txt"]),
        ("echo x > out.txt", ["out.txt"]),
        ("Get-ChildItem", []),
        ("Get-Content a.txt", []),
    ],
)
def test_powershell_write_targets(command, expected):
    assert write_targets(command, powershell=True) == expected
