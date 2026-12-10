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
* It never tries to out-guess the shell where guessing wrong would *hide* a
  write. Heredoc bodies, for example, are scanned as if they were commands:
  ``rm x`` inside a heredoc can cause a spurious block, but no quoting or
  comment trick can make a real command look like heredoc data. An unclosed
  quote is closed before lexing so the commands before it are still seen.
* Where a guess could only *add* a write (option parsing, PowerShell
  parameters), it errs towards missing one, to keep harmless commands usable.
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


_WORD_START = " \t\n;&|()<>"


def _prepare_posix(command: str) -> str:
    """Drop comments and replace bash ``$'...'`` strings with a placeholder word.

    ``shlex`` does not know ANSI-C quoting, where ``\\'`` is an escaped quote:
    ``echo $'it\\'s'; rm a.py`` would otherwise lex as one long quoted string and
    hide the ``rm``. Comments are removed here, keeping their newline:
    ``shlex``'s own comment handling swallows the newline and would glue the
    next command onto the commented one. Linear, using bash's quote rules.
    """
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = None
        elif quote == '"':
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(command[i + 1])
                i += 1
            elif ch == '"':
                quote = None
        elif ch == "\\":
            out.append(command[i:i + 2])
            i += 2
            continue
        elif ch == "#" and (i == 0 or command[i - 1] in _WORD_START):
            end = command.find("\n", i)
            i = n if end < 0 else end  # keep the newline itself
            continue
        elif ch == "$" and command.startswith("'", i + 1):
            j = i + 2
            while j < n and command[j] != "'":
                j += 2 if command[j] == "\\" else 1
            if j >= n:  # unterminated: leave it for the quote-closing retry
                out.append(command[i:])
                break
            out.append("_ansi_c_string_")
            i = j + 1
            continue
        else:
            if ch in "'\"":
                quote = ch
            out.append(ch)
        i += 1
    return "".join(out)


_PS_WORD_START = " \t\n;&|(){}"
# PowerShell also accepts typographic quotes as string delimiters.
_PS_SINGLE = "'\u2018\u2019\u201a\u201b"
_PS_DOUBLE = '"\u201c\u201d\u201e'
_PS_QUOTES = _PS_SINGLE + _PS_DOUBLE


def _shlex_word(text: str) -> str:
    """*text* as one word that ``shlex`` (POSIX, no escape char) reads back verbatim."""
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _ps_read_string(command: str, i: int) -> tuple[str, int] | None:
    """Read the PowerShell string opening at *i*: (its text, index after it).

    Handles doubled quotes, backtick escapes and ``$( ... )`` subexpressions
    (whose own strings do not end the outer one). ``None`` if unterminated.
    """
    single = command[i] in _PS_SINGLE
    closers = _PS_SINGLE if single else _PS_DOUBLE
    body: list[str] = []
    depth = 0
    j, n = i + 1, len(command)
    while j < n:
        c = command[j]
        if not single and c == "`" and j + 1 < n:
            body.append(command[j + 1])
            j += 2
            continue
        if not single and command.startswith("$(", j):
            depth += 1
            body.append("$(")
            j += 2
            continue
        if depth:
            if command.startswith("<#", j):  # block comment inside the subexpression
                end = command.find("#>", j + 2)
                if end < 0:
                    return None
                j = end + 2
                continue
            if c == "#" and command[j - 1] in _PS_WORD_START:  # line comment
                end = command.find("\n", j)
                if end < 0:
                    return None
                j = end
                continue
            if c in _PS_QUOTES:  # a nested string inside the subexpression
                inner = _ps_read_string(command, j)
                if inner is None:
                    return None
                body.append(inner[0])
                j = inner[1]
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            body.append(c)
            j += 1
            continue
        if c in closers:
            if j + 1 < n and command[j + 1] in closers:  # doubled quote
                body.append(c)
                j += 2
                continue
            return "".join(body), j + 1
        body.append(c)
        j += 1
    return None


def _prepare_powershell(command: str) -> str:
    """Rewrite PowerShell quoting and comments into what ``shlex`` reads the same way.

    Strings (with doubled quotes, backtick escapes, typographic quotes and
    ``$( ... )`` subexpressions) become single words that ``shlex`` reads back
    verbatim; ``#`` and ``<# ... #>`` comments are removed with their newlines
    kept; a backtick outside a string escapes the next character, which is
    emitted quoted so it can never act as a quote or operator. Linear apart
    from nesting. An unterminated string is left raw for the closing retry;
    :func:`write_targets` also reads the command with quotes ignored, so
    nothing a string-modelling mistake swallows goes unchecked.
    """
    out: list[str] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch in _PS_QUOTES:
            read = _ps_read_string(command, i)
            if read is None:
                out.append(command[i:])
                break
            out.append(_shlex_word(read[0]))
            i = read[1]
            continue
        if command.startswith("<#", i):
            end = command.find("#>", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue
        if ch == "#" and (i == 0 or command[i - 1] in _PS_WORD_START):
            end = command.find("\n", i)
            i = n if end < 0 else end  # keep the newline itself
            continue
        if ch == "`" and i + 1 < n:
            nxt = command[i + 1]
            out.append(" " if nxt == "\n" else _shlex_word(nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _ps_quotes_ignored(command: str) -> str:
    """The command with every quote character blanked and backticks dropped."""
    return command.translate({ord(q): " " for q in _PS_QUOTES} | {ord("`"): None})


def _lex(command: str, *, powershell: bool, prepare: bool = True) -> list[str]:
    """Tokenize with operators split out and quotes respected; [] if unparsable."""
    if prepare:
        try:
            command = _prepare_powershell(command) if powershell else _prepare_posix(command)
        except RecursionError:
            pass  # absurdly deep nesting: lex it raw; never let the hook crash open
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""  # comments were removed above, keeping their newlines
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
        retry.commenters = ""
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
    # Two readings, united. The whole command keeps multi-line strings and cd
    # state intact; the line-by-line reading makes sure a quote that the
    # lexer thinks is open (an apostrophe in a heredoc body or a comment, a
    # quoting rule it gets wrong) cannot hide a command on another line. The
    # union can only add targets, so a wrong reading blocks, it never hides.
    whole = _lex(command, powershell=powershell)
    by_line: list[str] = []
    for line in command.split("\n"):
        by_line.extend(_lex(line, powershell=powershell))
        by_line.append("\n")
    found = _targets(whole, powershell=powershell) + _targets(by_line, powershell=powershell)
    if powershell:
        # PowerShell strings have more rules than are modelled above; a third
        # reading with quotes ignored leaves no string to hide a command in.
        # Comments are kept as words there (blocking, not hiding).
        # A cd seen only here may sit inside a string, so this reading never
        # leaves the starting directory: it only adds possible directories.
        raw = _lex(_ps_quotes_ignored(command), powershell=True, prepare=False)
        found += _targets(raw, powershell=True, narrow=False)
    seen: set[str] = set()
    unique: list[str] = []
    for target in found:
        target = target.strip()
        if not _usable(target) or target in seen:
            continue
        seen.add(target)
        unique.append(target)
    return unique


def _targets(tokens: list[str], *, powershell: bool, narrow: bool = True) -> list[str]:
    """Write targets in one token stream, with relative paths resolved past cd."""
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
                certain = narrow and sep in ("&&", ";", "\n") and len(moved) == len(dirs)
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
    return found
