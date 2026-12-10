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
        ("cd src && echo x > a.py; ls", ["src/a.py"]),
        ("cd src && cd lib && rm x.py", ["src/lib/x.py"]),
        ("cd && rm x.py", ["x.py"]),  # unknown dir: still checked, not skipped
        ("cd src || rm x.py", ["x.py", "src/x.py"]),
        ("rm locked.py; echo 'dangling", ["locked.py"]),  # unclosed quote later on
        # Heredoc bodies are scanned as commands (fail closed, see module doc).
        ("cat <<-EOF > out.txt\n\trm a.py\n\tEOF\nrm b.py", ["out.txt", "a.py", "b.py"]),
        ("echo x \\\n<<EOF\nrm a.py\nEOF\nrm b.py", ["a.py", "b.py"]),
        ("echo $'it\\'s' <<EOF # \\\nrm a.py\nEOF", ["a.py"]),
        ("echo $'it\\'s'; rm a.py", ["a.py"]),  # ANSI-C quoting
        ("echo \"$'\" ; rm a.py", ["a.py"]),  # $' inside double quotes is literal
        ("echo hi # don't\nrm a.py", ["a.py"]),  # apostrophe in a comment
        ("echo '<<EOF'\nrm a.py", ["a.py"]),  # cd may have failed: check both
        ("cd src | true; rm x.py", ["x.py", "src/x.py"]),  # pipeline cd runs in a subshell
        ("echo \"\n<<EOF\"\nrm locked.py", ["locked.py"]),  # << inside a multi-line string
        # Opener on a line with an open quote takes effect where the command line
        # ends, not at a later unrelated <<: the body is line 2 only.
        # bash: EOF body is empty (ends on line 3), X body is empty (line 5), so
        # line 6 really runs. Deferring the EOF opener to line 4 would swallow it.
        ("cat <<EOF '\n'\nEOF\necho hi <<X\nX\nrm locked.py\nEOF", ["locked.py"]),
        ("echo \"<<EOF\"\nrm locked.py", ["locked.py"]),  # quoted << is not a heredoc
        ("cat <<EOF\nrm a.py", ["a.py"]),  # unterminated heredoc: fail closed
        ("cd src && echo x > /abs/a.py", ["/abs/a.py"]),
        ("echo x > a.py\nrm b.py", ["a.py", "b.py"]),
        ("sed -ni 's/a/b/p' f.txt", ["f.txt"]),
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
        'echo "a; rm b.py; c"',  # separators inside quotes are text
        "cat > /dev/stdout",
        "echo x | tee /dev/null",
        "perl -MFile::Basename -e 'print 1' file.pl",
        'git commit -m "> fix"',
        "find . -name x -exec cat {} \\;",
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
        ("Set-Content -Path src\\a.py -Value x", ["src\\a.py"]),
        ("Remove-Item C:\\proj\\a.py", ["C:\\proj\\a.py"]),
        # The quotes-ignored reading also checks the start directory (fail closed).
        ("Set-Location sub; Set-Content a.py x", ["sub/a.py", "a.py"]),
        ("Get-ChildItem", []),
        ("Get-Content a.txt", []),
    ],
)
def test_powershell_write_targets(command, expected):
    assert write_targets(command, powershell=True) == expected


def test_heredoc_body_is_checked_like_commands():
    assert write_targets("cat > notes.md <<'EOF'\nrm old.py\nEOF\necho done > log.txt") == [
        "notes.md",
        "old.py",
        "log.txt",
    ]


def test_parser_stays_fast_on_long_commands():
    import time

    command = "\n".join(f"echo {i} > f{i}.txt" for i in range(2000))
    started = time.perf_counter()
    assert len(write_targets(command)) == 2000
    assert time.perf_counter() - started < 2.0


def test_parser_is_linear_with_an_unbalanced_quote():
    import time

    command = "echo '\n" + "\n".join(f"x{i} <<E{i}" for i in range(5000)) + "\nrm locked.py"
    started = time.perf_counter()
    write_targets(command)
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # An apostrophe in a heredoc body must not swallow the commands after it.
        ("cat <<EOF\ndon't\nEOF\nrm locked.py", ["locked.py"]),
        ("cd src && cat <<EOF\n'\nEOF\nrm x.py", ["src/x.py"]),
        ("echo \"multi\nline\" > out.txt", ["out.txt"]),
    ],
)
def test_quote_on_one_line_cannot_hide_another(command, expected):
    assert write_targets(command) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("# don't\nRemove-Item locked.py", ["locked.py"]),
        ("<# it's #> Remove-Item locked.py", ["locked.py"]),
        ('"`"" ; Remove-Item locked.py', ["locked.py"]),  # backtick-escaped quote
        ("'it''s' ; Remove-Item locked.py", ["locked.py"]),  # doubled quote
        ("Set-Content -Path 'C:\\a b\\x.py' -Value 1", ["C:\\a b\\x.py"]),
        ("Set-Content a.py 1 # Remove-Item b.py", ["a.py"]),
        ("`' ; Remove-Item locked.py ; '", ["locked.py"]),  # escaped quote outside a string
        ("\u2018x\u2019 ; Remove-Item locked.py", ["locked.py"]),  # typographic quotes
        ('"$(Get-Date "x")" ; Remove-Item locked.py', ["locked.py"]),  # subexpression
        ("\"a\u201d ; Remove-Item locked.py ; \"", ["locked.py"]),  # mixed quote kinds
        ("Set-Content \"it's.py\" 1", ["it's.py"]),  # quote kept inside the path
        # A comment with a quote inside $( ) must not end the outer string early.
        ('"$(# "\n)" ; Remove-Item "locked file.py"', ["locked file.py"]),
        ('"$(<# " #>)" ; Remove-Item "locked file.py"', ["locked file.py"]),
        # A cd inside a string cannot move where the real write is checked.
        ("'x; cd elsewhere' ; Remove-Item locked.py", ["locked.py"]),
    ],
)
def test_powershell_quoting_and_comments(command, expected):
    # The quotes-ignored reading may add stray fragments (e.g. a path cut at a
    # space): they can only cause a spurious block. What matters is that every
    # real target is present.
    found = write_targets(command, powershell=True)
    assert set(expected) <= set(found), found


def test_deep_powershell_nesting_does_not_crash():
    command = '"$(' * 3000 + "; Remove-Item locked.py"
    assert "locked.py" in write_targets(command, powershell=True)
