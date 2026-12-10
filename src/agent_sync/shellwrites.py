"""Best-effort detection of files a shell command will write to.

The ``PreToolUse`` hook enforces locks on Claude Code's ``Edit``/``Write`` tools
directly, but an agent can also change a file through its ``Bash`` or
``PowerShell`` tool (``echo x > f``, ``sed -i``, ``Set-Content``...). This module
extracts the *write targets* of such a command so the hook can apply the same
lock check to them.

It is deliberately a heuristic, not a shell parser:

* It recognises the common ways a command writes a file: output redirection
  (``>``, ``>>``, ``2>``, ``&>``), ``tee``, in-place editors (``sed -i``,
  ``perl -i``), and file-mutating utilities (``rm``, ``mv``, ``cp``, ``touch``,
  ``truncate``, ``dd of=``...) plus their PowerShell cmdlet equivalents.
* It errs towards *missing* a write rather than inventing one: a false positive
  would block a harmless command, which is worse for a cooperation tool than an
  occasional miss. Commands it cannot tokenize yield no targets.
* Variables, globs, command substitution and scripts that write files
  internally (``python gen.py``) are invisible to it. Locks stay advisory.
"""

from __future__ import annotations

import re
import shlex

# Separators between simple commands. Pipes count: ``cat a | tee b`` writes b.
_SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n]|(?<![<>&0-9])&(?![>&])")

# Redirection operators, possibly glued to their target (``>out.txt``).
_REDIRECT = re.compile(r"^(?:[0-9]*|&)>>?(?:\|)?(?P<target>.*)$")

# Commands whose every non-option operand is written (created, deleted, changed).
_ALL_OPERANDS = {
    "rm", "unlink", "shred", "touch", "truncate", "mv", "chmod", "chown",
    "rmdir",
}
# Commands whose *last* operand is the destination written.
_LAST_OPERAND = {"cp", "install", "ln", "rsync"}

# PowerShell cmdlets (and common aliases) that write their -Path / first operand.
_PS_WRITERS = {
    "set-content", "add-content", "out-file", "clear-content", "remove-item",
    "new-item", "move-item", "copy-item", "rename-item", "export-csv", "tee-object",
    "sc", "ac", "del", "erase", "ri", "rm", "mi", "move", "cpi", "copy", "ni",
}

# Leading words that do not change which program runs.
_PREFIXES = {"sudo", "env", "command", "nohup", "time", "exec", "builtin", "xargs"}


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:  # unbalanced quotes etc.: give up on this segment
        return []


def _strip_prefixes(words: list[str]) -> list[str]:
    i = 0
    while i < len(words):
        word = words[i]
        if word in _PREFIXES or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            i += 1
            continue
        break
    return words[i:]


def _operands(words: list[str]) -> list[str]:
    """Non-option arguments after the command name (``--`` ends options)."""
    out: list[str] = []
    options_done = False
    for word in words[1:]:
        if not options_done and word == "--":
            options_done = True
            continue
        if not options_done and word.startswith("-") and word != "-":
            continue
        out.append(word)
    return out


def _sed_like_targets(words: list[str]) -> list[str]:
    """Files edited in place by ``sed -i`` / ``perl -i`` (else nothing)."""
    def _is_in_place(word: str) -> bool:
        if word.startswith("--"):
            return word == "--in-place" or word.startswith("--in-place=")
        # -i, -i.bak, or a short-option cluster such as -ni / -pi / -Ei.
        return word.startswith("-") and "i" in word[1:].split(".", 1)[0]

    in_place = any(_is_in_place(w) for w in words[1:])
    if not in_place:
        return []
    has_script_flag = any(w in ("-e", "--expression", "-f", "--file") for w in words[1:])
    operands: list[str] = []
    skip_next = False
    for word in words[1:]:
        if skip_next:
            skip_next = False
            continue
        if word in ("-e", "--expression", "-f", "--file"):
            skip_next = True
            continue
        if word.startswith("-"):
            continue
        operands.append(word)
    # Without -e/-f the first operand is the script itself, not a file.
    return operands if has_script_flag else operands[1:]


def _posix_targets(words: list[str]) -> list[str]:
    words = _strip_prefixes(words)
    if not words:
        return []
    name = words[0].rsplit("/", 1)[-1]
    if name in ("sed", "perl"):
        return _sed_like_targets(words)
    if name == "tee":
        return _operands(words)
    if name in _ALL_OPERANDS:
        return _operands(words)
    if name in _LAST_OPERAND:
        ops = _operands(words)
        return ops[-1:] if len(ops) >= 2 else []
    if name == "dd":
        return [w[3:] for w in words[1:] if w.startswith("of=") and len(w) > 3]
    return []


_PS_COPY = {"copy-item", "cpi", "copy"}
_PS_MOVE = {"move-item", "mi", "move"}
_PS_SWITCHES = {"-force", "-recurse", "-append", "-nonewline", "-whatif", "-confirm"}


def _powershell_targets(words: list[str]) -> list[str]:
    if not words or words[0].lower() not in _PS_WRITERS:
        return []
    cmdlet = words[0].lower()
    named: dict[str, str] = {}
    positional: list[str] = []
    i = 1
    while i < len(words):
        word = words[i]
        low = word.lower()
        if word.startswith("-") and len(word) > 1:
            if low in _PS_SWITCHES or i + 1 >= len(words):
                i += 1
            else:
                named[low] = words[i + 1]
                i += 2
            continue
        positional.append(word)
        i += 1
    source = named.get("-path") or named.get("-literalpath") or (
        positional[0] if positional else None
    )
    dest = named.get("-destination") or (
        positional[1] if len(positional) > 1 else None
    )
    if cmdlet in _PS_COPY:  # the source is only read
        return [dest] if dest else []
    if cmdlet in _PS_MOVE:  # the source disappears, the destination appears
        return [t for t in (source, dest) if t]
    target = named.get("-filepath") or source
    return [target] if target else []


def _redirect_targets(words: list[str]) -> tuple[list[str], list[str]]:
    """Split redirect targets out of *words*; return (targets, remaining words)."""
    targets: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        match = _REDIRECT.match(word)
        if match and word not in ("-", ">=") and ">" in word:
            glued = match.group("target")
            if glued:
                targets.append(glued)
            elif i + 1 < len(words):
                targets.append(words[i + 1])
                i += 1
            i += 1
            continue
        rest.append(word)
        i += 1
    # `2>&1`, `>&2`: duplicating a descriptor, not a file.
    return [t for t in targets if not t.startswith("&") and t not in ("/dev/null", "$null", "nul", "NUL")], rest


def write_targets(command: str, *, powershell: bool = False) -> list[str]:
    """Return the file paths *command* appears to write, in order, de-duplicated."""
    if not command or not isinstance(command, str):
        return []
    found: list[str] = []
    for segment in _SEGMENT_SPLIT.split(command):
        segment = segment.strip()
        if not segment:
            continue
        words = _tokens(segment)
        if not words:
            continue
        redirects, words = _redirect_targets(words)
        found.extend(redirects)
        if powershell:
            found.extend(_powershell_targets(words))
            # PowerShell scripts often call POSIX-named aliases too (rm, cp, mv).
            if not _powershell_targets(words):
                found.extend(_posix_targets(words))
        else:
            found.extend(_posix_targets(words))
    seen: set[str] = set()
    unique: list[str] = []
    for target in found:
        target = target.strip()
        if not target or target in seen or any(c in target for c in "*?$`"):
            continue
        seen.add(target)
        unique.append(target)
    return unique
