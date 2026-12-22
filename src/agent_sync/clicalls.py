"""Find ``agent-sync`` calls in a Bash command that use the wrong agent id.

Claude Code tells hooks which subagent runs a tool, but the subagent's shell only
gets the *session* id, so its ``agent-sync lock`` would be recorded for the parent
session. The ``PreToolUse`` hook uses this module to catch such a call and print it
again with the right id.

When in doubt, let the command run: a missed call acts as the parent session, while
a false match would stop a harmless command. So ``grep "agent-sync lock"`` is not a
call, heredoc bodies are skipped, and an id given as a shell variable is trusted.
(:mod:`agent_sync.shellwrites` does the reverse and blocks when unsure.)

PowerShell is not covered. The corrected command would have to set
``$env:AGENT_SYNC_ID``, and Claude Code can refuse commands that change environment
variables. The subagent would then have no lock at all.
"""

from __future__ import annotations

import re

from . import shellwrites

# Subcommands that record or compare the owner of a lock or a task.
OWNER_COMMANDS = {"lock", "unlock", "renew", "append", "claim-task", "claim-next"}

_VAR = "AGENT_SYNC_ID"
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
# Shell keywords that may precede a command in the same segment.
_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "("}
_PROGRAM = re.compile(r"(^|[\\/])agent-sync(\.exe|\.cmd)?$", re.IGNORECASE)
_PYTHON = re.compile(r"(^|[\\/])(python[\d.]*|py)(\.exe)?$", re.IGNORECASE)
_LITERAL_ID = re.compile(r"""(?<![\w$])(AGENT_SYNC_ID=)(['"]?)[\w.-]+\2""")


def _subcommand(words: list[str]) -> str | None:
    """The agent-sync subcommand *words* runs, or ``None`` if it is not a call."""
    if not words:
        return None
    if _PROGRAM.search(words[0]):
        args = words[1:]
    elif _PYTHON.search(words[0]) and words[1:3] == ["-m", "agent_sync"]:
        args = words[3:]
    elif _PYTHON.search(words[0]) and len(words) > 1 and _PROGRAM.search(words[1]):
        args = words[2:]
    else:
        return None
    if "-h" in args or "--help" in args:
        return None
    return args[0] if args else None


def _split_leading(words: list[str]) -> tuple[list[str], str | None]:
    """Drop keywords, prefixes and assignments; also return an inline agent id."""
    inline: str | None = None
    i = 0
    while i < len(words):
        word = words[i]
        match = _ASSIGNMENT.match(word)
        if match:
            if match.group(1) == _VAR:
                inline = match.group(2)
        elif word not in _KEYWORDS and word not in shellwrites._PREFIXES:
            break
        i += 1
    rest = words[i:]
    if rest and rest[0].startswith("("):  # subshell: `(agent-sync lock f)`
        rest = [rest[0].lstrip("("), *rest[1:]]
    return rest, inline


def _before_heredoc_body(tokens: list[str]) -> list[str]:
    seen = False
    for i, token in enumerate(tokens):
        if token == "<<":
            seen = True
        elif seen and shellwrites._is_operator(token) and "\n" in token:
            return tokens[:i]
    return tokens


def misidentified(command: str, agent_id: str) -> bool:
    """True if *command* runs an ``OWNER_COMMANDS`` call with an id other than *agent_id*."""
    tokens = _before_heredoc_body(shellwrites._lex(command, powershell=False))
    current: str | None = None  # set by `export` for later commands
    for words, _redirects, _sep in shellwrites._segments(tokens):
        if words[:1] == ["export"]:
            for word in words[1:]:
                if word.startswith(f"{_VAR}="):
                    current = word.partition("=")[2]
            continue
        if words[:1] == ["unset"] and _VAR in words:
            current = None
            continue
        rest, inline = _split_leading(words)
        if _subcommand(rest) not in OWNER_COMMANDS:
            continue
        used = current if inline is None else inline
        if used is not None and ("$" in used or "`" in used):
            continue  # the value is only known to the shell
        if used != agent_id:
            return True
    return False


def with_agent_id(command: str, agent_id: str) -> str | None:
    """Return *command* changed to act as *agent_id*, or ``None`` if none works.

    Only the id is added or replaced, so the original quoting stays intact. Each
    candidate is checked with :func:`misidentified`.
    """
    text = command.strip()
    candidates = [f"{_VAR}={agent_id} {text}", f"export {_VAR}={agent_id}; {text}"]
    if _LITERAL_ID.search(text):
        fixed = _LITERAL_ID.sub(lambda m: f"{m[1]}{m[2]}{agent_id}{m[2]}", text)
        candidates.insert(0, fixed)
    for candidate in candidates:
        if not misidentified(candidate, agent_id):
            return candidate
    return None
