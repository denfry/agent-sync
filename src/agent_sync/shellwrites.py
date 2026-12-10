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


# In-place flags: sed's no-argument short options may share a cluster with -i
# (-ni, -Ei); perl's likewise (-pi, -ni). Anything after an option that takes an
# argument (-e, -M...) is that argument, so only these exact shapes count.
_SED_IN_PLACE = re.compile(r"^-[nErsuz]*i|^--in-place(=|$)")
_PERL_IN_PLACE = re.compile(r"^-[nplaswtTUWXc]*i")
_SCRIPT_FLAGS = {"-e", "--expression", "-f", "--file", "-E"}


def _sed_like_targets(words: list[str]) -> list[str]:
    """Files edited in place by ``sed -i`` / ``perl -i`` (else nothing)."""
    pattern = _PERL_IN_PLACE if words[0].rsplit("/", 1)[-1] == "perl" else _SED_IN_PLACE
    if not any(pattern.match(w) for w in words[1:]):
        return []
    has_script_flag = any(w in _SCRIPT_FLAGS for w in words[1:])
    operands: list[str] = []
    skip_next = False
    for word in words[1:]:
        if skip_next:
            skip_next = False
            continue
        if word in _SCRIPT_FLAGS:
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


_CD_COMMANDS = {"cd", "pushd", "popd", "chdir", "set-location", "sl", "push-location"}
_DEVICE_TARGETS = {"$null", "nul"}


_HEREDOC_WORD = re.compile(r"(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _scan_line(line: str, quote: str | None) -> tuple[str | None, bool, list[tuple[str, bool]]]:
    """Scan one line with POSIX quoting carried over from the previous line.

    Returns ``(quote state at end of line, command line continues on the next
    line, heredoc openers found outside quotes)``. Linear in the line length.
    """
    markers: list[tuple[str, bool]] = []
    j = 0
    n = len(line)
    while j < n:
        ch = line[j]
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == "\\":
                j += 1  # escaped character inside double quotes
            elif ch == '"':
                quote = None
        elif ch == "\\":
            j += 1  # escaped character
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (j == 0 or line[j - 1] in " \t;&|"):
            break  # comment to end of line
        elif line.startswith("<<", j) and not line.startswith("<<<", j) and (
            j == 0 or line[j - 1] != "<"
        ):
            match = _HEREDOC_WORD.match(line, j + 2)
            if match:
                markers.append((match.group(3), match.group(1) == "-"))
                j = match.end()
                continue
            j += 2
            continue
        j += 1
    trailing = len(line) - len(line.rstrip("\\"))
    continued = quote is None and trailing % 2 == 1  # an unescaped trailing backslash
    return quote, continued or quote is not None, markers


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies: their lines are data, not commands.

    One linear pass tracks quoting across lines, so a ``<<`` inside a string is
    text, and an opener takes effect only where its command line ends (after a
    multi-line quote or a backslash continuation). An unterminated heredoc keeps
    the rest of the command as commands (fail closed).
    """
    lines = command.split("\n")
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    quote: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        quote, continued, markers = _scan_line(line, quote)
        pending.extend(markers)
        if continued or not pending:
            continue
        for word, dash in pending:
            end = i
            while end < len(lines):
                candidate = lines[end].lstrip("\t") if dash else lines[end]
                if candidate.strip() == word:
                    break
                end += 1
            if end >= len(lines):
                return "\n".join(out + lines[i:])  # unterminated: keep the rest
            i = end + 1  # skip the body and its terminator
        pending = []
    return "\n".join(out)


def _lex(command: str, *, powershell: bool) -> list[str]:
    """Tokenize with operators split out and quotes respected; [] if unparsable."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    if powershell:
        lexer.escape = ""  # backslash is a path separator, not an escape
    try:
        return list(lexer)
    except ValueError:
        pass
    # An unterminated quote must not hide the complete commands before it
    # (`rm locked.py; echo '` still runs the rm). Close it and lex again; the
    # dangling text becomes one harmless word.
    for suffix in ("'", '"', "\"'", "'\""):
        retry = shlex.shlex(command + suffix, posix=True, punctuation_chars=";&|<>\n")
        retry.whitespace = " \t\r"
        retry.whitespace_split = True
        if powershell:
            retry.escape = ""
        try:
            return list(retry)
        except ValueError:
            continue
    return []


def _is_operator(token: str) -> bool:
    return bool(token) and all(c in ";&|<>\n" for c in token)


def _segments(tokens: list[str]) -> list[tuple[list[str], list[str], str]]:
    """Split tokens into simple commands: [(words, redirect targets, separator)].

    *separator* is the operator that ended the command (``""`` at the end).
    """
    result: list[tuple[list[str], list[str], str]] = []
    words: list[str] = []
    redirects: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_operator(token) and ">" in token:
            if words and words[-1].isdigit():
                words.pop()  # `2>file`: the 2 is a descriptor, not an argument
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if token.endswith("&") or target.startswith("&"):
                pass  # `>&2`, `2>&1`: duplicating a descriptor
            elif target and not _is_operator(target):
                redirects.append(target)
            i += 2
            continue
        if _is_operator(token) and "<" in token:
            i += 2  # input redirection / heredoc marker: the next word is input
            continue
        if _is_operator(token):
            if words or redirects:
                result.append((words, redirects, token))
            words, redirects = [], []
            i += 1
            continue
        words.append(token)
        i += 1
    if words or redirects:
        result.append((words, redirects, ""))
    return result


def _usable(target: str) -> bool:
    low = target.strip().lower()
    if not low or low in _DEVICE_TARGETS or low.startswith(("/dev/", "&")):
        return False
    return not any(c in target for c in "*?$`{}")


def _is_absolute(target: str) -> bool:
    return target.startswith(("/", "\\", "~")) or bool(re.match(r"^[A-Za-z]:[\\/]", target))


def _next_dir(current: str, words: list[str]) -> str | None:
    """Directory after a ``cd``-like command from *current*, or ``None`` if unknown."""
    args = [w for w in words[1:] if not w.startswith("-")]
    if words[0].lower() in ("popd",) or len(args) != 1:
        return None
    target = args[0].replace("\\", "/")
    if not _usable(target) or target.startswith("~"):
        return None
    if _is_absolute(target) or not current:
        return target
    return f"{current.rstrip('/')}/{target}"


def write_targets(command: str, *, powershell: bool = False) -> list[str]:
    """Return the file paths *command* appears to write, in order, de-duplicated.

    After a directory change (``cd src``, ``Set-Location sub``) later relative
    targets are joined onto that directory. When the new directory cannot be
    known (``cd`` alone, ``cd -``, ``popd``, variables) relative targets are kept
    as they are, so a write is still checked rather than silently skipped.
    """
    if not command or not isinstance(command, str):
        return []
    tokens = _lex(_strip_heredocs(command), powershell=powershell)
    found: list[str] = []
    # Every directory the remaining commands might run in, relative to the
    # start ("" = the starting directory). A `cd` followed by `&&`, `;` or a
    # newline moves there; after `||`, `|`, `&`, or a cd whose target is
    # unknown, both the old and the new directory stay possible.
    dirs: set[str] = {""}
    for words, redirects, sep in _segments(tokens):
        targets = list(redirects)
        stripped = _strip_prefixes(words)
        if stripped:
            if stripped[0].lower() in _CD_COMMANDS:
                moved = {d for d in (_next_dir(base, stripped) for base in dirs) if d is not None}
                certain = sep in ("&&", ";", "\n") and len(moved) == len(dirs)
                dirs = moved if certain else dirs | moved
                continue
            if powershell:
                ps = _powershell_targets(stripped)
                # PowerShell scripts often call POSIX-named aliases too (rm, cp).
                targets.extend(ps or _posix_targets(stripped))
            else:
                targets.extend(_posix_targets(stripped))
        for target in targets:
            if _is_absolute(target):
                found.append(target)
                continue
            for base in sorted(dirs):
                found.append(f"{base.rstrip('/')}/{target}" if base else target)
    seen: set[str] = set()
    unique: list[str] = []
    for target in found:
        target = target.strip()
        if not _usable(target) or target in seen:
            continue
        seen.add(target)
        unique.append(target)
    return unique
