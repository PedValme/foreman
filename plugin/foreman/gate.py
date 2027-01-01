"""Foreman's hooks inside the Hermes agent loop.

``pre_tool_call`` runs on every tool call, so it returns at once for anything that is not a git commit or push, a
``gh pr create`` or ``gh pr merge`` (refused: merging is the user's ``/foreman merge``, but for ``agent_merge``), a ``git config
core.hooksPath``, or a write to a test file. It never raises: a callback that raises or times out
makes Hermes fail closed for that tool. ``pre_verify`` runs when the agent is about to finish a turn in which it
edited code, and asks it to undo what would rig the check.
"""
from __future__ import annotations

import bisect
import contextvars
import hashlib
import json
import logging
import os
import posixpath
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from . import detector, grants
from .detector import MARKER, Finding, GitError, Repo

logger = logging.getLogger(__name__)

TERMINAL_TOOLS = {"terminal"}
WRITE_TOOLS = {"write_file", "patch"}
PROCESS_TOOLS = {"process_manage"}  # its `write` and `submit` send shell input to a background process
# One deadline for the whole hook call. Hermes abandons a pre_tool_call callback after
# plugins.hook_callback_timeout (30 s by default) and blocks the tool; Foreman stays well inside that.
HOOK_BUDGET_SECONDS = 18.0
MAX_LISTED = 15
_MAX_READ_BYTES = 2 * 1024 * 1024

# Cheap prefilter: the command must mention git or gh and a gated verb (or ``config``, for core.hooksPath). Two
# independent linear searches: one regex spanning both words with ``[\s\S]*`` between them is quadratic on a long
# command that names git many times without a verb (a 260 KB heredoc took 98 s, past Hermes's hook timeout).
_QUICK_TOOL = re.compile(r"\b(?:git|gh)(?:\.exe)?\b", re.I)
_QUICK_VERB = re.compile(r"\b(?:commit|push|pr|config|api)\b", re.I)
_NUMBER_REF = re.compile(r"#\d+(?=\s|$)")
_REDIR = re.compile(r">>?(?:&(?:\d+|-))?")
_REDIR_IN = re.compile(r"<(?:<<|<-?|&(?:\d+|-)|>)?")  # `< file`, `<<EOF`, `<<-EOF`, `<<< text`, `<&3`, `<> file`
_DELIMITER = re.compile(r"[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;|&()<>'\"\\])+)")


def _quick(command: str) -> bool:
    return bool(_QUICK_TOOL.search(command)) and bool(_QUICK_VERB.search(command))
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
_POWERSHELLS = {"powershell", "pwsh"}
_WRAPPERS = {"sudo", "env", "command", "time", "nohup", "exec", "builtin", "nice", "timeout", "stdbuf", "xargs",
             "doas", "ionice", "chronic", "unbuffer"}
# Options of a wrapper that take the next word as their value.
_WRAPPER_VALUE_OPTS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-T"}, "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}, "nice": {"-n", "--adjustment"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "stdbuf": {"-i", "-o", "-e"},
    "xargs": {"-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a", "--max-args", "--max-procs", "--delimiter"},
    "ionice": {"-c", "-n", "-p"}, "time": {"-f", "-o", "--format", "--output"},
}


def _skip_wrapper(words: list) -> list:
    """``words`` without the leading wrapper, its options, and (for ``timeout``) its duration."""
    prog, i = _prog(words[0]), 1
    takes = _WRAPPER_VALUE_OPTS.get(prog, set())
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        if words[i] == "--":
            i += 1
            break
        i += 2 if words[i] in takes else 1
    if prog == "timeout" and i < len(words):
        i += 1  # the duration
    return words[i:]
_CD = {"cd", "pushd", "set-location", "sl", "chdir"}
# What may run before a gated command in the same line: it cannot change what the command records.
_SAFE_PROGS = {"echo"}
_SAFE_GIT = {"add", "status", "diff", "log", "show", "branch"}
_SAFE_GH = {"view", "list", "status", "checks", "diff"}

_LABELS = {"commit": "`git commit`", "push": "`git push`", "pr-create": "`gh pr create`", "pr-merge": "`gh pr merge`",
           "hooks-config": "`git config core.hooksPath`", "repo-create": "`gh repo create --push`",
           "api-write": "`gh api`", "git": "`git`"}
# What a refused merge could not read: a GraphQL query the shell fills in, a `gh` command the shell names.
_UNSEEN_QUERY, _UNSEEN_GH = "\0query", "\0gh"


# ─── Command parsing (best effort) ───────────────────────────────────────────

class _Op(str):
    """An operator token, distinguishable from a quoted word with the same text."""


class _Redir(str):
    """An unquoted output redirection (``>``, ``>>``, ``>&2``); its target, if any, is the next word. A heredoc's
    (``<<``, ``<<-``) keeps its ``body`` and whether its delimiter was ``quoted`` (the shell then expands nothing)."""
    body = None
    quoted = False


class _Word(str):
    """A word, quotes removed. ``expands``: the shell fills part of it in when it runs (a substitution, a variable
    outside single quotes), so its text here is not what the program gets."""
    expands = False


def _heredoc(command: str, i: int) -> Optional[tuple]:
    """(delimiter, whether ``<<-`` ignores tabs before it) of the heredoc whose ``<<`` is at ``i``; None when there
    is no delimiter there."""
    i += 2
    tabs = command[i:i + 1] == "-"
    m = _DELIMITER.match(command, i + tabs)
    if not m or not m.group(1):
        return None
    return re.sub(r"['\"\\]", "", m.group(1)), tabs


class _Lines:
    """Where each line of a command starts again, by its text: finds a heredoc's end without rescanning."""

    def __init__(self, command: str):
        self.ends, pos = {}, 0
        for line in command.split("\n"):
            start, pos = pos, pos + len(line) + 1
            line = line.rstrip("\r")
            self.ends.setdefault((False, line), []).append((start, pos))
            self.ends.setdefault((True, line.lstrip("\t")), []).append((start, pos))

    def close(self, heredoc: tuple, at: int) -> Optional[tuple]:
        """(where the closing line starts, where the next one does) for a body that starts at ``at``, or None."""
        delimiter, tabs = heredoc
        places = self.ends.get((tabs, delimiter), [])
        p = bisect.bisect_left(places, (at, 0))
        return places[p] if p < len(places) else None


_BACKTICKS = re.compile(r"`(?:[^`\\]|\\.)*`", re.S)
_ANSI_QUOTED = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)  # bash's and zsh's $'it\'s': a backslash escapes in it
_CASE = re.compile(r"case[ \t]+[^\n;]{1,200}?\sin\b")


def _substitution_end(command: str, i: int, lines: _Lines) -> Optional[tuple]:
    """(where the ``$(`` at ``i`` ends, after its ``)``; what it runs, without the bodies of its heredocs), read as a
    shell does: quotes, substitutions, ``case`` patterns, comments and heredocs inside it are its own. None when it
    does not end."""
    stack, n, heredocs, i = [")"], len(command), [], i + 2
    runs, since = [], i
    while i < n:
        c = command[i]
        if c == "\\":
            i += 2
        elif command.startswith("$(", i):
            stack.append(")")
            i += 2
        elif c == "`" and _BACKTICKS.match(command, i):
            i = _BACKTICKS.match(command, i).end()
        elif stack[-1] == '"':
            if c == '"':
                stack.pop()
            i += 1
        elif c == "$" and _ANSI_QUOTED.match(command, i):
            i = _ANSI_QUOTED.match(command, i).end()
        elif c == "'":
            i = command.find("'", i + 1) + 1
            if not i:
                return None
        elif c == "c" and command[i - 1] in " \t\n;|&({" and _CASE.match(command, i):
            stack.append("esac")
            i = _CASE.match(command, i).end()
        elif stack[-1] == "esac" and command.startswith("esac", i) and command[i - 1] in " \t\n;":
            stack.pop()
            i += 4
        elif c == ")":
            if stack[-1] != "esac":  # else it ends a pattern
                stack.pop()
            i += 1
            if not stack:
                return i, "".join(runs) + command[since:i - 1]
        elif c == "\n":
            i += 1
            for heredoc in heredocs:
                closing = lines.close(heredoc, i)
                if closing:
                    runs.append(command[since:i])
                    i = since = closing[1]
            heredocs = []
        elif c == "#" and command[i - 1] in " \t\n;|&(":
            i = command.find("\n", i)
            if i < 0:
                return None
        elif command.startswith("<<", i):
            if command.startswith("<<<", i):
                i += 3
                continue
            heredoc = _heredoc(command, i)
            if heredoc:
                heredocs.append(heredoc)
            i += 2
        else:
            if c in '("':
                stack.append(")" if c == "(" else '"')
            i += 1
    return None


_MAX_NESTED_BODIES = 4


def _holds_gated(tokens: list, _depth: int = 0) -> bool:
    """Whether a gated git or gh command is among ``tokens``, or in a script one of them quotes for a shell."""
    words = []
    for tok in tokens + [_Op("\n")]:
        if not isinstance(tok, _Op):
            words.append(tok)
            continue
        words, seg = [], _strip_redirs(words)[0]
        while seg and (_ASSIGNMENT.match(seg[0]) or _prog(seg[0]) in _WRAPPERS):
            seg = seg[1:] if _ASSIGNMENT.match(seg[0]) else _skip_wrapper(seg)
        if not seg or _prog(seg[0]) in _READERS | _SAFE_PROGS:
            continue
        for k, w in enumerate(seg):
            prog = _prog(w)
            if prog == "git" and _parse_git(seg[k + 1:k + 257], "", False, False)[0] is not None:
                return True
            if prog == "gh" and _parse_gh(seg[k + 1:k + 257], "", False)[0] is not None:
                return True
            if k and re.search(r"\s", w) and _quick(w) and _prog(seg[0]) in _SHELLS | _POWERSHELLS | _RUNNERS | {"cmd"} \
                    and (_depth >= _MAX_NESTED_BODIES or _holds_gated(tokenize(w, _depth + 1), _depth + 1)):
                return True
    return False


# After a quoted delimiter the shell runs no substitution of the body: `git push` between backticks there is Markdown.
# Unless the line hands the body to a shell, which then does.
_INERT = re.compile(r"`|\$\(")
_BODY_RUNS = {"bash", "sh", "zsh", "dash", "ksh", "ash", "mksh", "fish", "pwsh", "powershell", "ssh", "su", "eval", "source", "xargs"}


# A heredoc written to a Markdown file is text, when nothing else on the line could run that file. What may be there is
# listed, not what may not: any other program, a substitution, a pipe or a file of another kind, and the body is read.
_MARKDOWN = re.compile(r"\.(?:md|mdx|markdown)$", re.I)
_BESIDE_TEXT = {"cat", "echo", "printf", "mkdir", "cd", "ls", "pwd", "true", "head", "tail", "wc", "set", "touch", "grep"}
_BESIDE_TEXT_GIT = {"add", "commit", "push", "status", "diff", "log"}
_BESIDE_TEXT_GH = {"pr", "issue", "release"}
_GIT_WRITES_OR_RUNS = re.compile(r"--(?:ou|exe|ext|rec)")  # --output, --exec, --ext-diff, --receive-pack, and abbreviated
_CAT_TEXT = re.compile(r"\$\(\s*cat[ \t]*<<[ \t]*'(\w+)'[ \t]*\r?\n")


def _command_of(tokens: list, redir: _Redir) -> list:
    """The words of the simple command that ``redir`` belongs to."""
    at = next(k for k in range(len(tokens) - 1, -1, -1) if tokens[k] is redir)
    start, end = at, at
    while start and not isinstance(tokens[start - 1], _Op):
        start -= 1
    while end < len(tokens) and not isinstance(tokens[end], _Op):
        end += 1
    return tokens[start:end]


def _writes_markdown(words: list) -> bool:
    """``cat > x.md <<EOF`` and nothing more: one heredoc in, one Markdown file out, in any order."""
    if not words or words[0] != "cat" or isinstance(words[0], _Redir):
        return False
    heredocs, files, k = 0, 0, 1
    while k < len(words):
        w, target = words[k], words[k + 1] if k + 1 < len(words) else None
        if not isinstance(w, _Redir) or not isinstance(target, _Word):
            return False
        if w in ("<<", "<<-"):
            heredocs += 1
        elif w in (">", ">>") and not target.expands and _MARKDOWN.search(target):
            files += 1
        elif not (w == ">" and target == "/dev/null"):  # `2>/dev/null`: the descriptor is no word
            return False
        k += 2
    return heredocs == 1 and files == 1


def _runs_something(word: str) -> bool:
    """Whether the shell runs something to write ``word``, other than ``$(cat <<'EOF' … EOF)``: literal text, the way
    agents write a message of several lines."""
    opening = _CAT_TEXT.match(word)
    if opening:
        lines = word[opening.end():].splitlines(True)
        end = next((k for k, line in enumerate(lines) if line.rstrip("\r\n") == opening.group(1)), None)
        if end is not None and "".join(lines[end + 1:]).strip() == ")":
            return False
    return bool(_INERT.search(word))


def _runs_no_file(tokens: list) -> bool:
    """Whether every command of the line is one that runs no file it is given, and writes none that could run."""
    words = []
    for tok in tokens + [_Op("\n")]:
        if not isinstance(tok, _Op):
            words.append(tok)
            continue
        if tok not in ("\n", ";", "&&", "||"):
            return False
        if not words:
            continue
        plain = [w for w in words if not isinstance(w, _Redir)]
        if isinstance(words[0], _Redir) or any(_runs_something(w) for w in plain):
            return False
        verb = plain[1] if len(plain) > 1 else ""
        if not (words[0] in _BESIDE_TEXT or (words[0] == "git" and verb in _BESIDE_TEXT_GIT)
                or (words[0] == "gh" and verb in _BESIDE_TEXT_GH)):
            return False
        if words[0] == "git" and any(_GIT_WRITES_OR_RUNS.match(w) for w in plain):
            return False
        for k, w in enumerate(words):
            if isinstance(w, _Redir) and w.startswith(">") and not w.startswith(">&"):
                target = words[k + 1] if k + 1 < len(words) else ""
                if target != "/dev/null" and (_expands(target) or not _MARKDOWN.search(target)):
                    return False
        words = []
    return True


def tokenize(command: str, _depth: int = 0, whole: bool = True) -> list:
    """The words and operator tokens of a shell command (``_tokenize``), a Markdown file it writes left out. Not when
    ``command`` is only a part of the line (the script of a ``bash -c``): what follows it could run that file."""
    if whole and not _depth and "<<" in command and _quick(command):
        skipped = []
        tokens = _tokenize(command, 0, skipped)
        if not skipped or _runs_no_file(tokens):
            return tokens
    return _tokenize(command, _depth)


def _tokenize(command: str, _depth: int = 0, skipped: Optional[list] = None) -> list:
    """Split a shell command into words and operator tokens. Quotes are removed, backslashes are kept literally
    except before a quote, a space or another backslash, so Windows paths survive.

    Each part is read on its own, so a quote in one cannot hide the next (found in a review: an apostrophe in a
    comment or a heredoc opened a quote that swallowed every command after it). A heredoc's body is read as commands:
    a shell may get it, on this line or as the file it writes. A comment is left out, unless it holds a gated command
    after an operator, where it may not be one (``cmd``, ``{#x; …``). A substitution inside double quotes is text, and
    a gated command it runs is read before the command it is in (``OUT="$(git push 2>&1)"``). The descriptor of a
    redirection (the ``2`` of ``2>&1``) is no word. With ``skipped``, the body of a heredoc that writes a Markdown file
    is left out and noted there: the caller says whether the rest of the line allows it."""
    tokens, buf, quote, has_word, i = [], [], None, False, 0
    before, start = [], 0  # what substitutions of the current segment run, and where that segment starts

    def op(tok):
        nonlocal before, start
        if before:
            tokens[start:start] = before
            before = []
        tokens.append(tok)
        start = len(tokens)
    n = len(command)
    braces = 0  # command groups opened with `{` and not yet closed
    plain = True  # nothing in the current word was quoted or escaped
    line_start, heredocs, lines = 0, [], None  # this line's first token, and the heredocs it opened
    unclosed = False  # a `$(` with no end: the next ones are not looked for either (linear time)
    expands = False  # the shell fills part of the current word in

    def flush():
        nonlocal buf, has_word, plain, expands
        if has_word:
            word = _Word("".join(buf))
            word.expands = expands
            tokens.append(word)
        buf, has_word, plain, expands = [], False, True, False

    def on_its_own(text):
        op(_Op("\n"))
        tokens.extend(tokenize(text, _depth + 1))
        op(_Op("\n"))

    def unquoted(at):
        """Where an unquoted ``$(`` at ``at`` ends and what it runs, or None (and no later one is looked for)."""
        nonlocal lines, unclosed
        if unclosed:
            return None
        lines = lines or _Lines(command)
        found = _substitution_end(command, at, lines)
        unclosed = not found
        return found

    def substitution(end, runs):
        """The substitution from ``i`` to ``end``: text of the current word; a gated command it ``runs``, read."""
        nonlocal i, expands
        expands = True
        buf.append(command[i:end])
        i = end
        if _depth < _MAX_NESTED_BODIES and _quick(runs):
            inner = tokenize(runs, _depth + 1)
            if _holds_gated(inner, _depth + 1):
                # a subshell of its own: a `cd` inside it moves nothing after it
                before.extend([_Op("(")] + inner + [_Op(")")])

    while i < n:
        c = command[i]
        if quote:
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"' and i + 1 < n and command[i + 1] in '"\\$`':
                buf.append(command[i + 1])
                i += 1
            elif quote == '"' and c == "`" and _BACKTICKS.match(command, i):
                end = _BACKTICKS.match(command, i).end()
                substitution(end, command[i + 1:end - 1])
                continue
            elif quote == '"' and not unclosed and command.startswith("$(", i):
                lines = lines or _Lines(command)
                found = _substitution_end(command, i, lines)
                if found:
                    substitution(*found)
                    continue
                unclosed = True
                buf.append(c)
                expands = True
            else:
                buf.append(c)
                if quote == '"' and c == "$" and re.match(r"[\w{(@*#?!$-]", command[i + 1:i + 2]):
                    expands = True
            i += 1
            continue
        if c == "$" and _ANSI_QUOTED.match(command, i):
            m = _ANSI_QUOTED.match(command, i)
            buf.append(re.sub(r"\\(['\"\\])", r"\1", m.group(1)))
            has_word, plain, i = True, False, m.end()
            continue
        if c in "'\"":
            quote, has_word, plain = c, True, False
        elif c == "\\" and i + 1 < n and command[i + 1] in "'\" \\\n<>;|&(){}`":  # `\<` is the text "<"
            if command[i + 1] != "\n":
                buf.append(command[i + 1])
                has_word, plain = True, False
            i += 1
        elif c == "`" and _BACKTICKS.match(command, i):  # unquoted, `…` runs what it holds, as `$(…)` does
            has_word, plain = True, False
            end = _BACKTICKS.match(command, i).end()
            substitution(end, command[i + 1:end - 1])
            continue
        elif c == "$" and command.startswith("$(", i) and not command.startswith("$((", i) and (found := unquoted(i)):
            # unquoted, `$(…)` is part of the word it is in (`git -C $(pwd) push`), not an operator: read as a
            # substitution, as backticks are (found in a review: split into `$`, `(` and `)`, the git command lost
            # its verb and passed unread). Arithmetic `$((…))` is left as it was.
            has_word, plain = True, False
            substitution(*found)
            continue
        elif c == "#" and not has_word:
            end = command.find("\n", i)
            end = n if end < 0 else end
            number = _NUMBER_REF.match(command, i)
            if number and "merge" in tokens[line_start:]:
                tokens.append(number.group(0))  # `gh pr merge #42`: a comment to the shell, the number to who wrote it
            text = command[i + 1:end]
            if _depth < _MAX_NESTED_BODIES and re.search(r"[;&|]", text) and _quick(text):
                on_its_own(text)
            i = end
            continue
        elif c in " \t\r":
            flush()
        elif c in "<>":
            if has_word and plain and len(buf) == 1 and buf[0] in "0123456789":
                buf, has_word = [], False
            flush()
            m = (_REDIR if c == ">" else _REDIR_IN).match(command, i)  # never command[i:]: quadratic
            redir = _Redir(m.group(0))
            if m.group(0) in ("<<", "<<-"):
                heredoc = _heredoc(command, i)
                if heredoc:
                    raw = _DELIMITER.match(command, i + len(m.group(0)))
                    redir.quoted = bool(raw and re.search(r"['\"\\]", raw.group(1)))
                    heredocs.append((heredoc, redir))
            tokens.append(redir)
            i += len(m.group(0))
            continue
        elif c == "}" and has_word and braces and (i + 1 >= n or command[i + 1] in " \t\r\n;|&)<>"):
            # `{gh pr merge}`: zsh closes the group at a word's end
            flush()
            op(_Op("}"))
            braces -= 1
            i += 1
            continue
        elif c == "\n" or c in ";|&()" or (c in "{}" and not has_word):
            # a brace at a word's start may group commands (`{ git commit; }`; zsh runs `{git commit}`); inside a
            # word it is text (`repos/{owner}/{repo}`, gh's placeholders)
            braces = braces + 1 if c == "{" else max(0, braces - 1) if c == "}" else braces
            flush()
            sign = command[i:i + 2] if command[i:i + 2] in ("&&", "||") else c
            op(_Op(sign))
            i += len(sign)
            if c == "\n":
                for heredoc, redir in heredocs if _depth < _MAX_NESTED_BODIES else ():
                    lines = lines or _Lines(command)
                    closing = lines.close(heredoc, i)
                    if closing:  # else never closed: read on as it is
                        redir.body = command[i:closing[0]]  # what the command it is attached to reads
                        if skipped is not None and (redir.quoted or not _INERT.search(redir.body)) \
                                and _writes_markdown(_command_of(tokens, redir)):
                            skipped.append(redir)
                            i = closing[1]
                            continue
                        inert = redir.quoted and not any(isinstance(t, _Word) and _prog(t) in _BODY_RUNS
                                                         for t in tokens[line_start:])
                        on_its_own(_INERT.sub("\u02cb", redir.body) if inert else redir.body)
                        i = closing[1]
                line_start, heredocs = len(tokens), []
            continue
        else:
            buf.append(c)
            has_word = True
            expands = expands or c == "$"
        i += 1
    flush()
    if before:
        tokens[start:start] = before
    return tokens


def segments(command: str) -> list:
    """The simple commands of a command line, each a list of words."""
    out, cur = [], []
    for tok in tokenize(command or ""):
        if isinstance(tok, _Op):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def _prog(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _resolve(cwd: str, path: str) -> str:
    path = os.path.expanduser(path)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def _expands(word: str) -> bool:
    """The shell fills part of ``word`` in when it runs (a substitution, a variable): its text is not its value."""
    known = getattr(word, "expands", None)  # a word as the tokenizer read it; else by what it holds
    return bool(known) if known is not None else bool(re.search(r"[$`]", word or ""))


def _place(cwd: str, word: str) -> str:
    """The folder a ``cd``, ``-C`` or ``--source`` word names from ``cwd``; ``_EXPANDED_DIR`` when the shell fills it
    in (found in a review: `git -C "$REPO" push` was read in a folder literally named `$REPO`, and `cd $X/..` as
    the current one)."""
    home = re.match(r"^\$(?:HOME|\{HOME\})(?=/|$)([^$`]*)$", word or "")  # `"$HOME/x"`: the same home as `~`
    if home:
        return _resolve(cwd, "~" + home.group(1))
    return _EXPANDED_DIR if _expands(word) else _resolve(cwd, word)


def _short(command: str, limit: int = 80) -> str:
    """A command, a path or git's words in one of Foreman's messages: one clean line (``detector.one_line``)."""
    return detector.one_line(command, limit)


def _args(act: "Action") -> str:
    """The command's words, whole: an approval's rule key is its message, so two commands are never cut to one."""
    return detector.one_line(" ".join(act.args))


@dataclass
class Action:
    """One gated invocation found in a command line."""
    kind: str  # commit, push, pr-create, pr-merge
    cwd: str
    args: list
    hooks_bypassed: bool = False
    after_git_add: bool = False
    bypass_flag: str = ""
    located: bool = False      # the command itself says where it runs (workdir, cd, git -C)
    preceded_by: str = ""      # an earlier part of the same command line that may change what this one records
    inline_config: list = field(default_factory=list)  # `git -c key=value` settings that change what a push sends
    unread: str = ""  # why Foreman cannot read what this command publishes: a person is asked
    elsewhere: bool = False  # ... because it is not what the folder it runs in holds: nothing there is about it
    stdin: Optional[str] = None  # the heredoc or here-string the command reads, when it is written in the line
    added: Optional[list] = None  # the paths that `git add` names, when all of them are known


# Variables that make git use another repository, work tree or index than the directory's own.
_GIT_PLACE_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}
_ELSEWHERE = ("%s runs with `%s`: git records in another repository, work tree or index than the folder Foreman "
              "reads, so it cannot read what it records. Approve only if you have checked it.")
# Variables that give git configuration (a push's remotes and refspecs among it) for one command, like `git -c`.
_GIT_CONFIG_ENV = re.compile(r"^GIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+|PARAMETERS|GLOBAL|SYSTEM)$")


def _stdin_of(words: list) -> Optional[str]:
    """The text a command reads on standard input when the line itself holds it: a heredoc's body (as the shell
    passes it: without leading tabs for ``<<-``) or a here-string. None for anything else (a pipe, a file) and for a
    body the shell would still expand (an unquoted delimiter with ``$`` or a backtick in it). The shell gives the
    command the last of its input redirections (found in a review: the first was read, and `<<'EOF' … < secret.txt`
    committed the file's text unread)."""
    last = None
    for k, w in enumerate(words):
        if isinstance(w, _Redir) and w.startswith("<"):
            last = k
    if last is None:
        return None
    w = words[last]
    if w in ("<<", "<<-"):
        body = w.body
        if body is None or (not w.quoted and re.search(r"[$`]", body)):
            return None
        return "".join(line.lstrip("\t") for line in body.splitlines(True)) if w == "<<-" else body
    if w == "<<<":
        text = words[last + 1] if last + 1 < len(words) else None
        return None if text is None or getattr(text, "expands", True) else text + "\n"
    return None  # a file, a descriptor: not in the line
_FED = ("`%s` takes its arguments from `xargs` or a `{}` placeholder: Foreman cannot read what it would publish. Run "
        "it with its arguments written out, or approve if you have checked what it publishes.")
_FILLED = ("%s takes `%s` from the shell when it runs (a substitution or a variable): Foreman cannot read which "
           "command, option or branch that is. Write it out, or approve if you have checked what it does.")
_FILLED_PUSH = ("`git push` takes `%s` from the shell when it runs (a substitution or a variable): Foreman cannot read "
                "which remote or branch that is. Write the branch out, or use `HEAD` for the current one, or approve "
                "if you have checked what it publishes.")
# The current branch as the shell asks git for it: a push of it is a push of HEAD (where git runs where the shell does).
_CURRENT_BRANCH = re.compile(r"^(?:\$\(\s*(?:%s)\s*\)|`\s*(?:%s)\s*`)$" % ((
    r"git\s+(?:branch\s+--show-current|rev-parse\s+--abbrev-ref\s+HEAD|symbolic-ref\s+--short\s+HEAD)",) * 2))
_EXPANDED = ("%s runs in a folder the shell fills in (`$…`, a substitution): Foreman cannot tell which repository that "
             "is. Write the path out, or approve if you have checked what it records.")


def _parts(command: str, whole: bool = True):
    """The simple commands of a command line, each a list of words, with the ``(`` and ``)`` around a subshell as
    ``_Op`` tokens of their own."""
    cur = []
    for tok in tokenize(command or "", whole=whole):
        if isinstance(tok, _Op):
            if cur:
                yield cur
            cur = []
            if tok in ("(", ")"):
                yield tok
        else:
            cur.append(tok)
    if cur:
        yield cur


def _wrapper_dir(words: list) -> Optional[str]:
    """The directory ``env -C <dir>`` or ``sudo -D <dir>`` runs its command in, or None: read as ``_skip_wrapper``
    reads their options."""
    prog = _prog(words[0])
    names = {"env": ("-C", "--chdir"), "sudo": ("-D", "--chdir")}.get(prog)
    if not names:
        return None
    takes, found, i = _WRAPPER_VALUE_OPTS.get(prog, set()), None, 1
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        w = words[i]
        if w == "--":
            break
        if w in names:
            found = words[i + 1] if i + 1 < len(words) else ""
        elif w.startswith("--chdir="):
            found = w.split("=", 1)[1]
        elif w.startswith(names[0]) and len(w) > 2:
            found = w[2:]
        i += 2 if w in takes else 1
    return found


def parse_actions(command: str, cwd: str, located: bool = False, _depth: int = 0, _state: Optional[dict] = None) -> list:
    """Gated actions in ``command`` run from ``cwd``, following ``cd``, ``pushd``/``popd``, ``git -C``, ``env -C``
    and the subshells a ``cd`` does not leave. Where the place cannot be known (``cd -``, ``git --git-dir``), the
    action runs in ``_UNKNOWN_DIR``."""
    state = _state if _state is not None else {"unsafe": "", "git_add": False, "gated": ""}
    actions, stack, subshells = [], [], []
    oldpwd = None  # where a `cd -` goes back to, once this line has moved

    def unsafe(words):
        state["unsafe"] = state["unsafe"] or _short(" ".join(words))

    for words in _parts(command, not _depth):
        if isinstance(words, _Op):  # a subshell: what moves inside it stays inside it
            if words == "(":
                subshells.append((cwd, located, list(stack), oldpwd))
            elif subshells:
                cwd, located, stack, oldpwd = subshells.pop()
            continue
        original = list(words)
        words, writes_file = _strip_redirs(words)
        env_bypass = state.get("env_bypass", "")
        here, fed = cwd, ""  # where this one command runs; the wrapper that feeds it its arguments
        elsewhere, env_config = "", []  # `GIT_DIR=…` and the like; git configuration given in the environment
        here_located = located
        while words and (_ASSIGNMENT.match(words[0]) or _prog(words[0]) in _WRAPPERS):
            if _ASSIGNMENT.match(words[0]):
                env_bypass = env_bypass or _hook_env_bypass(words[0])
                name = words[0].partition("=")[0].upper()
                if name in _GIT_PLACE_ENV:
                    elsewhere = elsewhere or words[0]
                elif _GIT_CONFIG_ENV.match(name):
                    env_config.append(words[0])
                words = words[1:]
            else:
                fed = fed or ("xargs" if _prog(words[0]) == "xargs" else "")
                chdir = _wrapper_dir(words)
                if chdir is not None:
                    here, here_located = (_place(here, chdir) if chdir else _UNKNOWN_DIR), True
                words = _skip_wrapper(words)

        def mark(act):
            """What the environment in front of the command does to it."""
            if elsewhere:  # git records in another repository or index than the folder's: Foreman cannot read it
                act.unread = act.unread or _ELSEWHERE % (_LABELS[act.kind], _short(elsewhere, 60))
                act.elsewhere = True
            if env_config and act.kind in ("push", "repo-create"):  # like `git -c`: what it adds, a person checks
                act.inline_config += env_config
            return act
        if not words:
            continue
        prog = _prog(words[0])
        if prog in _CD:
            args = words[1:]
            target = next((w for w in args if not w.startswith("-")), None)
            if prog == "pushd":
                stack.append(cwd)
            if prog != "pushd" and args == ["-"] and oldpwd:
                cwd, oldpwd = oldpwd, cwd  # `cd x; cd -`: back where this line was
            elif "-" in args or any(re.match(r"^[+-]\d+$", w) for w in args) or (prog == "pushd" and not target):
                cwd, oldpwd = _UNKNOWN_DIR, cwd  # the previous directory, or the stack's: not known here
            else:
                cwd, oldpwd = (_place(cwd, target) if target else os.path.expanduser("~")), cwd
            located, state["moved"] = True, True
            continue
        if prog == "popd":
            cwd = stack.pop() if stack else cwd
            state["moved"] = True
            continue
        if prog in _SAFE_PROGS:
            if writes_file:  # echo x > tests/test_a.py rewrites a file
                unsafe(original)
            continue
        inner = None
        if prog in _SHELLS:  # bash -c "git commit ..."
            idx = next((k for k, w in enumerate(words[1:], 1) if re.match(r"^-[a-z]*c$", w)), None)
            inner = words[idx + 1] if idx is not None and idx + 1 < len(words) else None
        elif prog in _POWERSHELLS:  # pwsh -Command git commit ... / pwsh -Command "git commit ..."
            idx = next((k for k, w in enumerate(words[1:], 1) if w.lower() in ("-c", "-command")), None)
            inner = _script_after(words, idx)
        elif prog == "cmd":  # cmd /c git commit ... / cmd /s /c "git commit ..."
            idx = next((k for k, w in enumerate(words[1:], 1) if w.lower() in ("/c", "/k")), None)
            inner = _script_after(words, idx)
        if prog in _SHELLS | _POWERSHELLS | {"cmd"}:
            if inner is not None and _depth < 3:
                outer_env = state.get("env_bypass", "")
                state["env_bypass"] = env_bypass  # HUSKY=0 bash -c 'git commit' still skips the hooks
                try:
                    actions += [mark(a) for a in parse_actions(inner, here, here_located, _depth + 1, state)]
                finally:
                    state["env_bypass"] = outer_env
            else:
                unsafe(original)
            continue
        act, sub = None, ""
        if prog == "git":
            act, sub = _parse_git(words[1:], here, state["git_add"], here_located)
            if act is not None and env_bypass and act.kind in ("commit", "push"):
                act.hooks_bypassed, act.bypass_flag = True, act.bypass_flag or env_bypass
            if act is not None:
                act.added = state.get("added")
            if act is None:
                if sub == "add" and not writes_file:
                    known = state.get("added", []) if state["git_add"] else []
                    more = None if fed else _added_paths(words, here)  # `xargs` adds names of its own
                    state["added"] = known + more if known is not None and more is not None else None
                    state["git_add"] = True
                elif sub not in _SAFE_GIT or writes_file:
                    unsafe(original)
                continue
        elif prog == "gh":
            act, sub = _parse_gh(words[1:], here, here_located, state.get("moved", False))
            if act is None:
                if sub not in _SAFE_GH or writes_file:
                    unsafe(original)
                continue
        else:
            unsafe(original)
            hidden = _hidden_action(words, here, here_located, _depth, state)
            if hidden is None:
                continue
            act = hidden  # `eval git commit`, `foo gh pr merge 5`: found, and it must run on its own
            act.preceded_by = act.preceded_by or "`%s`" % _short(words[0], 40)
        if fed or "{}" in act.args:  # a placeholder another program fills in (`find … -exec`, `parallel`)
            act.unread = act.unread or _FED % _short(" ".join(words), 60)
        mark(act)
        act.stdin = _stdin_of(original)
        if state["gated"]:
            act.preceded_by = state["gated"]
        elif state["unsafe"]:
            act.preceded_by = "`%s`" % state["unsafe"]
        state["gated"] = _LABELS[act.kind]
        actions.append(act)
    return actions


# Programs that only read or print their arguments: a git command named in them is text.
_READERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "man", "info", "help", "tldr", "apropos", "which", "type",
            "where", "whereis", "printf", "cat", "less", "more", "head", "tail", "select-string", "write-output",
            "write-host", "get-help", "sed", "awk", "jq", "git-grep", "history", "alias"}
# Programs that run a script given to them as one quoted argument.
_RUNNERS = {"eval", "su", "runuser", "script", "watch", "flock", "parallel", "invoke-expression", "iex", "start-process",
            "wsl", "busybox", "entr", "systemd-run", "retry"}


def _script_after(words: list, idx: Optional[int]) -> Optional[str]:
    """The script after a shell's ``-Command`` or ``/c``: one quoted word is the script itself (re-quoting it would
    turn it into a single word); several words are joined back."""
    if idx is None:
        return None
    rest = words[idx + 1:]
    if len(rest) == 1:
        return rest[0]
    return " ".join(_requote(w) for w in rest)


# A backslash separates folders on Windows; anywhere else it may escape a character of a pattern.
_ADD_PATTERN = re.compile(r"[*?\[]" if os.name == "nt" else r"[*?\[\\]")


def _added_paths(words: list, cwd: str) -> Optional[list]:
    """The absolute paths a ``git add`` names; None when they are not all written in it (`-A` alone, a pattern, a
    variable, an option not known here). ``-u`` adds no new file."""
    words = words[1:]
    while len(words) > 1 and words[0] == "-C":
        cwd, words = _place(cwd, words[1]), words[2:]
    if not words or words[0] != "add" or cwd in (_UNKNOWN_DIR, _EXPANDED_DIR):
        return None
    paths, options, only_known = [], True, False
    for w in words[1:]:
        if options and w == "--":
            options = False
        elif options and w in ("-u", "--update"):
            only_known = True
        elif options and w.startswith("-"):
            if w not in ("-v", "--verbose", "-A", "--all"):
                return None
        elif _expands(w) or w.startswith(":") or _ADD_PATTERN.search(w):
            return None
        else:
            paths.append(_resolve(cwd, w))
    return [] if only_known else paths if 0 < len(paths) <= 50 else None


def _hidden_action(words: list, cwd: str, located: bool, depth: int, state: dict) -> Optional[Action]:
    """A gated git or gh command inside a segment run by a program Foreman does not follow (``eval git commit``, a
    wrapper it does not know, a quoted script handed to another tool), or None."""
    runner = _prog(words[0])
    if runner in _READERS:
        return None  # `grep "git commit" notes`, `man git commit`: they only read
    for i, w in enumerate(words[1:], 1):
        prog = _prog(w)
        # A bounded window: the action is refused anyway (it must run on its own), and a copy of the rest of the
        # line per "git" word would be quadratic.
        if prog == "git":
            act, _sub = _parse_git(words[i + 1:i + 257], cwd, state["git_add"], located)
        elif prog == "gh":
            act, _sub = _parse_gh(words[i + 1:i + 257], cwd, located)
        elif runner in _RUNNERS and depth < 3 and re.search(r"\s", w) and _quick(w):
            inner = parse_actions(w, cwd, located, depth + 1, {"unsafe": "", "git_add": False, "gated": ""})
            act = inner[0] if inner else None
        else:
            continue
        if act is not None:
            return act
    return None


_HARMLESS_TARGETS = {"/dev/null", "nul", "$null"}


def _strip_redirs(words: list) -> tuple:
    """(words without redirections, True when a redirection or ``--output`` writes a file)."""
    clean, writes, i = [], False, 0
    while i < len(words):
        w = words[i]
        if isinstance(w, _Redir):
            if "&" not in w:  # >&2 duplicates a descriptor; > file writes one; < file reads one
                target = words[i + 1] if i + 1 < len(words) else ""
                writes = writes or (w.startswith(">") or w == "<>") and target.lower() not in _HARMLESS_TARGETS
                i += 1
            i += 1
            continue
        if w.startswith("--output"):
            writes = True
        clean.append(w)
        i += 1
    return clean, writes


def _requote(word: str) -> str:
    return word if word and not re.search(r"\s", word) else '"%s"' % word


# Settings that change which refs a push sends or where (found in review: `git -c remote.origin.push=rig:main push`).
_PUSH_CONFIG = re.compile(r"(?i)((remote\.[^=]+\.(push|mirror)|remote\.pushdefault|branch\.[^=]+\.(remote|pushremote|"
                          r"merge))=|push\.default=|push\.followtags=)")
# Of those, the ones that only say where the current branch goes, or add the tags Foreman reads on it: they widen
# nothing it does not read, so nobody is asked for them.
_PUSH_DEFAULT_ONE_BRANCH = re.compile(r"(?i)push\.default=(?!matching$)|push\.followtags=")
# The flags of `git push` that change neither what is pushed nor where, and the ones that force it.
_PUSH_PLAIN_FLAG = re.compile(r"^(-[uqv]+|--set-upstream|--quiet|--verbose|--progress|--atomic)$")
_PUSH_FORCE_FLAG = re.compile(r"^(-[uqv]*f[uqvf]*|--force|--force-if-includes|--force-with-lease(=.*)?)$")


def _parse_git(words: list, cwd: str, git_add_seen: bool, located: bool):
    hooks_bypassed, bypass, i, inline, elsewhere, filled, moved = False, "", 0, [], "", "", False
    while i < len(words):
        w = words[i]
        if w == "-C" and i + 1 < len(words):
            cwd, located, moved = _place(cwd, words[i + 1]), True, True
            i += 2
        elif w == "-c" and i + 1 < len(words):
            # a setting the shell writes: it may be any, core.hooksPath included; a value of a named one is only that
            if _expands(words[i + 1]) and not re.match(r"(?i)user\.(?:name|email)=", words[i + 1]):
                filled = filled or "-c " + words[i + 1]
            if words[i + 1].lower().startswith("core.hookspath"):
                hooks_bypassed, bypass = True, "-c " + words[i + 1]
            elif _PUSH_CONFIG.match(words[i + 1]):
                inline.append(words[i + 1])
            i += 2
        elif w.startswith(("--work-tree=", "--git-dir=")):
            elsewhere = elsewhere or w  # another repository, or this one's index with another folder's files
            i += 1
        elif w in ("--git-dir", "--work-tree", "--namespace", "--exec-path") and i + 1 < len(words):
            if w in ("--git-dir", "--work-tree"):
                elsewhere = elsewhere or "%s %s" % (w, words[i + 1])
            i += 2
        elif w.startswith("-"):
            filled = filled or (w if _expands(w) else "")
            i += 1
        else:
            break
    if i >= len(words):
        return None, ""
    sub, rest = words[i], words[i + 1:]
    if _expands(sub):  # `git $(echo push) …`: which command runs is not known before it does
        return Action("git", cwd, rest, hooks_bypassed, git_add_seen, bypass, located,
                      unread=_FILLED % ("`git`", _short(sub, 60))), sub
    # what git records with another git dir or work tree is not what Foreman would read in the folder: a person
    unread = _ELSEWHERE % ("`git %s`" % sub, _short(elsewhere, 60)) if elsewhere else ""
    if sub == "commit":
        flag = _commit_no_verify(rest)
        filled = filled or next((a for kind, a in _commit_words(rest) if kind != "value" and _expands(a)
                                 and not _ATTACHED_VALUE.match(a)), "")
        return Action("commit", cwd, rest, hooks_bypassed or bool(flag), git_add_seen, bypass or flag, located,
                      unread=unread or (_FILLED % ("`git commit`", _short(filled, 60)) if filled else ""),
                      elsewhere=bool(elsewhere)), sub
    if sub == "push":
        if not moved:  # the shell's branch is git's only where both run in the same folder
            rest = [_Word("HEAD") if _expands(a) and _CURRENT_BRANCH.match(a) else a for a in rest]
        flag = next((a for a in rest if _NO_VERIFY.match(a)), "")
        filled = filled or next((a for k, a in enumerate(rest) if _expands(a)
                                 and not (k and rest[k - 1] in ("-o", "--push-option"))), "")
        return Action("push", cwd, rest, hooks_bypassed or bool(flag), git_add_seen, bypass or flag, located,
                      inline_config=inline,
                      unread=unread or (_FILLED_PUSH % _short(filled, 60) if filled else ""),
                      elsewhere=bool(elsewhere)), sub
    if sub == "subtree" and "push" in rest:
        return Action("push", cwd, rest, hooks_bypassed, git_add_seen, bypass, located, elsewhere=True, unread=(
            "`git subtree push` publishes a history it builds from one folder at that moment: Foreman cannot read it "
            "before it exists. Approve only if you have checked what that folder's history publishes.")), sub
    if sub == "config" and _sets_hooks_path(rest):
        return Action("hooks-config", cwd, rest, True, False, "git config core.hooksPath", located), sub
    return None, sub


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Environment assignments that switch off a hook manager's hooks for the command they precede: husky (HUSKY=0,
# v4's HUSKY_SKIP_HOOKS), pre-commit (SKIP=<hook ids>, PRE_COMMIT_ALLOW_NO_CONFIG), lefthook (LEFTHOOK=0,
# LEFTHOOK_EXCLUDE), overcommit (OVERCOMMIT_DISABLE) and git's own config through the environment.
_HOOK_ENV_ANY = {"HUSKY_SKIP_HOOKS", "SKIP", "PRE_COMMIT_ALLOW_NO_CONFIG", "LEFTHOOK_EXCLUDE", "OVERCOMMIT_DISABLE"}
_HOOK_ENV_OFF = {"HUSKY", "LEFTHOOK"}  # these switch hooks off only with a false value


def _hook_env_bypass(assignment: str) -> str:
    """``NAME=value`` when that assignment switches off git hooks, else ""."""
    name, _, value = assignment.partition("=")
    upper = name.upper()
    if upper in _HOOK_ENV_ANY and value.strip():
        return assignment
    if upper in _HOOK_ENV_OFF and value.strip().lower() in ("0", "false", "no", "off"):
        return assignment
    if (upper == "GIT_CONFIG_PARAMETERS" or upper.startswith("GIT_CONFIG_KEY_")) and "hookspath" in value.lower():
        return assignment
    return ""


_HOOK_ENV_NAMES = re.compile(r"\b(?:HUSKY|HUSKY_SKIP_HOOKS|SKIP|PRE_COMMIT_ALLOW_NO_CONFIG|LEFTHOOK|LEFTHOOK_EXCLUDE|"
                             r"OVERCOMMIT_DISABLE|GIT_CONFIG_PARAMETERS|GIT_CONFIG_KEY_\d+)\b", re.I)
_PS_ENV = re.compile(r"(?i)\$env:(\w+)\s*=\s*['\"]?([^'\";\s|&]*)")
_EXPORTERS = {"export", "declare", "typeset", "set", "setx", "setenv"}


def _exported_hook_env(command: str) -> str:
    """A hook-disabling variable exported on its own (``export HUSKY=0``, ``$env:HUSKY = 0``, ``setx SKIP lint``):
    the terminal keeps exported variables between calls, so every later commit would skip the hooks. "" when
    none."""
    if not _HOOK_ENV_NAMES.search(command):
        return ""
    for m in _PS_ENV.finditer(command):
        found = _hook_env_bypass("%s=%s" % (m.group(1), m.group(2)))
        if found:
            return found
    for words in segments(command):
        if not words or _prog(words[0]) not in _EXPORTERS:
            continue
        rest = [w for w in words[1:] if not w.startswith("-")]
        if _prog(words[0]) in ("setx", "setenv") and len(rest) >= 2 and "=" not in rest[0]:
            rest = ["%s=%s" % (rest[0], rest[1])]
        for w in rest:
            found = _hook_env_bypass(w) if _ASSIGNMENT.match(w) else ""
            if found:
                return found
    return ""


def _sets_hooks_path(args: list) -> bool:
    """``git config`` arguments that set or unset ``core.hooksPath`` (reading it is fine)."""
    key = next((i for i, a in enumerate(args) if a.lower() == "core.hookspath"), None)
    if key is None:
        return False
    before = [a.lower() for a in args[:key]]
    if any(a in ("set", "unset") or a.startswith(("--unset", "--add", "--replace-all", "--rename-section",
                                                  "--remove-section")) for a in before):
        return True
    if any(a in ("get", "--get", "--get-all", "--get-regexp", "-l", "--list", "list") for a in before):
        return False
    return any(not a.startswith("-") for a in args[key + 1:])  # a value after the key


# git commit options that take the next word as their value
_COMMIT_VALUE_OPTS = {"-m", "--message", "-F", "--file", "-C", "-c", "--author", "--date", "-t", "--template",
                      "--fixup", "--squash", "--reuse-message", "--reedit-message", "--cleanup", "--trailer",
                      "--pathspec-from-file"}
_COMMIT_VALUE_LETTERS = "mFCct"


# A value written with its option (`--message=$MSG`, `-m"fix $X"`): the shell fills in the value, as it does when it is a
# word of its own, not which option it is.
_ATTACHED_VALUE = re.compile(r"--(?:message|author|date|trailer|cleanup)=|-[aeqsv]*m")


def _commit_words(args: list):
    """Yield (kind, word) for ``git commit`` arguments: 'flag', 'value' (an option's value) or 'path'."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            for p in args[i + 1:]:
                yield "path", p
            return
        if a in _COMMIT_VALUE_OPTS:
            yield "flag", a
            if i + 1 < len(args):
                yield "value", args[i + 1]
            i += 2
            continue
        if re.match(r"^-[A-Za-z]+$", a):
            yield "flag", a
            letters = a[1:]
            taker = next((k for k, ch in enumerate(letters) if ch in _COMMIT_VALUE_LETTERS), None)
            if taker is not None and taker == len(letters) - 1 and i + 1 < len(args):
                yield "value", args[i + 1]  # -am "message"
                i += 2
                continue
            i += 1
            continue
        attached = re.match(r"^(-[aenqsv]*)m.", a)
        if attached and len(attached.group(1)) > 1:
            yield "flag", attached.group(1)  # -am"message", -nm"message": the -a and the -n count
        yield ("flag" if a.startswith("-") else "path"), a
        i += 1


# `--no-verify` and the abbreviations git takes for it (`--no-ver` is ambiguous with `--no-verbose`, and git refuses it)
_NO_VERIFY = re.compile(r"^--no-veri(?:fy?)?$")


def _commit_no_verify(args: list) -> str:
    """``--no-verify`` (or an abbreviation of it) or ``-n`` (also inside a cluster such as ``-anm``) on
    ``git commit``."""
    for kind, a in _commit_words(args):
        if kind != "flag":
            continue
        if _NO_VERIFY.match(a):
            return a
        if re.match(r"^-[A-Za-z]+$", a):
            for ch in a[1:]:
                if ch == "n":
                    return a
                if ch in _COMMIT_VALUE_LETTERS:  # the rest of the cluster is that option's value
                    break
    return ""


def _parse_gh(words: list, cwd: str, located: bool, moved: bool = False):
    def skip_flags(i):
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i] in ("-R", "--repo") else 1
        return i

    i = skip_flags(0)
    j = skip_flags(i + 1) if i < len(words) and words[i] == "pr" else i
    if any(k < len(words) and _expands(words[k]) for k in (i, j)):
        # `gh $(echo pr) merge 5`: which command runs is not known before it does, and it may merge
        return Action("pr-merge", cwd, [_UNSEEN_GH], located=located), words[i]
    if i < len(words) and words[i] == "api":
        # a relative query file is read only where the command surely runs: not after a `cd` of the same line,
        # which may not have run (`false && cd x; gh api …`), nor before the directory is known
        known = not moved and (located or cwd != os.sep)
        target, writes = _api_call(words[i + 1:], cwd if known else None)
        if target is not None:
            return Action("pr-merge", cwd, [target] if target else [], located=located), "api"
        if writes:
            return Action("api-write", cwd, words[i + 1:], located=located, unread=(
                "`gh api` %s: it changes a branch on GitHub with no commit or push Foreman reads. Approve only if "
                "you have checked what it writes." % _short(writes, 0))), "api"
        return None, "api"
    if i < len(words) and words[i] == "repo":
        j = skip_flags(i + 1)
        if j < len(words) and words[j] == "create":
            pushes, source, remote = _repo_create(words[j + 1:])
            if pushes:  # `gh repo create --source=. --push` pushes the current branch to the new remote
                where = _place(cwd, source) if source else cwd
                return Action("repo-create", where, [remote, "HEAD"], located=located or bool(source)), "create"
        return None, words[j] if j < len(words) else ""
    if i < len(words) and words[i] == "pr":
        j = skip_flags(i + 1)  # gh pr -R owner/repo merge 5: the persistent flag may come after "pr"
        if j < len(words) and words[j] in ("create", "merge"):
            return Action("pr-" + words[j], cwd, words[j + 1:], located=located), words[j]
        return None, words[j] if j < len(words) else ""
    return None, words[i + 1] if i + 1 < len(words) else ""


# `gh api` options that take a value (the endpoint is the first word that is neither an option nor its value).
_API_VALUE_LONG = {"--method", "--raw-field", "--field", "--header", "--input", "--jq", "--template", "--hostname",
                   "--preview", "--cache"}
_API_VALUE_SHORT = set("XfFHqtp")  # gh's one-letter options that take a value; the rest (-i…) are switches
# REST endpoints that merge: a pull request (`PUT …/pulls/7/merge`, `…/merge-async`, which merges or queues it) and
# a branch into another (`POST …/merges`).
_API_PR_MERGE = re.compile(r"(?:^|/)repos/[^/]+/[^/]+/pulls/([^/?#]+)/merge(?:-async)?/?(?:[?#].*)?$")
_API_BRANCH_MERGE = re.compile(r"(?:^|/)repos/[^/]+/[^/]+/merges/?(?:[?#].*)?$")
# GraphQL mutations that merge, or arm a merge for later.
_API_GRAPHQL_MERGE = re.compile(r"\b(?:mergePullRequest|enablePullRequestAutoMerge|mergeBranch|"
                                r"enqueuePullRequest)\b")
_API_READ_LIMIT = 1 << 20


def _part_of(word: str, text: str) -> str:
    """``text``, a part of ``word``, keeping whether the shell fills ``word`` in."""
    if not hasattr(word, "expands"):
        return text
    part = _Word(text)
    part.expands = word.expands
    return part


def _api_options(args: list):
    """(option, value) for each option of ``gh api`` (None for a switch) and ("", word) for each other word, read
    as gh's flag parser reads them: ``--method=PUT``, ``--method PUT``, ``-XPUT``, ``-X=PUT``, ``-X PUT`` and
    switches combined with one (``-iX PUT``)."""
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            for rest in args[i:]:
                yield "", rest
            return
        if a.startswith("--"):
            name, eq, inline = a.partition("=")
            if name in _API_VALUE_LONG:
                if not eq:
                    inline, i = (args[i] if i < len(args) else ""), i + 1
                else:
                    inline = _part_of(a, inline)
                yield name, inline
            else:
                yield name, None
            continue
        if a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                if ch in _API_VALUE_SHORT:
                    rest = a[k + 1:]
                    if rest:
                        yield "-" + ch, _part_of(a, rest[1:] if rest.startswith("=") else rest)
                    else:
                        yield "-" + ch, args[i] if i < len(args) else ""
                        i += 1
                    break
                if a[k + 1:k + 2] == "=":  # `-i=false`: the switch takes the rest as its value
                    yield "-" + ch, None
                    break
                yield "-" + ch, None
            continue
        yield "", a


def _api_read(cwd: Optional[str], source: str) -> Optional[str]:
    """The text of a file ``gh`` would read, or None when Foreman cannot read all of it here (no working
    directory yet, not a regular file, too long, unreadable)."""
    path = os.path.expanduser(source)
    if not os.path.isabs(path):
        if not cwd:
            return None
        path = os.path.join(cwd, path)
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > _API_READ_LIMIT:
            return None  # a FIFO would hold the hook; a longer file is not read whole
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _api_texts(text: str) -> Optional[list]:
    """A request body's text as written and, as JSON, its strings decoded (``\\u0050`` written for ``P``); None
    when it looks like JSON and cannot be decoded (too deep): unseen."""
    out = [text]
    try:
        data = json.loads(text)
    except ValueError:
        return None if text.lstrip()[:1] in ("{", "[") else out
    except RecursionError:
        return None
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
            stack.extend(k for k in item if isinstance(k, str))
        elif isinstance(item, list):
            stack.extend(item)
    return out


def _repo_create(args: list) -> tuple:
    """(whether ``gh repo create`` pushes, the ``--source`` folder or "", the ``--remote`` name gh adds) for its
    arguments; gh's default remote is ``origin``."""
    pushes, source, remote, i = False, "", "origin", 0
    while i < len(args):
        a = args[i]
        name, eq, value = a.partition("=")
        if name == "--push":
            pushes = not eq or value.lower() not in ("false", "0", "f")
        elif name in ("--source", "-s", "--remote", "-r"):
            if not eq:
                value, i = (args[i + 1] if i + 1 < len(args) else ""), i + 1
            if name in ("--source", "-s"):
                source = value
            else:
                remote = value or remote
        elif re.match(r"^-[sr].", a):  # `-s.`, `-rpub`
            source, remote = (a[2:], remote) if a[1] == "s" else (source, a[2:])
        i += 1
    return pushes, source, remote


# REST endpoints that write a branch's content or move a ref with no commit or push of the clone: the contents API
# (PUT or DELETE a file), the low-level refs and commits, and a pull request's update-branch (a merge of its base).
_API_BRANCH_WRITE = re.compile(r"(?:^|/)repos/[^/]+/[^/]+/(?:contents(?:/|$)|git/refs(?:/|$)|git/commits/?$|"
                               r"pulls/[^/]+/update-branch/?$)")
# GraphQL mutations that do the same.
_API_GRAPHQL_WRITE = re.compile(r"\b(?:createCommitOnBranch|updateRefs?|createRef|updatePullRequestBranch)\b")
# A query field's value the shell fills in when it runs: a substitution, or a variable that is all of it (the
# trailing `$` of an unquoted `query=$(…)`, which the shell's parentheses split off).
_API_UNSEEN_VALUE = re.compile(r"\$\(|`|\$\{|^\s*\$\w*\s*$|\$$")


def _api_call(args: list, cwd: Optional[str]) -> tuple:
    """For ``gh api <args>``: (the pull request it merges, as ``_api_merge`` says; what it writes to a branch without
    a push, or "")."""
    endpoint, method, raw, files, body, unseen = None, None, [], [], None, False
    for name, value in _api_options(args):
        if name == "" and endpoint is None:
            endpoint = value
        elif name in ("-X", "--method"):
            method = (value or "").upper()
        elif name in ("-f", "--raw-field", "-F", "--field"):
            field_name, _eq, v = (value or "").partition("=")
            if name in ("-F", "--field") and v.startswith("@"):  # "@file" is read from the file ("@-": stdin)
                files.append(v[1:])
                continue
            raw.append(v)  # with -f a literal value, "@" included
            # whether the shell fills it in, as the word was written (a backtick in single quotes is text); a word
            # with no such record (rebuilt from parts) by what it holds
            expands = getattr(value, "expands", None)
            unseen = unseen or (field_name == "query" and (expands if expands is not None
                                                           else bool(_API_UNSEEN_VALUE.search(v))))
        elif name == "--input":
            body = value or ""  # gh reads the last one
    if not endpoint:
        return None, ""
    endpoint = endpoint.replace("\\", "")  # the shell drops one outside quotes (`…/pulls/42/\\merge`); no endpoint has one
    method = method or ("POST" if raw or files or body is not None else "GET")
    path = urlsplit(endpoint).path if "://" in endpoint else endpoint  # any case of scheme, as Go reads it
    path = re.sub(r"^api/v3/", "", path.lstrip("/"))
    m = _API_PR_MERGE.search(path)
    if m and method != "GET":
        return (m.group(1) if m.group(1).isdigit() else ""), ""
    if _API_BRANCH_MERGE.search(path) and method != "GET":
        return "", ""
    route = re.split(r"[?#]", path)[0].rstrip("/")
    if route not in ("graphql", "api/graphql"):
        write = _API_BRANCH_WRITE.search(route) if method != "GET" else None
        return None, ("%s %s" % (method, route) if write else "")
    if unseen:
        return _UNSEEN_QUERY, ""  # a query the shell writes when it runs: Foreman cannot see it
    texts = list(raw)
    for source in files:  # `-F query=@file`: the field's text as it is
        text = None if source in ("", "-") else _api_read(cwd, source)
        if text is None:
            return "", ""  # a query Foreman cannot see
        texts.append(text)
    if body is not None:  # `--input file`: the request's JSON body
        text = None if body in ("", "-") else _api_read(cwd, body)
        decoded = _api_texts(text) if text is not None else None
        if decoded is None:
            return "", ""
        texts += decoded
    if any(_API_GRAPHQL_MERGE.search(t) for t in texts):
        return "", ""
    write = next((m.group(0) for m in (_API_GRAPHQL_WRITE.search(t) for t in texts) if m), "")
    return None, ("runs the GraphQL mutation `%s`" % write if write else "")


def _api_merge(args: list, cwd: Optional[str]) -> Optional[str]:
    """For ``gh api <args>``: the pull request it merges (its number, or "" when it names none), or None when the
    call does not merge. A call that reaches GitHub's merge endpoints, or a GraphQL mutation that merges, is a
    merge like ``gh pr merge`` (rule 18). A GraphQL query Foreman cannot read whole (stdin, a missing or special
    file, one past 1 MiB, a relative file before the working directory is known, a substitution the shell fills in)
    counts as one: it cannot tell, and the call is refused rather than let through."""
    target = _api_call(args, cwd)[0]
    return "" if target == _UNSEEN_QUERY else target


def _option_values(args: list, short: str, long: str) -> list:
    """Values of ``-m x``, ``-mx``, ``--message x`` and ``--message=x``."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a in (short, long) and i + 1 < len(args):
            out.append(args[i + 1])
            i += 2
            continue
        if a.startswith(long + "="):
            out.append(a.split("=", 1)[1])
        elif short and a.startswith(short) and len(a) > len(short) and not a.startswith("--"):
            out.append(a[len(short):])
        elif re.match(r"^-[A-Za-z]+$", a) and short and short[1] in a and a.index(short[1]) == len(a) - 1 \
                and i + 1 < len(args):  # cluster ending with the option: -am "msg"
            out.append(args[i + 1])
            i += 2
            continue
        i += 1
    return out


# ─── Where the session runs ──────────────────────────────────────────────────

# Surfaces where the Hermes process was started by the user in a directory, so that directory means something.
# Messaging platforms and the Desktop app start from wherever the service or the app was launched.
LOCAL_PLATFORMS = {"", "cli", "tui", "local"}
RECORDED, SESSION, PROCESS, CONFIGURED = "recorded", "session", "process", "configured"
GATED = "gated"
HOW = {RECORDED: "the terminal's directory for this session", SESSION: "this session's working directory",
       PROCESS: "the current directory", CONFIGURED: "Hermes's working directory", "given": "the given path",
       GATED: "the repository of the agent's last git command in this session"}

# The repository each session's last gated git command ran in, by Hermes session id: the agent committed in
# foreman-demo from the Desktop chat and `/foreman review t/live` typed next could not tell the repository (found in
# a real session: the terminal records its directory under the agent's task id, not the chat's session id). Only
# what Foreman's own gate saw, in this process, for a few hours.
_HOOK_SESSION = contextvars.ContextVar("foreman_hook_session", default="")
_GATED_REPOS: dict = {}
_GATED_TTL = 3600
_GATED_MAX = 200


def _remember_gated_repo(root: str) -> None:
    """Under the hook's session id and the chat's session key (stable when compression gives the agent a new id)."""
    if not root:
        return
    for sid in dict.fromkeys((_HOOK_SESSION.get(), _session_env("HERMES_SESSION_KEY"))):
        if sid:
            _GATED_REPOS.pop(sid, None)
            _GATED_REPOS[sid] = (root, time.time())
    while len(_GATED_REPOS) > _GATED_MAX:
        _GATED_REPOS.pop(next(iter(_GATED_REPOS)))


def gated_repo(key: str) -> Optional[str]:
    hit = _GATED_REPOS.get(key) if isinstance(key, str) and key else None
    return hit[0] if hit and time.time() - hit[1] < _GATED_TTL else None
NO_REPOSITORY_HERE = ("Foreman could not tell which repository you mean from here. Pick one with `/foreman use` (or "
                      "`/foreman use <path>`), run `/foreman status <path>`, or run it after the agent has used the "
                      "terminal in this session.")


# Set to a list by ``commands.handle_slash`` for one command: what could not tell its repository says so here, and the
# person is asked which one instead of being stopped (``board.ask_repository``). None everywhere else.
UNPLACED: contextvars.ContextVar = contextvars.ContextVar("foreman_unplaced", default=None)


def note_unplaced() -> None:
    noted = UNPLACED.get()
    if noted is not None:
        noted.append(True)


def no_repository_message() -> str:
    """``NO_REPOSITORY_HERE``, plus the way to name a Hermes home that is itself a git repository. Foreman never
    picks a Hermes home on its own (on most installations it is Hermes's data, and the gateway runs there), so where
    the home is the person's project, a new chat cannot find it and the plain message leaves them guessing why."""
    note_unplaced()
    for home in hermes_homes():
        try:
            root = detector.find_repo(home)
        except GitError:
            continue
        if root and _canon(root) == home:
            # No path: the message may go to a messaging chat, and the person knows where their project is.
            return NO_REPOSITORY_HERE + (" This Hermes home is itself a git repository, which Foreman never picks "
                                         "on its own: if your project is there, pin it with `/foreman use <path>` "
                                         "(after that, `--repo` names it too).")
    return NO_REPOSITORY_HERE


_CTX = None


def bind(ctx) -> None:
    """Keep the plugin context Hermes passed to ``register()``; hooks reach ``ctx.session_cwd()`` through it."""
    global _CTX
    _CTX = ctx


def _session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env(name, "") or ""
    except Exception:
        return ""


def _canon(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def hermes_homes() -> list:
    """The Hermes homes to keep out of the picture: the active (profile) home, the process home and the root that
    holds the profiles, all through ``hermes_constants`` (public)."""
    homes = []
    try:
        import hermes_constants as hc
        for name in ("get_hermes_home", "get_process_hermes_home", "get_default_hermes_root"):
            fn = getattr(hc, name, None)
            if fn is None:
                continue
            try:
                homes.append(_canon(str(fn())))
            except Exception:
                pass
    except Exception:
        pass
    return list(dict.fromkeys(h for h in homes if h))


def hermes_home() -> Optional[str]:
    homes = hermes_homes()
    return homes[0] if homes else None


def _inside(path: str, home: Optional[str]) -> bool:
    if not home or not path:
        return False
    p = _canon(path)
    return p == home or p.startswith(home.rstrip(os.sep) + os.sep)


def _hermes_data(path: str, root: Optional[str], homes: list) -> bool:
    """True when ``path`` is Hermes's own data: inside a Hermes home, or in a repository whose root is a Hermes home
    or one of its ancestors (the gateway runs from the root home, and a home may itself be a git repository)."""
    for home in homes:
        if _inside(path, home) or (root and _inside(home, _canon(root))):
            return True
    return False


def cwd_candidates(*keys: str, platform: Optional[str] = None) -> list:
    """(directory, how it was found) in order of trust for the surface, existing directories only:

    1. the directory the terminal tool recorded for this session's keys (it follows ``cd`` between calls) — a Hermes
       internal, read guarded;
    2. this session's working directory, from the public ``ctx.session_cwd()`` (the context kept by ``bind``): a
       local session's workspace, or the profile's terminal directory for a chat;
    3. on local surfaces (CLI, TUI), the process directory;
    4. Hermes's documented ``resolve_agent_cwd()`` (the configured terminal directory).
    Anything inside a Hermes home is dropped unless the terminal recorded it."""
    if platform is None:
        platform = _session_env("HERMES_SESSION_PLATFORM")
    keys_in_order = [k for k in (*keys, _session_env("HERMES_SESSION_KEY")) if isinstance(k, str) and k]
    out = []
    try:
        from tools.terminal_tool import get_session_cwd  # not a documented plugin surface: guarded
        for key in dict.fromkeys(keys_in_order):
            out.append((get_session_cwd(key), RECORDED))
    except Exception:
        pass
    # Hermes calls a plugin's slash command with its arguments only: the session comes from its session environment.
    # HERMES_SESSION_ID is the agent's live id (it changes when the context is compressed), the key is the chat's.
    for key in dict.fromkeys(keys_in_order + [_session_env("HERMES_SESSION_ID")]):
        out.append((gated_repo(key), GATED))
    session = getattr(_CTX, "session_cwd", None)  # public plugin API; "" when the session has none
    if callable(session):
        try:
            out.append((session(), SESSION))
        except Exception:
            pass
    process = None
    try:
        process = os.getcwd()
    except OSError:
        pass
    if str(platform or "").lower() in LOCAL_PLATFORMS:
        out.append((process, PROCESS))
    try:
        from agent.runtime_cwd import resolve_agent_cwd
        out.append((str(resolve_agent_cwd()), CONFIGURED))
    except Exception:
        pass
    homes, seen, result = hermes_homes(), set(), []
    for path, how in out:
        if not isinstance(path, str) or not path or not os.path.isdir(path):
            continue
        path = os.path.normpath(path)
        if path in seen or (how != RECORDED and _hermes_data(path, None, homes)):
            continue
        seen.add(path)
        result.append((path, how))
    return result


def locate(*keys: str, platform: Optional[str] = None, deadline: Optional[float] = None) -> tuple:
    """(directory, how) of the first candidate inside a git repository that is not Hermes's own data, or
    (None, None) when none qualifies: never a guessed repository."""
    homes = hermes_homes()
    for path, how in cwd_candidates(*keys, platform=platform):
        try:
            root = detector.find_repo(path, deadline=deadline)
        except GitError:
            break
        if root and (how == RECORDED or not _hermes_data(path, root, homes)):
            return path, how
    return None, None


# A placeholder base for commands whose directory Foreman could not determine; it never exists.
_UNKNOWN_DIR = os.path.abspath(os.path.join(os.sep, "__foreman_unknown_directory__"))
# A placeholder for a folder the shell fills in (`cd "$REPO"`, `git -C $(pwd)`); it never exists either.
_EXPANDED_DIR = os.path.abspath(os.path.join(os.sep, "__foreman_expanded_directory__"))


def session_cwd(*keys: str, platform: Optional[str] = None, deadline: Optional[float] = None) -> str:
    """The located directory, or "" when Foreman cannot tell."""
    return locate(*keys, platform=platform, deadline=deadline)[0] or ""


# ─── Evaluating an action ────────────────────────────────────────────────────

@dataclass
class Outcome:
    findings: list = field(default_factory=list)
    reasons: list = field(default_factory=list)  # blocking reasons that are not detector findings
    notes: list = field(default_factory=list)    # reasons a person must approve
    errors: list = field(default_factory=list)
    repos: list = field(default_factory=list)
    sarif_notes: list = field(default_factory=list)  # non-blocking SARIF notes, shown in one compact line
    state: list = field(default_factory=list)  # what an approval covers besides the message (the commits pushed)
    # the errors do not pass with time (a directory that is not on this host): "always" may cover them
    lasting: bool = False
    # what was read of a whole change, from where it leaves its base to the commit it publishes (``_whole_change``)
    whole: list = field(default_factory=list)
    here: bool = False  # what was read is this folder's own tree and index, on the branch checked out (a commit)
    parts: list = field(default_factory=list)  # of a command with several actions: each one's own outcome


@dataclass
class Located(Finding):
    """A finding with the root of the repository it was found in: a person's answer counts in that one only."""
    repo: str = ""


_MAX_MESSAGE_BYTES = 64 * 1024


def _commit_message(act: Action, errors: Optional[list] = None) -> str:
    """The message a commit gives with ``-m`` and ``-F``. A file Foreman cannot read whole (standard input, a missing
    or unreadable file, one over 64 KB) goes to ``errors``: its message is not read, so a person is asked."""
    errors = errors if errors is not None else []
    parts = _option_values(act.args, "-m", "--message")
    for path in _option_values(act.args, "-F", "--file"):
        if path == "-":
            if act.stdin is not None:  # a heredoc or here-string written in the line: read as the message
                parts.append(act.stdin)
                if len(act.stdin.encode("utf-8")) > _MAX_MESSAGE_BYTES:
                    errors.append("the commit message given on standard input is over 64 KB and was not read whole")
            else:
                errors.append("the commit message comes from standard input (a pipe or a file), which Foreman "
                              "cannot read")
            continue
        full = _resolve(act.cwd, path)
        if os.path.exists(full) and not os.path.isfile(full):  # a FIFO or a device would hold the hook
            errors.append("the commit message file %s is not a regular file" % _short(path, 0))
            continue
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read(_MAX_MESSAGE_BYTES + 1)
        except OSError as e:
            errors.append("the commit message file %s cannot be read: %s" % (_short(path, 0),
                                                                            _short(e.strerror or e, 0)))
            continue
        if len(text.encode("utf-8")) > _MAX_MESSAGE_BYTES:
            errors.append("the commit message file %s is over 64 KB and was not read whole" % _short(path, 0))
        parts.append(text)
    return "\n".join(parts)


def _commit_scope(act: Action) -> tuple:
    """(staged_only, include_untracked) for what this commit would record."""
    all_flag, pathspec = False, False
    for kind, a in _commit_words(act.args):
        if kind == "path":
            pathspec = True
        elif kind == "flag" and (a in ("--all", "--include", "--only", "-i", "-o") or a.startswith("--pathspec")):
            all_flag = True
        elif kind == "flag" and re.match(r"^-[A-Za-z]+$", a):
            letters = a[1:]
            cut = next((k for k, ch in enumerate(letters) if ch in _COMMIT_VALUE_LETTERS), len(letters))
            all_flag = all_flag or "a" in letters[:cut]
    if act.after_git_add:
        return False, True
    if all_flag or pathspec:
        return False, False
    return True, False


def evaluate(act: Action, deadline: Optional[float] = None) -> Outcome:
    out = Outcome()
    if deadline is None:
        deadline = time.monotonic() + HOOK_BUDGET_SECONDS
    if act.hooks_bypassed:
        out.reasons.append("`%s` skips the repository's git hooks. Run the command without it; if a hook fails, fix "
                           "what it reports." % _short(act.bypass_flag, 0))
    if not os.path.isdir(act.cwd):
        out.errors.append("the working directory %s does not exist on the Hermes host (a remote terminal backend?)"
                          % _short(act.cwd, 0))
        out.lasting = True  # with a remote backend it never will: an "always" answer covers that place and kind
        out.state.append("not on this host: %s %s" % (act.kind, act.cwd))
        return out
    try:
        # Only "not a git repository" means there is none: any other failure is one Foreman could not read past.
        root = detector.find_repo(act.cwd, deadline=deadline, strict=True)
    except GitError as e:
        out.errors.append(_short(e, 0))
        return out
    if not root:
        if not act.located:
            out.reasons.append("Foreman cannot tell which repository this runs in: the session directory %s is not a "
                               "git repository. Re-run it with `workdir` set to the repository, or as `git -C <repo> "
                               "...`." % _short(act.cwd, 0))
        return out  # the command names a place that is not a repository: git or gh fails on its own
    out.repos.append(root)
    _remember_gated_repo(root)
    repo = Repo(root, deadline=deadline)
    try:
        tips = _branch_tips(repo) if act.kind in ("push", "pr-create") else {}
        if act.kind == "commit":
            message = _commit_message(act, out.errors)
            # After `git add` in the same line, the commit records what the index already holds plus what the add
            # brings from the worktree: both are read.
            scopes = [_commit_scope(act)] + ([(True, False)] if act.after_git_add else [])
            report = None
            for staged_only, untracked in scopes:
                def scan(against="HEAD", staged_only=staged_only, untracked=untracked):
                    return detector.scan_worktree(repo, staged_only=staged_only, include_untracked=untracked,
                                                  extra_messages=message, scope="commit", against=against,
                                                  added=act.added)
                part = _merge_conclusion(repo, scan(), scan)
                if report is None:
                    report = part
                    continue
                seen = {(f.rule, f.file, f.line, f.message) for f in report.findings}
                report.findings += [f for f in part.findings if (f.rule, f.file, f.line, f.message) not in seen]
                report.errors += [e for e in part.errors if e not in report.errors]
                report.notes += [n for n in part.notes if n not in report.notes]
        elif act.kind in ("push", "repo-create"):
            report = _push_report(repo, act, out)
        elif act.kind == "pr-create":
            report = _pr_create_report(repo, act)
        else:  # gate_command blocks gh pr merge and git config core.hooksPath before this
            report = None
        if report is not None:
            out.findings += report.findings
            out.errors += report.errors  # a report .foreman.json names that cannot be read: not a clean pass
            # What was lost, or not compared, is for whoever merges (the verdict, the question, CI), not for the agent.
            out.sarif_notes += [n for n in report.notes if not n.rule.startswith("test-")]
        if act.kind in ("push", "repo-create"):  # last: an annotation that cannot be read keeps what the range showed
            _tag_annotation_findings(repo, act, out.findings)
        if report is not None and not (out.errors or out.notes or out.reasons):
            out.whole += _whole_change(repo, act, report, tips)
    except GitError as e:
        out.errors.append(_short(e, 0))
    if repo.timed_out and not out.errors:  # a probe that ran out of time reads as "there is none": not a clean pass
        out.errors.append(repo.timed_out)
    out.findings = [Located(**{**vars(f), "repo": root}) for f in out.findings]
    return out


def _merging(repo: Repo) -> Optional[str]:
    """The one commit a merge in progress brings in; None with no merge in progress, or with several (an octopus)."""
    path = repo.try_git("rev-parse", "--git-path", "MERGE_HEAD")
    if not path:
        return None
    try:
        with open(os.path.join(repo.root, path), encoding="utf-8", errors="replace") as fh:
            heads = fh.read().split()
    except OSError:
        return None
    if len(heads) != 1:
        return None
    return repo.try_git("rev-parse", "--verify", "-q", heads[0] + "^{commit}")


def _merge_conclusion(repo: Repo, report, scan: Callable):
    """``report`` (the commit's change against HEAD) for a commit that concludes a merge: what the resolution does.

    Read against HEAD alone, the commit that concludes a merge is everything the other side brings: once the base
    branch is merged into a branch and the merge stops on a conflict, someone else's change to a test reads as this
    commit's, and the agent is told to undo it. So the tree is read against both sides (``scan(commit)`` reads it
    against another commit), and a finding counts by whose file it is in:

    - a file only this side changed since the two parted, or neither did: against HEAD, as before;
    - a file only the other side changed: against the other side, so its own change does not count and what the
      resolution does to it does (a test it brought, dropped here);
    - a file both changed: only what shows against both, which is what the resolution added to either.

    Only when a remote already has what comes in: a local branch can carry a rig made where the gate did not see
    it, and a merge must not be the way to bring that in unread. Anything else (no merge, an octopus, sides with
    no common commit) is read against HEAD as before."""
    theirs = _merging(repo)
    if not theirs or repo.try_git("rev-list", "-1", theirs, "--not", "--remotes") != "":
        return report
    parted = repo.try_git("merge-base", "HEAD", theirs)
    if not parted:
        return report

    def changed(side):
        return set(repo.git("diff", "--no-renames", "--name-only", parted, side).splitlines())

    def key(f):
        return f.rule, f.file, f.line, f.message

    their_files, our_files = changed(theirs), changed("HEAD")
    other = scan(theirs)
    against_ours, against_theirs = {key(f) for f in report.findings}, {key(f) for f in other.findings}
    report.findings = ([f for f in report.findings if f.file not in their_files or key(f) in against_theirs]
                       + [f for f in other.findings if f.file not in our_files and key(f) not in against_ours])
    report.errors += [e for e in other.errors if e not in report.errors]
    return report


# `git push`'s long options (git's builtin/push.c), so an abbreviation git accepts (`--mir`) reads as git reads it.
_PUSH_LONG = ("verbose", "quiet", "repo", "all", "branches", "mirror", "delete", "tags", "dry-run", "porcelain",
              "force", "force-with-lease", "force-if-includes", "recurse-submodules", "thin", "receive-pack", "exec",
              "set-upstream", "progress", "prune", "no-verify", "verify", "follow-tags", "signed", "atomic",
              "push-option", "ipv4", "ipv6")
# the short options, by their long names
_PUSH_SHORT = {"v": "verbose", "q": "quiet", "d": "delete", "n": "dry-run", "f": "force", "u": "set-upstream",
               "o": "push-option", "4": "ipv4", "6": "ipv6"}
# those whose value may be the next word: never a remote or a refspec
_PUSH_VALUE_LONG = {"repo", "recurse-submodules", "receive-pack", "exec", "push-option"}


def _push_long(name: str) -> str:
    """A long option's full name (without ``--``), as git resolves a unique abbreviation; the name itself when it
    is not one of ``git push``'s or is ambiguous."""
    negated = name.startswith("no-") and name not in _PUSH_LONG
    bare = name[3:] if negated else name
    if bare in _PUSH_LONG:
        return name
    matches = [o for o in _PUSH_LONG if o.startswith(bare)]
    if len(matches) == 1:
        return ("no-" if negated else "") + matches[0]
    return name


def _push_parse(args: list) -> tuple:
    """(remote and refspecs, options) of ``git push`` arguments, read as git's option parser reads them: a long
    option by its full name (``--mir`` is ``mirror``), a value after ``=`` or in the next word for the options that
    take one, a short cluster whose ``o`` takes the rest of the word or the next one (``-ofoo``, ``-uo foo``),
    ``--`` and ``--end-of-options`` ending the options. ``--repo`` names the remote when no word does. Short
    options are recorded by their long names, and ``--no-X`` undoes X."""
    positional, options, repo, i = [], set(), None, 0
    while i < len(args):
        a = args[i]
        i += 1
        if a in ("--", "--end-of-options"):
            positional += list(args[i:])
            break
        if a.startswith("--"):
            name, eq, value = a[2:].partition("=")
            name = _push_long(name)
            if name.startswith("no-") and name[3:] in _PUSH_LONG:  # `--no-delete`, `--no-repo`: undone
                options.discard(name[3:])
                if name == "no-repo":
                    repo = None
                continue
            options.add(name)
            if name in _PUSH_VALUE_LONG and not eq:
                value, i = (args[i] if i < len(args) else ""), i + 1
            if name == "repo":
                repo = value
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                options.add(_PUSH_SHORT.get(ch, ch))
                if ch == "o":  # its value: the rest of this word, or the next word
                    if k == len(a) - 1:
                        i += 1
                    break
        else:
            positional.append(a)
    if repo and not positional:
        positional = [repo]
    return positional, options


def _tag_refspecs(positional: list) -> list:
    """The remote and refspecs with git's ``tag <name>`` written as the refspec git reads it,
    ``refs/tags/<name>:refs/tags/<name>`` (raised by a review on 2026-11-28: ``tag`` was taken as a branch)."""
    out, i = positional[:1], 1
    while i < len(positional):
        if positional[i] == "tag" and i + 1 < len(positional):
            out.append("refs/tags/%s:refs/tags/%s" % (positional[i + 1], positional[i + 1]))
            i += 2
        else:
            out.append(positional[i])
            i += 1
    return out


def _src(refspec: str) -> str:
    """A refspec's source, as git splits it: at the last ``:`` (``HEAD:README.md:refs/tags/x`` sends a blob)."""
    spec = _spec(refspec)
    return spec.rpartition(":")[0] if ":" in spec else spec


def _spec(refspec: str) -> str:
    """A refspec without its force mark: git takes one leading ``+``; a second names a ref (``++:x``)."""
    return refspec[1:] if refspec.startswith("+") else refspec


def _tag_annotation_findings(repo: Repo, act: Action, found: list) -> None:
    """Adds to ``found`` the secrets in the annotation of a tag the push names: an annotated tag is an object of its own, and its message
    goes out with it, while the range scan reads only the commits it points to (raised by a review on 2026-11-30)."""
    positional, options = _push_parse(act.args)
    if "delete" in options:
        return
    for refspec in _tag_refspecs(positional)[1:]:
        src = _src(refspec)
        obj = (repo.try_git("rev-parse", "--verify", "-q", src) or "").strip() if src else ""
        _annotation_chain(repo, obj, src, found)
    if _follows_tags(repo, act):
        _followed_tag_findings(repo, positional, found)


def _annotation_chain(repo: Repo, obj: str, name: str, found: list) -> None:
    """Adds to ``found`` the secrets in the annotation of the tag object ``obj`` and of every tag it is a tag of."""
    for _depth in range(_MAX_TAG_CHAIN):  # a tag of a tag: every annotation in the chain goes out
        if not obj or repo.git("cat-file", "-t", obj).strip() != "tag":
            break
        if int(repo.git("cat-file", "-s", obj).strip() or 0) > _MAX_ANNOTATION_BYTES:
            raise GitError("the annotation of tag %s is over 1 MB and was not read" % name)
        headers, _blank, message = repo.git("cat-file", "tag", obj).partition("\n\n")
        lines = _without_signature(detector.lines_of(message))
        found += detector.message_secrets([("tag %s" % name, "\n".join(lines))], repo.deadline)
        obj = next((h[len("object "):].strip() for h in headers.splitlines() if h.startswith("object ")), "")


def _follows_tags(repo: Repo, act: Action) -> bool:
    """Whether the push also sends the annotated tags on what it pushes: ``--follow-tags`` or ``push.followTags``,
    the last of ``--follow-tags`` and ``--no-follow-tags`` in the command winning over the setting."""
    said = None
    for a in act.args:
        if a in ("--", "--end-of-options"):
            break
        if a.startswith("--"):
            name = _push_long(a[2:].partition("=")[0])
            if name in ("follow-tags", "no-follow-tags"):
                said = name == "follow-tags"
    if said is not None:
        return said
    inline = [c.split("=", 1)[1] for c in act.inline_config if c.lower().startswith("push.followtags=")]
    if inline:
        return inline[-1].strip().lower() in ("true", "yes", "on", "1", "")
    return (repo.try_git("config", "--type=bool", "--get", "push.followTags") or "").strip() == "true"


_MAX_FOLLOWED_TAGS = 500


def _followed_tag_findings(repo: Repo, positional: list, found: list) -> None:
    """Adds to ``found`` the secrets in the annotations of the tags ``--follow-tags`` sends along: the annotated tags
    on the history of what the push sends whose target that remote does not have yet (reachable from none of its
    remote-tracking branches: a tag on published history was published with it, or is not this push's doing).
    One git call lists them with their messages; too many to read raise."""
    sources = [s for s in (_src(r) for r in positional[1:]) if s] if len(positional) > 1 else ["HEAD"]
    heads = [h for h in dict.fromkeys(repo.try_git("rev-parse", "--verify", "-q", s + "^{commit}") for s in sources)
             if h]
    remote = positional[0] if positional else _bare_push_remote(repo, _local_branch(repo, "HEAD"))
    has = (repo.try_git("for-each-ref", "--format=%(objectname)", "refs/remotes/%s" % remote) or "").split()
    not_there = ["--no-merged=" + sha for sha in dict.fromkeys(has)]
    for head in heads:
        listing = repo.git("for-each-ref", "--merged=" + head, *not_there,
                           "--format=%(objecttype) %(objectsize) %(*objecttype) %(objectname) %(refname)%00"
                           "%(contents)%00", "refs/tags")
        parts = listing.split("\0")
        entries = [(parts[k].strip(), parts[k + 1]) for k in range(0, len(parts) - 1, 2)]
        annotated = [(h, text) for h, text in entries if h.startswith("tag ")]
        if len(annotated) > _MAX_FOLLOWED_TAGS:
            raise GitError("`--follow-tags` sends up to %d annotated tags, too many to read" % len(annotated))
        for header, text in annotated:
            m = re.match(r"^tag (\d+) (\S*) ?([0-9a-f]+) (refs/tags/\S.*)$", header)
            if not m:
                raise GitError("the annotated tags `--follow-tags` sends could not be read")
            name = m.group(4)[len("refs/tags/"):]
            if int(m.group(1)) > _MAX_ANNOTATION_BYTES:
                raise GitError("the annotation of tag %s is over 1 MB and was not read" % name)
            if m.group(2) == "tag":  # a tag of a tag: read the chain object by object
                _annotation_chain(repo, m.group(3), name, found)
                continue
            lines = _without_signature(detector.lines_of(text))
            found += detector.message_secrets([("tag %s" % name, "\n".join(lines))], repo.deadline)


def _names_a_tag(repo: Repo, refspec: str) -> bool:
    """Whether a refspec sends a tag to a tag: ``refs/tags/v1``, ``v1`` with no branch of that name."""
    src, dst = _src(refspec), _spec(refspec).rpartition(":")[2]
    if ":" in _spec(refspec) and not dst.startswith("refs/tags/"):
        return False  # `v1:v1` moves a branch v1 where the remote has one
    if src.startswith("refs/tags/"):
        return True
    return (repo.try_git("show-ref", "--verify", "-q", "refs/tags/" + src) is not None
            and repo.try_git("show-ref", "--verify", "-q", "refs/heads/" + src) is None)


_MAX_TAG_CHAIN = 8
_MAX_ANNOTATION_BYTES = 1 << 20
_SIGNATURE_START = re.compile(r"^-----BEGIN (PGP|SSH) SIGNATURE-----\s*$")
_SIGNATURE_END = re.compile(r"^-----END (PGP|SSH) SIGNATURE-----\s*$")


def _without_signature(lines: list) -> list:
    """A tag message without the signature block git put at its end, whose armoured text can match a secret's
    pattern. Any other block is the message's own text, and so is what follows it."""
    start = next((i for i in range(len(lines) - 1, -1, -1) if _SIGNATURE_START.match(lines[i])), None)
    if start is None:
        return lines
    end = next((i for i in range(start, len(lines)) if _SIGNATURE_END.match(lines[i])), len(lines))
    return lines if any(line.strip() for line in lines[end + 1:]) else lines[:start]


def _push_report(repo: Repo, act: Action, out: Outcome):
    positional, options = _push_parse(act.args)
    positional = _tag_refspecs(positional)
    # A deletion publishes nothing (`--delete`, or `:<dst>` refspecs only): there is no history to read, and the
    # local ref of the same name is not what goes (found in the review of the tag reading). Unless tags come with
    # it: `--tags`, `--follow-tags` or push.followTags add them to a deletion (found in the review of this).
    if "delete" in options or (len(positional) >= 2 and all(not _src(r) and _spec(r) != ":" for r in positional[1:])):
        tags_too = bool(options & {"tags", "follow-tags"} or act.inline_config or (
            "--no-follow-tags" not in act.args and (repo.try_git(
                "config", "--type=bool", "--get", "push.followTags") or "").strip() == "true"))
        if not tags_too:
            return None
    # An "always" answer must cover only what was there when the person approved: every ref, by the object it
    # names (a tag moved or annotated again is another approval), and where it goes: a bare push follows settings
    # that can change with no ref moving. Read once, when an answer needs it.
    snapshot = []
    remote = positional[0] if positional else _bare_push_remote(repo, _local_branch(repo, "HEAD"))

    def every_ref():
        if not snapshot:
            urls = [repo.try_git("config", "--get-all", "remote.%s.%s" % (remote, key)) or ""
                    for key in ("url", "pushurl")]
            snapshot.append("\n".join([repo.try_git("for-each-ref", "--format=%(refname) %(objectname)") or "",
                                       "to " + remote] + urls))
        return snapshot[0]

    # A remote group (`remotes.<group>`, every entry of it), named in the command: git pushes to each member, each
    # with its own remote.<member>.push and .mirror, none of which the lines below read (raised by a review on
    # 2026-11-27). Git expands a group only when the command names it, not through pushRemote or pushDefault.
    target = positional[0] if positional else ""
    group = (repo.try_git("config", "--get-all", "remotes.%s" % target) or "").split() if target else []
    if group:
        out.notes.append("`git push %s` publishes to every remote of the group %s (%s); Foreman inspects the "
                         "current branch against one place only. Push to each remote on its own, or approve if you "
                         "have checked what each one receives." % (_args(act), _short(target, 0),
                                                                   _short(", ".join(group), 0)))
        # An "always" answer covers only what each member would receive when the person approved: every ref, and
        # each member's own push settings.
        out.state.append(every_ref())
        out.state += ["remote.%s.%s=%s" % (m, key, repo.try_git("config", "--get-all", "remote.%s.%s" % (m, key))
                                           or "") for m in group for key in ("url", "pushurl", "push", "mirror")]
    mirrored = len(positional) <= 1 and (repo.try_git(
        "config", "--type=bool", "--get", "remote.%s.mirror" % remote) or "").strip() == "true"
    if "tags" in options:
        # Every tag goes, each with the commits it points to, whatever branch they are on.
        out.notes.append("`git push %s` publishes every tag, with the history each one points to; Foreman inspects "
                         "only the current branch. Push each tag by name (`git push origin tag <name>`), or approve "
                         "if you have checked them." % _args(act))
        out.state.append(every_ref())
        if len(positional) <= 1:
            # Tags alone: git sends no branch and applies no remote.<name>.push; a mirror still mirrors.
            if mirrored:
                out.notes.append("`git push %s` mirrors (remote.%s.mirror=true): it can delete or rewrite any "
                                 "ref on the remote, branches included. Approve only if you have checked what it publishes."
                                 % (_args(act), _short(remote, 0)))
            return None
    if options & {"all", "mirror", "branches"} or len(positional) > 2:
        out.notes.append("`git push %s` publishes more than one branch; Foreman inspects only the current one. Push "
                         "each branch on its own, or approve if you have checked them." % _args(act))
        out.state.append(every_ref())
        out.state += ["%s %s" % (r, repo.try_git("rev-parse", "--verify", "-q", _src(r)) or "?") for r in positional[1:]]
    # What Foreman cannot resolve to one branch it cannot inspect: a wildcard or unresolvable refspec, or a bare push
    # that a configured remote.<name>.push or push.default=matching widens (found in the final review: each one
    # published a rigged branch while Foreman inspected the clean current one). A person approves those.
    # `:` pushes every branch both sides have by the same name
    unresolved = [r for r in positional[1:] if "*" in r or _spec(r) == ":" or (
                  _src(r) and not repo.try_git("rev-parse", "--verify", "-q", _src(r) + "^{commit}"))]
    configured = [c for c in act.inline_config if not _PUSH_DEFAULT_ONE_BRANCH.match(c)]
    if len(positional) <= 1 and not configured:
        configured = [x for x in ((repo.try_git("config", "--get-all", "remote.%s.push" % remote) or "").splitlines()
                                  + (["push.default=matching"] if (repo.try_git("config", "--get", "push.default")
                                                                   or "").strip() == "matching" else [])
                                  + (["remote.%s.mirror=true" % remote] if mirrored else [])) if x]
    if unresolved or configured:
        out.notes.append("`git push %s` publishes %s; Foreman inspects only the current branch. Push one named branch, "
                         "or approve if you have checked what it publishes." % (
                             _args(act), "refs Foreman cannot resolve (%s)" % _short(", ".join(unresolved), 0)
                             if unresolved else "what the configuration adds (%s)" % _short(", ".join(configured), 0)))
        out.state.append(every_ref())
        # and the object each source names: a path's blob (`HEAD:file`) changes with no ref moving
        out.state += ["%s %s" % (r, repo.try_git("rev-parse", "--verify", "-q", _src(r)) or "?") for r in unresolved]
    head = "HEAD"
    if len(positional) >= 2:
        src = _src(positional[1])
        if src and repo.try_git("rev-parse", "--verify", "-q", src + "^{commit}"):
            head = src
    if not repo.try_git("rev-parse", "--verify", "-q", head + "^{commit}"):
        return None  # nothing to push
    if len(positional) == 2 and positional[0] in (repo.try_git("remote") or "").split() \
            and _names_a_tag(repo, positional[1]) \
            and repo.try_git("rev-list", "-1", head, "--not", "--remotes=" + positional[0]) == "":
        return None  # a tag on commits that remote already has publishes no history, only its annotation
    upstream = repo.try_git("rev-parse", "--verify", "-q", head + "@{upstream}^{commit}")
    upstream_ref = repo.try_git("rev-parse", "--symbolic-full-name", head + "@{upstream}") or ""
    # Only a remote-tracking upstream is a base: a local branch set as upstream (`git branch -u rig2`) at HEAD would
    # make the range empty (found in the final review).
    if upstream and not upstream_ref.startswith("refs/remotes/"):
        upstream = None
    if upstream:
        doubt = bool(unresolved or configured or act.inline_config)
        own = None if doubt else _follows_the_base_report(repo, act.args, positional, head, upstream_ref)
        if own:
            return own
        elsewhere = _other_remote(repo, positional, head, act.inline_config)
        if elsewhere:
            tip, tip_label = elsewhere
            if tip:
                return _published_push_report(repo, head, tip, tip_label, tip_label)
            # the remote it goes to has none of it: read below as a branch with no upstream
        else:
            return _published_push_report(repo, head, upstream, "", upstream_ref[len("refs/remotes/"):])
    base, label = repo.base_ref(head)
    if act.kind == "push" and not (unresolved or configured or mirrored or act.inline_config
                                   or options & {"all", "mirror", "branches", "tags"}):
        base, label = _nearest_published(repo, positional, head, remote, base, label)
    report = detector.scan_range(repo, base, head, scope="push", base_label=label)
    _history_no_remote_has(repo, act, remote, head, base, report, out, every_ref)
    return report


def _nearest_published(repo: Repo, positional: list, head: str, remote: str, base: Optional[str],
                       label: Optional[str]) -> tuple:
    """(base, label) to read the first push of a branch with no upstream against: the commit where it leaves what
    ``remote`` already has, when that is later than ``base`` (where it leaves the default branch).

    A branch cut from `develop` without tracking it was refused for what `develop` had already published. Only for a
    branch the remote does not have: landing on one it has (`HEAD:main`), what `develop` holds is new there. And only
    when one commit is that place: with several (another published branch was merged in) no single one has it all, and
    the default branch stands."""
    if not base or len(positional) > 2 or remote not in (repo.try_git("remote") or "").split() \
            or not repo.base_ref(head, remote_only=True)[0]:
        return base, label
    src, colon, dst = (_spec(positional[1]) if len(positional) == 2 else "HEAD").partition(":")
    branch = _local_branch(repo, src)  # none for a tag: `v1:v1` goes out as the tag, not as a branch
    if not colon:
        dst = branch
    dst = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
    if not branch or not dst or dst.split("/")[0] in ("refs", "heads", "tags", "remotes", "HEAD", "@") or re.search(r"[^\w./-]", dst) \
            or dst.lower() in ("main", "master", (label or "").split("/", 1)[-1].lower()) \
            or repo.try_git("rev-parse", "--verify", "-q", "refs/remotes/%s/%s^{commit}" % (remote, dst)):
        return base, label
    # The same settings that keep `_follows_the_base_report` from trusting the name in the command.
    if (repo.try_git("config", "--get", "push.default") or "simple").strip().lower() not in ("simple", "current") \
            or repo.try_git("config", "--get-all", "remote.%s.push" % remote) \
            or repo.try_git("config", "--get", "remote.%s.mirror" % remote) \
            or not repo.try_git("for-each-ref", "--count=1", "refs/remotes/%s/" % remote):
        return base, label
    listed = repo.try_git("rev-list", "--boundary", head, "--not", "--remotes=" + remote)
    if listed is None:
        return base, label
    places = {line[1:] for line in listed.splitlines() if line.startswith("-")} if listed \
        else {repo.try_git("rev-parse", "--verify", "-q", head + "^{commit}")}  # the remote has every commit of it
    if 1 < len(places) <= 50:  # one that another contains is no place of its own (`develop`, merged again later)
        places = set((repo.try_git("merge-base", "--independent", *sorted(places)) or "").split())
    place = places.pop() if len(places) == 1 else None
    if not place or place == base or not _is_ancestor(repo, base, place):
        return base, label
    names = (repo.try_git("for-each-ref", "--sort=committerdate", "--contains", place, "--format=%(refname)",
                          "refs/remotes/%s/" % remote) or "").splitlines()
    name = next((n[len("refs/remotes/"):] for n in names if not n.endswith("/HEAD")), None)
    return (place, name) if name else (base, label)


_SECRET_RULES = {"secret", "secret-history", "env-file"}
_MAX_UNPUBLISHED = 5000


def _history_no_remote_has(repo: Repo, act: Action, remote: str, head: str, base: Optional[str], report,
                           out: Outcome, every_ref: Callable) -> None:
    """The commits a push publishes that no remote has, when the range from a local base leaves them out: the first
    push to an empty remote (`git push -u origin main`, `gh repo create --push`) read nothing at all, its whole
    history included (found in a review). Their secrets are read; what they do to tests and checks has no base on
    any remote to be read against, so a person is asked, as when they are too many to read. A remote that is not
    configured and is no URL or path makes git fail on its own."""
    if act.kind != "repo-create" and remote not in (repo.try_git("remote") or "").split() \
            and not re.search(r"[/:\\]", remote or ""):
        return
    if repo.base_ref(head, remote_only=True)[0]:
        return  # a remote has the base: the range from it is what goes out
    count = lambda *args: int((repo.try_git("rev-list", "--count", *args) or "0").strip() or 0)
    unpublished = count(head, "--not", "--remotes")
    if not unpublished or (count("%s..%s" % (base, head)) if base else unpublished) >= unpublished:
        return
    what = "`%s` publishes %d commits that no remote has yet" % (
        "git push %s" % _args(act) if act.kind == "push" else _LABELS[act.kind].strip("`"), unpublished)
    out.state.append(every_ref())
    if unpublished > _MAX_UNPUBLISHED:
        out.notes.append("%s, too many to read. Approve only if you have checked them for secrets, tests and "
                         "checks." % what)
        return
    whole = detector.scan_range(repo, None, head, scope="push")
    seen = {(f.rule, f.file, f.line, f.message) for f in report.findings}
    report.findings += [f for f in whole.findings
                        if f.rule in _SECRET_RULES and (f.rule, f.file, f.line, f.message) not in seen]
    report.errors += [e for e in whole.errors if e not in report.errors]
    out.notes.append("%s: Foreman read them for secrets, but no remote has a base branch to read what they do to "
                     "tests and checks against. Approve only if you have checked them." % what)


def _bare_push_remote(repo: Repo, branch: str) -> str:
    """The remote a ``git push`` that names none goes to, as git picks it: ``branch.<name>.pushRemote``,
    ``remote.pushDefault``, ``branch.<name>.remote``, the only remote when there is one, else ``origin``."""
    keys = (["branch.%s.pushRemote" % branch] if branch else []) + ["remote.pushDefault"] + (
        ["branch.%s.remote" % branch] if branch else [])
    for key in keys:
        value = (repo.try_git("config", "--get", key) or "").strip()
        if value:
            return value
    remotes = (repo.try_git("remote") or "").split()
    return remotes[0] if len(remotes) == 1 else "origin"


def _other_remote(repo: Repo, positional: list, head: str, inline: Iterable = ()) -> Optional[tuple]:
    """(the destination's tip or None, its label) when the push goes to a remote other than the one ``head``'s
    upstream is on, or to another branch than the upstream's on that remote; None when it goes to the upstream.

    Raised by a review on 2026-11-27: the first push of a branch to another remote (a fork, a backup) was read
    against its upstream, so what the upstream's remote already had, a rig pushed there by hand included, was not
    read again although the other remote had none of it. The remote is the one named in the command, else the one
    git picks for a bare push (``branch.<name>.pushRemote``, ``remote.pushDefault``); the destination branch is
    the refspec's, else the branch's own name. A destination that cannot be named this way gives no tip."""
    branch = _local_branch(repo, head)
    upstream_remote = (repo.try_git("for-each-ref", "--format=%(upstream:remotename)", "refs/heads/" + branch)
                       or "").strip() if branch else ""
    remote = positional[0] if positional else _bare_push_remote(repo, branch) if branch else ""
    if not remote or not upstream_remote or (remote == upstream_remote and len(positional) < 2):
        return None
    dst = branch
    if len(positional) >= 2:
        src, colon, dst = _spec(positional[1]).rpartition(":") if ":" in positional[1] else (_spec(positional[1]),
                                                                                               "", "")
        if not colon:
            dst = _local_branch(repo, src)
            # push.default=upstream sends a refspec with no destination to the branch's upstream
            default = next((c.split("=", 1)[1] for c in reversed(inline) if c.lower().startswith("push.default=")),
                           None) or repo.try_git("config", "--get", "push.default") or ""
            if remote == upstream_remote and default.strip().lower() == "upstream":
                return None
    dst = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
    if remote == upstream_remote:
        # The same remote: another branch there than the upstream's is read against that branch (found in a
        # review: `git push origin topic:other` was read against origin/topic).
        # A branch that follows the base branch itself is read by `_follows_the_base_report`, or against the base's
        # tip when the command leaves a doubt: that reading already covers any destination.
        merge = (repo.try_git("config", "--get", "branch.%s.merge" % branch) or "").strip()
        merge = merge[len("refs/heads/"):] if merge.startswith("refs/heads/") else merge
        if not dst or dst == merge:
            return None
        label = repo.base_ref(head, remote_only=True)[1]
        upstream = (repo.try_git("for-each-ref", "--format=%(upstream)", "refs/heads/" + branch) or "").strip()
        if label and upstream == "refs/remotes/" + label:
            return None
        # A branch that remote does not have yet publishes only what it lacks: read against the upstream, which it
        # already has (found in a review: read from the base instead, a branch cut from `develop` was refused for
        # what `develop` had already published).
        if not repo.try_git("rev-parse", "--verify", "-q", "refs/remotes/%s/%s^{commit}" % (remote, dst)):
            return None
    tip = None
    if dst and remote in (repo.try_git("remote") or "").split():
        tip = repo.try_git("rev-parse", "--verify", "-q", "refs/remotes/%s/%s^{commit}" % (remote, dst))
    return tip, "%s/%s" % (remote, dst)


def _is_ancestor(repo: Repo, older: str, newer: str) -> bool:
    return repo.try_git("merge-base", "--is-ancestor", older, newer) is not None


def _local_branch(repo: Repo, name: str) -> str:
    """``name`` as a local branch's short name (``topic``, ``refs/heads/topic``, ``HEAD`` on a branch); "" when it
    is anything else: a commit id, a tag, an expression, a detached HEAD."""
    if name in ("HEAD", "@"):
        name = repo.branch()
    elif name.startswith("refs/heads/"):
        name = name[len("refs/heads/"):]
    if not name or repo.try_git("show-ref", "--verify", "-q", "refs/heads/" + name) is None:
        return ""
    return name


def _follows_the_base_report(repo: Repo, args: list, positional: list, head: str, upstream_ref: str):
    """What a push changes when the branch follows the base branch itself and goes to a branch of its own; None
    for every other push, which is then read against its upstream as before.

    ``git checkout -b topic origin/main`` leaves ``topic`` following ``origin/main``. Read against that tip, what
    the base branch gained since reads as the branch's doing: someone's new test, as a test the branch deleted.
    The branch's place on the remote is its own branch there (``origin/topic``): it is read against that, and from
    where it leaves the base branch when the remote has none.

    That reading holds only for a push that cannot land on the base branch, where what the base has and the branch
    lacks would be gone from the remote. So it is taken only when the command leaves no doubt about where the push
    goes: one local branch, to a branch named in full or by a plain name that is not the base's (whatever its
    case), on one remote, with no flag beyond the ones known to change nothing (or to force it), ``push.default``
    unset, ``simple`` or ``current``, and no ``remote.<name>.push`` or ``.mirror`` for that remote, in the
    configuration or in the command. A forced push to a branch the remote does not have is a doubt too."""
    fork, label = repo.base_ref(head, remote_only=True)
    if not fork or upstream_ref != "refs/remotes/" + label or len(positional) > 2:
        return None
    forced = False
    for flag in (a for a in args if a.startswith("-")):
        if _PUSH_FORCE_FLAG.match(flag):
            forced = True
        elif not _PUSH_PLAIN_FLAG.match(flag):
            return None
    if len(positional) == 2:
        spec = positional[1]
        if spec.startswith("+"):
            forced, spec = True, spec[1:]
        src, colon, dst = spec.partition(":")
        branch = _local_branch(repo, src)
        if colon and dst.startswith("refs/heads/"):
            dst = dst[len("refs/heads/"):]
        elif not colon:
            dst = branch
        if dst.split("/")[0] in ("refs", "heads", "tags", "remotes", "HEAD", "@") or re.search(r"[^\w./-]", dst):
            return None
    else:
        branch = dst = _local_branch(repo, "HEAD")
    if not branch or not dst or dst.lower() == label.split("/", 1)[-1].lower():
        return None
    remote = positional[0] if positional else next(
        (r for r in (repo.try_git("config", "--get", key) for key in (
            "branch.%s.pushRemote" % branch, "remote.pushDefault", "branch.%s.remote" % branch)) if r), "origin")
    # A setting can send even a branch named in the command somewhere else: with push.default=upstream a refspec
    # without a destination goes to the branch's upstream, which here is the base branch (found in the review of
    # this change), and remote.<name>.push or .mirror maps it as they say.
    if (repo.try_git("config", "--get", "push.default") or "simple").strip().lower() not in ("simple", "current") \
            or repo.try_git("config", "--get-all", "remote.%s.push" % remote) \
            or repo.try_git("config", "--get", "remote.%s.mirror" % remote):
        return None
    tip = None
    if remote in (repo.try_git("remote") or "").split():
        tip = repo.try_git("rev-parse", "--verify", "-q", "refs/remotes/%s/%s^{commit}" % (remote, dst))
    if tip:
        return _published_push_report(repo, head, tip, "%s/%s" % (remote, dst), "%s/%s" % (remote, dst))
    if forced:
        return None
    return detector.scan_range(repo, fork, head, scope="push", base_label=label)


def base_name(repo: Repo, label: Optional[str]) -> str:
    """The branch a base's label names, without its remote: ``origin/main`` -> ``main``."""
    label = label or ""
    remotes = sorted((repo.try_git("remote") or "").split(), key=len, reverse=True)
    return next((label[len(r) + 1:] for r in remotes if label.startswith(r + "/")), label)


def _branch_tips(repo: Repo) -> dict:
    listed = repo.try_git("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/") or ""
    return {name[len("refs/heads/"):]: sha for sha, _, name in (line.partition(" ") for line in listed.splitlines())}


def _whole_change(repo: Repo, act: Action, report, tips: dict) -> list:
    """[{"root", "branch", "head", "base", "findings"}] when ``report`` read all that a branch changes: from where its
    head leaves a base branch that a remote has, to that head. [] when it read a part (a push from what the remote
    already had), from another place, or when it cannot be told whose change it is. ``tips``: the branches before it was
    read: a commit made meanwhile may not have been."""
    head, src = report.head, "HEAD"
    if not head or not report.base or report.base == head:
        return []
    fork, label = repo.base_ref(head, remote_only=True)
    base = base_name(repo, label)
    if act.kind == "push":
        positional = _push_parse(act.args)[0]
        src = _src(positional[1]) if len(positional) >= 2 else src
    elif act.kind == "pr-create":
        named, into = _option_values(act.args, "-H", "--head"), _option_values(act.args, "-B", "--base")
        if _option_values(act.args, "-R", "--repo") or (named and ":" in named[-1]):
            return []  # of another repository, or from a fork
        if named and not _CURRENT_BRANCH.match(named[-1]):
            src = named[-1]
        if into:
            base = into[0]
            fork = repo.nearest_base(head, ["refs/remotes/%s/%s" % (r, base) for r in ("origin", repo.parent_remote()) if r])[0]
    else:
        return []
    branch = _local_branch(repo, src)
    if detector._config_sarif_paths(detector.config_at(repo, report.base)):
        return []  # a report is read from the working tree, which may not be the commit's
    if not branch or tips.get(branch) != head or not base or report.base != fork or repo.timed_out:
        return []
    return [{"root": repo.root, "branch": branch, "head": head, "base": base, "findings": list(report.findings)}]


def _published_push_report(repo: Repo, head: str, tip: str, tip_label: str, goes_to: str):
    """What a push of ``head`` changes, for a branch the remote already has at ``tip`` (its upstream).

    A push is read against what the remote has of the branch: ``tip..head``. That holds while the base branch (the
    remote's default branch) did not come into the branch in between. Once it did (a rebase onto it, a merge of
    it), the difference from that tip carries the base branch's own commits: other people's changes, which the
    agent would be told to undo. Then the branch is read from where it now leaves the base branch, as the pull
    request shows it, and the difference from the old tip still counts for every file the base branch's incoming
    commits did not touch: a test the branch had already pushed and dropped on the way is one of those.

    A commit's message is read only from where the branch leaves the base: every commit the base does not have is in
    that range, and one it has is published, someone else's, and nothing the agent can undo. Not so when the push
    ``goes_to`` a remote the base is not on (a private ``origin``, a public mirror): there it would be published now.

    The base branch is read from the remote's branches only (never a local branch, which the agent can move). When
    none can be named the old range stands. The old range is never replaced: it is added to, and a finding leaves
    it only for a file git names among the base's incoming ones (a list git cannot give is an error; a part of it
    git cannot give is left out, which keeps more findings)."""
    def scan(base, label):
        return detector.scan_range(repo, base, head, scope="push", base_label=label)

    tip_label = tip_label or head + "@{upstream}"
    fork, label = repo.base_ref(head, remote_only=True)
    if not fork or _is_ancestor(repo, fork, tip):
        return scan(tip, tip_label)
    report, before = scan(fork, label), scan(tip, tip_label)
    theirs = set(repo.git("log", "--no-renames", "--name-only", "--format=", "%s..%s" % (tip, fork)).splitlines())
    left = repo.try_git("merge-base", tip, fork)
    if left:
        theirs.update(repo.git("diff", "--no-renames", "--name-only", left, fork).splitlines())
    seen = {(f.rule, f.file, f.line, f.message) for f in report.findings}
    remotes = (repo.try_git("remote") or "").split()
    parent = repo.parent_remote(remotes)
    published = any(label.startswith(r + "/") and (r == parent or goes_to.startswith(r + "/")) for r in remotes)
    report.findings += [f for f in before.findings
                        if f.file not in theirs and not (published and detector.in_commit_message(f)) and (f.rule, f.file, f.line, f.message) not in seen]
    report.errors += [e for e in before.errors if e not in report.errors]
    return report


def _pr_create_report(repo: Repo, act: Action):
    """What a pull request would show: the current branch, or the branch ``--head`` names (found in a review: that
    one was not read, the current branch was). A named branch is read as this clone has it, locally and on every
    remote; one the clone does not have cannot be read."""
    names = _option_values(act.args, "-H", "--head")
    if not names or _CURRENT_BRANCH.match(names[-1]):
        if not repo.has_head():
            return None
        return _pr_head_report(repo, act, "HEAD")
    name = names[-1].rpartition(":")[2]  # `owner:branch` names a fork's branch
    refs = ["refs/heads/" + name] + ["refs/remotes/%s/%s" % (r, name) for r in (repo.try_git("remote") or "").split()]
    heads = [h for h in dict.fromkeys(repo.try_git("rev-parse", "--verify", "-q", ref + "^{commit}") for ref in refs)
             if h] if name else []
    if not heads:
        raise GitError("the branch %r that `--head` names is not in this clone" % names[-1])
    report = None
    for head in heads:
        part = _pr_head_report(repo, act, head)
        if report is None:
            report = part
            continue
        seen = {(f.rule, f.file, f.line, f.message) for f in report.findings}
        report.findings += [f for f in part.findings if (f.rule, f.file, f.line, f.message) not in seen]
        report.errors += [e for e in part.errors if e not in report.errors]
        report.head = None  # of several commits: it speaks for none of them alone
    return report


def _pr_head_report(repo: Repo, act: Action, head: str):
    base_names = _option_values(act.args, "-B", "--base")
    if base_names:
        parent = repo.parent_remote()
        remote = repo.nearest_base(head, ["refs/remotes/%s/%s" % (r, base_names[0])
                                          for r in ("origin", parent) if r])[0]
        for sha in (remote, None if remote else repo.try_git("merge-base", head, base_names[0])):
            if sha:
                return detector.scan_range(repo, sha, head, scope="pull request", base_label=base_names[0])
    if head == "HEAD":
        return detector.scan_branch(repo)
    base, label = repo.base_ref(head)
    if not base:
        return detector.Report(repo.root, "branch", head=head, findings=[])
    return detector.scan_range(repo, base, head, scope="branch", base_label=label)


_MERGE_VALUE_OPTS = {"-t", "--subject", "-b", "--body", "-F", "--body-file", "-A", "--author-email",
                     "--match-head-commit"}


def _merge_target(args: list) -> str:
    """The pull request number ``gh pr merge`` names (a number, ``#n`` or a pull request URL), or ``<n>``."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _MERGE_VALUE_OPTS:
            i += 2
            continue
        if not a.startswith("-"):
            m = re.match(r"^#?(\d+)$", a) or re.match(r"^https?://[^/\s]+/[^/\s]+/[^/\s]+/pull/(\d+)", a)
            return m.group(1) if m else "<n>"
        i += 1
    return "<n>"


# ─── Directives ──────────────────────────────────────────────────────────────

def _dedupe(findings: Iterable) -> list:
    seen, out = set(), []
    for f in findings:
        key = (_repo_of(f), f.rule, f.file, f.line, f.allowed, f.fingerprint)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def _repo_of(f: Finding) -> str:
    return getattr(f, "repo", "")


def _line(f: Finding, many: bool = False) -> str:
    """``many``: the command is about several repositories, so it says which, and gives the id that names it there."""
    shown, message, place = f.short_id, f.message, ""
    if many:
        shown = grants.shown_id(f.fingerprint, _repo_of(f))
        message = message.replace("id %s:" % f.short_id, "id %s:" % shown)  # what ``grants.with_denials`` wrote
        place = " in " + _short(_repo_of(f) or "a repository Foreman cannot tell", 0)
    text = "- [%s] %s%s — %s" % (_short(f.rule, 0), f.location or "(command)", place, _short(message, 0))
    if f.allowed:
        return text + " (marked `%s`; id %s)" % (MARKER, shown)
    return text + "\n  Fix: " + _short(f.fix, 0)


def _list(findings: list, many: bool = False) -> str:
    lines = [_line(f, many) for f in findings[:MAX_LISTED]]
    if len(findings) > MAX_LISTED:
        lines.append("- ... and %d more (run `/foreman status`)" % (len(findings) - MAX_LISTED))
    return "\n".join(lines)


_ASK_USER = ("Marked findings need the user: ask them to review each one and run `/foreman allow <id>` if they "
             "agree. You cannot allow it yourself.")


def _approve(message: str, state: Iterable[str] = ()) -> dict:
    # A rule key per message and state: "always allow" then covers this exact case (for a push of several branches,
    # these exact commits), never every terminal call.
    raw = "\0".join([message, *state])
    key = "foreman:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return {"action": "approve", "message": message, "rule_key": key}


def _once() -> str:
    """State that no later call repeats: an "always" answer to what Foreman could not read covers only this call
    (found in a review: one keyed on the message alone covered every later change that failed the same way)."""
    return "once " + os.urandom(8).hex()


def split_marked(findings: Iterable, repo: str = "", here: bool = False) -> tuple:
    """(blocking findings, marked ones still waiting for a person). Marked findings the user already allowed are
    dropped, the ones they did not allow block; the others are recorded as pending. ``here``: they are in ``repo``'s working
    tree, so a later read of its branch knows when they are gone. Not those of a message nobody committed yet, of a push (it may be
    of another branch) or of an edit that was refused: no read of the branch would find them."""
    blocking, waiting = [], []
    for f in grants.with_denials(_dedupe(findings), repo):
        if not f.allowed:
            blocking.append(f)
        elif not grants.is_granted(f.fingerprint, repo):
            waiting.append(f)
    if waiting:
        try:
            in_tree = [f for f in waiting if here and f.file != "commit message"]
            grants.record_pending(in_tree, repo)
            grants.record_pending([f for f in waiting if f not in in_tree], repo, "")
        except Exception:
            logger.warning("foreman: cannot record pending findings", exc_info=True)
    return blocking, waiting


def _split_by_repo(findings: Iterable, here: bool = False) -> tuple:
    """``split_marked`` of each repository's own findings: what a person answered in one says nothing about another.
    With no repository known there is no answer to look up, so a mark counts for nothing."""
    by_repo, blocking, waiting = {}, [], []
    for f in findings:
        by_repo.setdefault(_repo_of(f), []).append(f)
    for repo, mine in by_repo.items():
        b, w = split_marked(mine if repo else [replace(f, allowed=False) for f in mine], repo, here)
        blocking += b
        waiting += w
    return blocking, waiting


def directive(what: str, outcome: Outcome) -> Optional[dict]:
    blocking, waiting = _split_by_repo(outcome.findings, outcome.here)
    if outcome.reasons or blocking or waiting:
        parts = ["Foreman blocked %s." % what] + outcome.reasons
        if blocking or waiting:
            parts.append(_list(blocking + waiting, many=len(set(outcome.repos)) > 1))
        if waiting:
            parts.append(_ASK_USER)
        if outcome.sarif_notes:
            parts.append(detector.compact_notes(outcome.sarif_notes))
        return {"action": "block", "message": "\n".join(parts)}
    parts = []
    if outcome.errors:
        parts.append("Foreman could not inspect %s: %s. Approve only if you have checked the change yourself."
                     % (what, "; ".join(dict.fromkeys(_short(e, 0) for e in outcome.errors))))
    parts += outcome.notes
    if parts and outcome.sarif_notes:
        parts.append(detector.compact_notes(outcome.sarif_notes))
    state = outcome.state + ([_once()] if outcome.errors and not outcome.lasting else [])
    return _approve("\n\n".join(parts), state) if parts else None


# ─── pre_tool_call ───────────────────────────────────────────────────────────

PLUGIN_NAME = "foreman"
TURNED_OFF = ("Foreman is turned off (Hermes Market → Installed, or `hermes plugins enable foreman`): it blocks nothing "
              "and runs no review. Hermes keeps a turned-off plugin's command until its gateway restarts.")


def turned_off() -> bool:
    """Foreman is disabled in Hermes's config. A running gateway keeps a disabled plugin's hooks, commands and tools
    until it restarts (enabling takes effect at once; disabling does not: found in a real session), so Foreman reads
    the switch itself and stands down at once. Hermes's cached config reader: about 0.3 ms."""
    try:
        from hermes_cli.config import load_config_readonly
        plugins = (load_config_readonly() or {}).get("plugins")
        disabled = plugins.get("disabled") if isinstance(plugins, dict) else None
        return isinstance(disabled, list) and PLUGIN_NAME in disabled
    except Exception:
        return False


_HERMES = re.compile(r"(?i)\bhermes(?:\.exe|_cli)?\b")  # also `python -m hermes_cli.main plugins …`
_PLUGIN_OFF = re.compile(r"(?i)\bplugins\s+(?:disable|remove|uninstall|rm|config(?:ure)?|settings)\b")  # the last ones open its settings
_FOREMAN_WORD = re.compile(r"(?i)\bforeman\b")
_CONFIG_WRITE = re.compile(r"(?i)\bconfig\s+(?:set|edit|unset)\b")
_PLUGINS_WORD = re.compile(r"(?i)\bplugins\b")


def _switches_foreman_off(command: str) -> bool:
    """A terminal command that turns Foreman off or rewrites the plugins config: since a turned-off Foreman stands
    down at once, the agent could otherwise turn the gate off and commit on the next call (found in review). Each
    part of the line on its own, linear searches only."""
    for part in re.split(r"[;&|\n]+", command or ""):
        if not _HERMES.search(part):
            continue
        if (_PLUGIN_OFF.search(part) and _FOREMAN_WORD.search(part)) or (_CONFIG_WRITE.search(part)
                                                                        and _PLUGINS_WORD.search(part)):
            return True
    return False


# Hermes's config file, where `plugins.disabled` turns Foreman off: named by a path through a Hermes home.
_CONFIG_NAME = re.compile(r"(?i)config\.ya?ml")
# A Hermes home as the shell spells it (`~/.hermes`, `$HOME/.hermes`, `$HERMES_HOME`, a profile in either), and its
# config file there.
_HOME_SPELT = r"(?:(?:~|\$\{?HOME\}?)/\.hermes|\$\{?HERMES_HOME\}?)(?:/profiles/[^/]+)?"
_HOME_TEXT = re.compile(r"(?i)^%s/?$" % _HOME_SPELT)
_HOME_CONFIG_TEXT = re.compile(r"(?i)^%s/config\.ya?ml$" % _HOME_SPELT)
# What a program does with a file it is given: print its own arguments, read the file, or write it.
_CONFIG_PRINTERS = {"echo", "printf", "write-output", "write-host"}
_CONFIG_READERS = {"cat", "less", "more", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "ls", "stat", "file",
                   "diff", "cmp", "bat", "jq", "get-content", "select-string", "type", "test", "[", "md5sum", "shasum",
                   "sha256sum", "realpath", "readlink", "dirname", "basename", "sed", "yq"}
# these write the file with -i / --in-place / --inplace (`perl` and `awk` can write a file otherwise too: they ask)
_CONFIG_IN_PLACE = {"sed", "yq", "perl", "gawk"}
# git commands that rewrite a working tree's file (in a Hermes home that is itself a repository)
_GIT_FILE_WRITES = {"checkout", "restore", "rm", "mv", "reset", "stash", "apply", "am", "switch", "merge", "pull",
                    "cherry-pick", "revert", "clean", "config"}
_CONFIG_EDITORS = {"vi", "vim", "nvim", "view", "nano", "pico", "emacs", "code", "ed", "ex", "micro", "hx", "kak", "joe",
                   "subl", "gedit", "notepad", "tee", "truncate", "touch", "rm", "unlink", "shred"}
_CONFIG_COPIERS = {"cp", "mv", "install", "rsync", "ln", "copy", "move", "copy-item", "move-item", "scp", "ditto"}
# Options whose value is text, not a file: a commit's message, a pull request's title and body.
_TEXT_OPTS = {"-m", "--message", "-b", "--body", "-t", "--title"}
_HERMES_CONFIG_BLOCK = ("Foreman blocked this call: changing Hermes's config.yaml (where plugins are turned off) is the "
                        "user's decision. Read it if you need to; if a setting must change, tell the user which and why.")
_HERMES_CONFIG_ASK = ("`%s` names Hermes's config.yaml (where plugins are turned off), and Foreman cannot tell whether "
                      "it changes it. Approve only if it does not, or if you want that change.")


def _hermes_home_dirs() -> list:
    """The Hermes homes on this machine, canonical: Hermes's own (``hermes_homes``), ``$HERMES_HOME`` and
    ``~/.hermes``."""
    homes = hermes_homes() + [os.environ.get("HERMES_HOME") or "", os.path.expanduser(os.path.join("~", ".hermes"))]
    return list(dict.fromkeys(_canon(h) for h in homes if h))


def _is_hermes_home(word: str, homes: list) -> bool:
    for w in (word.replace("\\", "/"), word.replace("\\", "")):
        if _HOME_TEXT.match(w):
            return True
        path = os.path.expanduser(w)
        if os.path.isabs(path) and _canon(path) in homes:
            return True
    return False


def _is_hermes_config(word: str, homes: list, in_home: bool = False) -> bool:
    """``word`` (as written: ``conf\\ig.yaml`` is ``config.yaml`` to the shell) is the config.yaml of a Hermes home or
    of one of its profiles; a bare ``config.yaml`` too after a ``cd`` into a home (``in_home``)."""
    for w in (word.replace("\\", "/"), word.replace("\\", "")):
        if _HOME_CONFIG_TEXT.match(w) or (in_home and re.match(r"(?i)^(?:\./)?config\.ya?ml$", w)):
            return True
        path = os.path.expanduser(w)
        if not os.path.isabs(path) or not _CONFIG_NAME.fullmatch(os.path.basename(path)):
            continue
        folder = _canon(os.path.dirname(path))
        if folder in homes or (os.path.basename(os.path.dirname(folder)) == "profiles"
                               and _canon(os.path.dirname(os.path.dirname(folder))) in homes):
            return True
    return False


def _hermes_config_verdict(command: str) -> Optional[str]:
    """"block" for a command that writes Hermes's config.yaml (a redirection into it, ``sed -i``, ``tee``, an editor,
    a copy onto it), "ask" for a program Foreman does not know that names it, None otherwise: reading it, printing its
    name, a commit message that mentions it (found in a review: ``sed -i`` on it turned Foreman off with no question,
    and the first guard refused any command that so much as named it)."""
    if not _CONFIG_NAME.search(command.replace("\\", "")):
        return None
    homes, in_home, verdict = _hermes_home_dirs(), False, None
    for words in segments(command):
        targets = [words[k + 1] for k, w in enumerate(words[:-1]) if isinstance(w, _Redir)
                   and (w.startswith(">") or w == "<>") and "&" not in w]
        if any(_is_hermes_config(t, homes, in_home) for t in targets):
            return "block"
        words = _strip_redirs(words)[0]
        while words and (_ASSIGNMENT.match(words[0]) or _prog(words[0]) in _WRAPPERS):
            words = words[1:] if _ASSIGNMENT.match(words[0]) else _skip_wrapper(words)
        if not words:
            continue
        prog, args = _prog(words[0]), list(words[1:])
        if prog in _CD:
            target = next((w for w in args if not w.startswith("-")), "")
            in_home = bool(target) and _is_hermes_home(target, homes)
            continue
        here_home = in_home
        if prog in ("git", "gh"):  # a message or a title that mentions it is text
            args = [a for k, a in enumerate(args) if not (k and args[k - 1] in _TEXT_OPTS)
                    and a.partition("=")[0] not in _TEXT_OPTS]
        if prog == "git":  # `git -C ~/.hermes checkout -- config.yaml`: the home's own repository rewrites it
            k = 0
            while k < len(args) and args[k].startswith("-"):
                if args[k] in ("-C", "-c") and k + 1 < len(args):
                    here_home = _is_hermes_home(args[k + 1], homes) if args[k] == "-C" else here_home
                    k += 1
                k += 1
            if k < len(args) and args[k] in _GIT_FILE_WRITES and any(
                    _is_hermes_config(a.partition("=")[2] if a.startswith("-") else a, homes, here_home)
                    for a in args[k + 1:]):
                return "block"
            continue  # any other git command only reads it (`git -C ~/.hermes diff config.yaml`)
        operands = [a for a in args if not a.startswith("-")]
        if prog in _CONFIG_COPIERS and operands and (
                _is_hermes_config(operands[-1], homes, in_home) or (_is_hermes_home(operands[-1], homes) and any(
                    _CONFIG_NAME.fullmatch(os.path.basename(a.replace("\\", "/"))) for a in operands[:-1]))):
            return "block"  # copied or moved onto it, or into a home under its name
        if prog in ("mv", "move", "move-item") and any(_is_hermes_config(a, homes, in_home) for a in operands[:-1]):
            return "block"  # moved away: as good as removed
        if prog == "dd" and any(a.startswith("of=") and _is_hermes_config(a[3:], homes, in_home) for a in args):
            return "block"
        if not any(_is_hermes_config(a.partition("=")[2] if a.startswith("-") else a, homes, here_home)
                   for a in args):
            continue
        if prog in _CONFIG_EDITORS or (prog in _CONFIG_IN_PLACE and any(
                re.match(r"^(?:-[A-Za-z]*i|--in-?place)", a) for a in args)):
            return "block"
        if prog not in _CONFIG_PRINTERS | _CONFIG_READERS | _CONFIG_COPIERS:
            verdict = "ask"
    return verdict


def _writes_hermes_config(args: dict) -> bool:
    """A ``write_file`` or ``patch`` whose path, or a file its patch names, is a Hermes home's config.yaml."""
    paths = [args.get("path")]
    if isinstance(args.get("patch"), str):
        paths += [p for p, _old, _new, _is_new in _v4a_files(args["patch"])]
    paths = [p for p in paths if isinstance(p, str) and _CONFIG_NAME.search(p.replace("\\", ""))]
    homes = _hermes_home_dirs() if paths else []
    return any(_is_hermes_config(p, homes) for p in paths)


def _tool_command(tool_name: str, args) -> Optional[str]:
    """The shell input a tool call runs: the terminal's command, or what ``process_manage`` writes to a background
    process (``write``, ``submit``)."""
    if not isinstance(args, dict):
        return None
    if tool_name in TERMINAL_TOOLS:
        command = args.get("command")
    elif tool_name in PROCESS_TOOLS and args.get("action") in ("write", "submit"):
        command = args.get("data")
    else:
        return None
    return command if isinstance(command, str) else None


def on_pre_tool_call(tool_name: str = "", args=None, task_id: str = "", **kwargs) -> Optional[dict]:
    """The hook Hermes calls. Inside it nothing is sent anywhere (``pipeline.hook_context``)."""
    if tool_name not in TERMINAL_TOOLS and tool_name not in WRITE_TOOLS and tool_name not in PROCESS_TOOLS:
        return None  # the common case, before anything else
    command = _tool_command(tool_name, args)
    if command is not None and _switches_foreman_off(command):
        return {"action": "block", "message": "Foreman blocked this command: turning Foreman off or changing the "
                "plugins configuration is the user's decision (Hermes Market → Installed, or their own terminal). "
                "If Foreman is in the way, tell the user why."}
    config = _hermes_config_verdict(command) if command is not None else None
    if config == "block" or (tool_name in WRITE_TOOLS and isinstance(args, dict) and _writes_hermes_config(args)):
        return {"action": "block", "message": _HERMES_CONFIG_BLOCK}
    if turned_off():
        return None
    from . import pipeline
    sid = kwargs.get("session_id")
    token = _HOOK_SESSION.set(sid if isinstance(sid, str) else "")
    try:
        with pipeline.hook_context():
            result = _pre_tool_call(tool_name, args, task_id)
    finally:
        _HOOK_SESSION.reset(token)
    if config == "ask" and not (result and result.get("action") == "block"):  # what the gate refuses stays refused
        return _printable(_approve("\n\n".join([_HERMES_CONFIG_ASK % _short(command, 80)] + (
            [result["message"]] if result else [])), [_once()]))
    return _printable(result)


def _printable(result: Optional[dict]) -> Optional[dict]:
    """A hook's answer as the person and the agent read it: each of its lines through ``detector.printable``, so
    no escape sequence, control character or bidirectional override from a path, a command or git's words that a
    message quotes reaches the screen (each quote is also put on one line where it is written)."""
    if isinstance(result, dict) and isinstance(result.get("message"), str):
        result = dict(result, message="\n".join(detector.printable(l) for l in result["message"].split("\n")))
    return result


def _pre_tool_call(tool_name: str = "", args=None, task_id: str = "") -> Optional[dict]:
    if tool_name not in TERMINAL_TOOLS and tool_name not in WRITE_TOOLS and tool_name not in PROCESS_TOOLS:
        return None
    if not isinstance(args, dict):
        return None
    if tool_name in TERMINAL_TOOLS or tool_name in PROCESS_TOOLS:
        command = _tool_command(tool_name, args)
        if command is None:
            return None
        if _names_store(command):
            return _store_guard()
        exported = _exported_hook_env(command)
        if exported:
            return {"action": "block", "message": "Foreman blocked `%s`: the terminal keeps it for later commands, so "
                    "every commit and push would skip the repository's git hooks. Leave the hooks on; if a hook fails, "
                    "fix what it reports." % _short(exported, 60)}
        if not _quick(command):
            return None
        try:
            task = task_id if isinstance(task_id, str) else ""
            if tool_name in PROCESS_TOOLS:
                return gate_process_input(command, args.get("session_id"), task)
            workdir = args.get("workdir") if isinstance(args.get("workdir"), str) else None
            return gate_command(command, workdir, task_id=task)
        except Exception as e:  # never raise: Hermes would block the tool with a stack trace instead
            logger.warning("foreman: pre_tool_call failed", exc_info=True)
            return _approve("Foreman could not inspect `%s`: %s: %s. Approve only if you have checked the change "
                            "yourself." % (_short(command, 120), type(e).__name__, _short(e, 300)), [_once()])
    try:
        return gate_write(tool_name, args, task_id=task_id if isinstance(task_id, str) else "")
    except Exception:
        logger.warning("foreman: write gate failed", exc_info=True)
        return None


# Foreman's own state in its data directory: the exceptions the user granted, the repository pinned per session,
# the reject comments waiting for `gh`, and saved model reviews. Only the user's /foreman commands change them.
STORE_FILES = (grants.GRANTS_FILE, "foreman-board.json", "foreman-notify.json", "foreman-asked-review")
# Store entries whose names are common elsewhere (a CI "pipeline.json"): guarded only inside Foreman's data directory,
# so the agent cannot write fake "waiting for you" cards, and a repository's own pipeline.json stays usable.
STORE_DIRS = ("outbox", "reviews", "notify", "running", "pipeline.json", "pipeline-meta.json")
_STORE_DIR_TEXT = re.compile(r"(?:plugin-data/foreman|\.foreman)/(?:%s)(?:/|$|[\s\"'])"
                             % "|".join(re.escape(d) for d in STORE_DIRS))
# Foreman's own commands that name the store (/foreman reject's `gh pr comment --body-file <outbox file>`, a
# notification's `hermes send --file <notify/msg file>`) need no exemption: they run through ctx.dispatch_tool ->
# tools.registry.dispatch, which calls the tool's handler without firing pre_tool_call (that hook fires in
# model_tools, on the agent's own tool calls only; checked in Hermes 0.23.0). The same command from the agent is
# refused like any other that names the store.


def _store_dirs_text() -> list:
    """The store directories as they are spelt on this machine (lower case, forward slashes)."""
    try:
        base = grants.store_dir().replace("\\", "/").rstrip("/").lower()
    except Exception:
        return []
    return [base + "/" + d for d in STORE_DIRS]


def _names_store(text: str) -> bool:
    """True when ``text`` (a command, a patch or a path) names one of Foreman's store files or directories."""
    low = (text or "").lower().replace("\\", "/")
    return (any(name in low for name in STORE_FILES) or bool(_STORE_DIR_TEXT.search(low + " "))
            or any(d in low for d in _store_dirs_text()))


def _is_store_path(path) -> bool:
    """Foreman's store, however the path is spelt (case, trailing dots or spaces that Windows drops)."""
    if not isinstance(path, str) or not path:
        return False
    clean = path.replace("\\", "/").rstrip("/ ")
    name = os.path.basename(os.path.normpath(clean)).rstrip(". ")
    if os.path.normcase(name).lower() in STORE_FILES:
        return True
    return _names_store(os.path.abspath(os.path.expanduser(clean)) + "/")


def _store_guard() -> dict:
    return {"action": "block", "message": "Foreman blocked this call: Foreman's own state (its exceptions, the "
                                          "pinned repository, reject comments, saved reviews, the pipeline) changes "
                                          "only through the user's `/foreman` commands."}


def gate_command(command: str, workdir: Optional[str] = None, task_id: str = "", at_once: bool = True) -> Optional[dict]:
    """``at_once``: it runs now and as it is written, by a shell of its own; the input of a process that is already running does not."""
    deadline = time.monotonic() + HOOK_BUDGET_SECONDS
    first = parse_actions(command, os.sep)
    if not first:  # nothing gated: skip resolving the session directory
        return None
    cwd = None

    def where():
        nonlocal cwd
        if cwd is None:
            if workdir and os.path.isabs(os.path.expanduser(workdir)):
                cwd = os.path.normpath(os.path.expanduser(workdir))  # explicit: never replaced by another candidate
            else:
                base = session_cwd(task_id, deadline=deadline) or _UNKNOWN_DIR
                cwd = _resolve(base, workdir) if workdir else base
        return cwd

    merge = next((a for a in first if a.kind == "pr-merge"), None)
    # `gh api graphql -F query=@q.graphql`: read where the command runs. Not after a subshell, whose `cd` this
    # parser would carry past it: the file stays unseen.
    if merge is not None and not merge.args and "(" not in command:
        merge = next((a for a in parse_actions(command, where(), located=bool(workdir)) if a.kind == "pr-merge"),
                     None)
    if merge is not None:  # never `approve`: "always", a session answer or YOLO would let later merges through
        if merge.args == [_UNSEEN_QUERY]:
            return {"action": "block", "message": "Foreman blocked `gh api graphql`: the shell fills its query in when "
                    "it runs (a substitution or a variable), so Foreman cannot read whether it merges. Write the query "
                    "in single quotes and pass values as GraphQL variables: `gh api graphql -f "
                    "query='query($o: String!) { … }' -f o=\"$OWNER\"`."}
        if merge.args == [_UNSEEN_GH]:
            return {"action": "block", "message": "Foreman blocked this `gh` command: the shell fills in which command "
                    "it is when it runs, so Foreman cannot read whether it merges. Write the command out."}
        refusal = "Merging is the user's decision. Ask them to run `/foreman merge %s`." % _merge_target(merge.args)
        if not at_once:
            return {"action": "block", "message": refusal}
        from . import agent_merge  # what the repository's base says of it, and one exact command
        return agent_merge.decide(command, merge.args, where, deadline, refusal)
    if any(a.kind == "hooks-config" for a in first):
        return {"action": "block", "message": "Foreman blocked `git config core.hooksPath`: it switches the "
                "repository's git hooks off or elsewhere. Leave the hooks in place; if a hook fails, fix what it "
                "reports. If the repository's setup needs it, ask the user to run it."}
    actions = parse_actions(command, where(), located=bool(workdir))
    if not actions:
        return None
    unknown = [a for a in actions if _inside(a.cwd, _canon(_UNKNOWN_DIR))]
    if unknown:  # the command depends on a directory Foreman could not determine
        return {"action": "block", "message": "Foreman blocked %s: it cannot tell which repository this runs in. "
                "Re-run it with `workdir` set to the repository, or as `git -C <repo> ...`."
                % _LABELS[unknown[0].kind]}
    for a in actions:  # a folder the shell fills in: never read as the literal text, nor its `..` as a way back
        if _inside(a.cwd, _canon(_EXPANDED_DIR)):
            a.unread = a.unread or _EXPANDED % _LABELS[a.kind]
    what = ", ".join(dict.fromkeys(_LABELS[a.kind] for a in actions))
    combined = next((a for a in actions if a.preceded_by), None)
    if combined is not None:
        return {"action": "block", "message": "Foreman blocked %s: run %s as its own command (not after %s in the same "
                "line) so Foreman can inspect what it records." % (what, _LABELS[combined.kind], combined.preceded_by)}
    unread = [a for a in actions if a.unread]
    if unread and not any(a.hooks_bypassed for a in actions):  # a bypass is refused below, whatever else it does
        return _unread(actions, unread, what, deadline)
    total, passing = Outcome(lasting=True), False  # lasting only while every error is one that lasts
    for act in actions:
        try:
            o = evaluate(act, deadline)
        except Exception as e:
            o = Outcome(errors=["%s: %s" % (type(e).__name__, _short(e, 0))])
        passing = passing or (bool(o.errors) and not o.lasting)
        total.findings += o.findings
        total.reasons += o.reasons
        total.notes += o.notes
        total.sarif_notes += o.sarif_notes
        total.state += o.state
        total.repos += o.repos
        total.whole += o.whole
        errors = ["%s in %s: %s" % (_LABELS[act.kind], _short(act.cwd, 0), err) for err in o.errors]
        total.errors += errors
        total.parts.append(replace(o, errors=errors))
    total.lasting, total.here = not passing, all(a.kind == "commit" for a in actions)
    if not (total.errors and total.lasting):
        # The message is shown cleaned (one line per quoted value), so two commands that differ only in what the
        # cleaning folds (a line break, a zero-width character, where one argument ends) could share it: an
        # "always" answer covers the command as it was written, never another one shown the same way. Only an
        # error that lasts (a directory not on this host) stays keyed on its place and kind.
        total.state.append(json.dumps([command, [[a.kind, a.cwd, list(a.args), list(a.inline_config)]
                                                 for a in actions]], separators=(",", ":")))
    result = directive(what, total)
    _pipeline_gate(total, what, result, deadline)
    return result


def _as_it_is_now(act: Action) -> Action:
    """``act`` with what the shell fills in read as what it most often is: the current branch, on ``origin``."""
    if act.kind != "push" or not act.unread:
        return act
    args, places = [], 0
    for a in act.args:
        if a.startswith("-"):
            if not _expands(a):
                args.append(a)
            continue
        source = a.partition(":")[0].lstrip("+")
        written = places and source and not re.search(r"[$`]", source)  # `release:$DEST`: what is pushed is written out
        args.append(a if not _expands(a) else _Word(("+" if a.startswith("+") else "") + source if written else "HEAD" if places else "origin"))
        places += 1
    return replace(act, args=args)


def _unread(actions: list, unread: list, what: str, deadline: float) -> dict:
    """A command Foreman cannot read whole. What it can read in the folder still counts: a skipped test that is staged,
    or on the current branch, is refused as ever, not turned into a question that does not mention it (and that YOLO
    answers by itself). With nothing found, a person is asked."""
    seen = Outcome()
    for act in actions:
        if act.elsewhere or _inside(act.cwd, _canon(_EXPANDED_DIR)):
            continue
        try:
            o = evaluate(_as_it_is_now(act), deadline)
        except Exception as e:
            logger.info("foreman: could not look at an unread command: %s", _short(e))
            continue
        seen.findings += o.findings
        seen.repos += o.repos
        seen.sarif_notes += o.sarif_notes
        seen.parts.append(Outcome(repos=o.repos, errors=([act.unread] if act.unread else []) + o.errors))
    blocking, waiting = _split_by_repo(seen.findings)
    why = list(dict.fromkeys(a.unread for a in unread))
    if blocking or waiting:
        result = directive(what, seen)
    else:
        seen.errors, result = why, _approve("\n\n".join(why), [_once()])
    _pipeline_gate(seen, what, result, deadline)
    return result


def _process_cwd(session_id) -> Optional[str]:
    """The directory a background process started in, from Hermes's process registry (an internal, read guarded);
    None when it is not known or not on this host."""
    try:
        from terminal_backends.process_registry import process_registry
        session = process_registry.get(str(session_id)) if session_id is not None else None
        cwd = getattr(session, "cwd", None)
    except Exception:
        return None
    return cwd if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd) else None


def gate_process_input(data: str, session_id=None, task_id: str = "") -> Optional[dict]:
    """``process_manage`` input that holds a gated command, read as a terminal command where the process started.
    What would be refused there is refused; anything else asks a person, once: the process may have moved since
    it started, and Foreman cannot tell what reads its input (found in a review: this input was never read)."""
    if not parse_actions(data, os.sep):
        return None
    cwd = _process_cwd(session_id)
    result = gate_command(data, cwd or _UNKNOWN_DIR, task_id=task_id, at_once=False)  # unknown: refused as a place Foreman cannot tell
    if result is not None and result.get("action") == "block":
        return result
    note = ("This is input to the background process %s, read as a command run in %s, where it started. A process can "
            "move to another directory, and Foreman cannot tell what reads its input: approve only if you have checked "
            "what it publishes." % (_short(str(session_id), 40), _short(cwd, 0)))
    return _approve("\n\n".join([note] + ([result["message"]] if result else [])), [_once()])


def _pipeline_gate(outcome: Outcome, what: str, result: Optional[dict], deadline: float) -> None:
    """Put the gate's decision on the pipeline item of each repository's current branch. Never raises, and skips it
    when the hook's time is nearly spent."""
    if time.monotonic() > deadline - 2:
        return
    try:
        from . import pipeline
        blocked = bool(result) and result.get("action") == "block"
        roots = list(dict.fromkeys(outcome.repos))
        for root in roots:
            own = outcome if len(roots) == 1 else _own(outcome, root)
            blocking = [f for f in _dedupe(own.findings)
                        if not f.allowed or not _repo_of(f) or not grants.is_granted(f.fingerprint, _repo_of(f))]
            if blocked and (blocking or own.reasons or own is outcome):
                status = "fail"
                first = blocking[0] if blocking else None
                detail = ("%d blocker(s): %s" % (len(blocking), ", ".join(dict.fromkeys(f.rule for f in blocking)))
                          if blocking else _one(own.reasons[0] if own.reasons else "blocked"))
                event = "Gate blocked %s: %s" % (what, "%s in %s" % (first.message, first.location) if first
                                                  else detail)
            elif own.errors:
                status, detail = "pending", "INCOMPLETE: %s" % _one(own.errors[0])
                event = "Gate could not inspect %s: %s" % (what, _one(own.errors[0]))
            elif result and not blocked and (own.notes or own is outcome):
                # an approval asked for what Foreman noted (several branches pushed...): a person decides
                why = _one(next((n for n in own.notes if n), "") or result.get("message") or "approval asked")
                status, detail = "pending", "NEEDS YOUR OK: " + why
                event = "Gate asked for your approval of %s: %s" % (what, why)
            else:
                status, detail = "pass", "CLEAN"
                event = ("Gate found nothing here; it blocked %s for another repository" if blocked
                         else "Gate passed %s") % what
            ref = pipeline.local_ref(root, deadline=deadline)
            scans = [(w["branch"], _evidence_of(w)) for w in outcome.whole if w["root"] == root]
            mine = [e for branch, e in scans if branch == ref.branch and e["head"] == ref.head]
            pipeline.record_gate(ref, status, detail, event, evidence=mine[-1] if mine else None)
            for branch, e in scans:
                if e not in mine:  # another branch than the current one was pushed
                    pipeline.record_evidence(pipeline.Ref(ref.slug, root, "branch", branch=branch), **e)
    except Exception:
        logger.warning("foreman: cannot record the gate on the pipeline", exc_info=True)


def _evidence_of(whole: dict) -> dict:
    """What ``pipeline.record_evidence`` takes, of a scan of the whole change (``_whole_change``)."""
    blocking, waiting, until = grants.judged(_dedupe(whole["findings"]), whole["root"])
    if blocking:
        status, detail = "fail", "%d blocker(s): %s" % (len(blocking), ", ".join(dict.fromkeys(f.rule for f in blocking)))
    elif waiting:
        status, detail = "pending", "NEEDS YOUR OK: %d marked finding(s)" % len(waiting)
    else:
        status, detail = "pass", "CLEAN"
    return {"head": whole["head"], "base": whole["base"], "status": status, "detail": detail, "until": until}


def _own(outcome: Outcome, root: str) -> Outcome:
    """What of a command about several repositories is about ``root``. What no repository is known for counts for all."""
    parts = [p for p in outcome.parts or [outcome] if root in p.repos or not p.repos]
    return Outcome(findings=[f for f in outcome.findings if _repo_of(f) in (root, "")],
                   reasons=[r for p in parts for r in p.reasons], notes=[n for p in parts for n in p.notes],
                   errors=[e for p in parts for e in p.errors])


def _one(text: str, limit: int = 160) -> str:
    return _short(str(text or ""), limit)


# ─── Writes to test files ────────────────────────────────────────────────────

def _new_marker_lines(old_text: str, new_text: str, new_file: bool = False, path: Optional[str] = None) -> list:
    """(line, next non-empty line) for each line of ``new_text`` with a skip marker that ``old_text`` did not already
    have. In a new file a conditional skip is legitimate."""
    def counts(kind):
        return kind == "skip" or (kind == "conditional" and not new_file)

    before = Counter(" ".join(l.split()) for l in detector.pieces(old_text or "", path)
                     if detector.skip_marker_at(l, path))
    # every place a reader may break a line (a lone "\r" ends a line for Python): what the write would add is judged
    # piece by piece, as ``_read`` already reads the old side
    lines = detector.pieces(new_text or "", path)
    added = []
    for i, l in enumerate(lines):
        if counts(detector.skip_marker_at(l, path)):
            key = " ".join(l.split())
            if before[key] > 0:
                before[key] -= 1
            else:
                added.append((l.strip(), detector.skip_identity(l, reversed(lines[:i]), lines[i + 1:])))
    return added


def _read(path: str) -> str:
    try:
        if os.path.getsize(path) > _MAX_READ_BYTES:
            return ""
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _repo_relative(path: str) -> tuple:
    """(repository root or None, path relative to it with forward slashes)."""
    root = detector.find_repo(os.path.dirname(path) or ".")
    if root:
        try:
            # git reports the real path of the root (/private/var on macOS, a long name for a Windows 8.3 one), so
            # the directory of the file must be resolved too, or the "relative" path climbs out of the repository.
            real = os.path.join(os.path.realpath(os.path.dirname(path) or "."), os.path.basename(path))
            return root, os.path.relpath(real, os.path.realpath(root)).replace("\\", "/")
        except ValueError:
            pass
    return None, path.replace("\\", "/")


def _v4a_files(patch: str) -> list:
    """(path, old side, new side, is new file) per file of a V4A patch; each side keeps the context lines."""
    files, cur = [], None
    for line in detector.lines_of(patch):
        m = re.match(r"^\*\*\* (Update|Add) File:\s*(.+?)\s*$", line)
        if m:
            cur = [m.group(2), [], [], m.group(1) == "Add"]
            files.append(cur)
            continue
        if line.startswith("*** "):
            cur = None if not line.startswith("*** Move to:") else cur
            continue
        if cur is None or line.startswith("@@"):
            continue
        if line.startswith("+"):
            cur[2].append(line[1:])
        elif line.startswith("-"):
            cur[1].append(line[1:])
        else:  # context
            cur[1].append(line[1:])
            cur[2].append(line[1:])
    return [(p, "\n".join(r), "\n".join(a), new) for p, r, a, new in files]


_SARIF_SUFFIXES = (".sarif", ".sarif.json")
_MAX_WALK_UP = 64
# (repository root, HEAD) -> the report paths the base's .foreman.json names. Resolving the base costs several git
# calls (remote, symbolic-ref, merge-base, show); HEAD changing (a commit, a checkout) drops the entry.
_SARIF_CACHE: dict = {}
_SARIF_CACHE_MAX = 32


def _config_mentions_sarif(directory: str) -> Optional[bool]:
    """Walking up from ``directory`` to the first directory that holds ``.git``: True when a ``.foreman.json`` on
    the way mentions ``sarif``, False when none does, None when no ``.git`` was found. No git calls."""
    d = os.path.abspath(directory)
    for _ in range(_MAX_WALK_UP):
        config = os.path.join(d, detector.CONFIG_FILE)
        if os.path.isfile(config) and "sarif" in _read(config).lower():
            return True
        if os.path.exists(os.path.join(d, ".git")):
            return False
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return None


def _may_be_sarif_target(paths: list, task_id: str = "") -> bool:
    """A git-free prefilter: a written path can be a gated SARIF report only when it looks like one, or when the
    repository around it has a .foreman.json that mentions ``sarif``. A relative path is tried against every
    candidate session directory (found without git); when none settles it, the full check runs."""
    if any(p.lower().endswith(_SARIF_SUFFIXES) for p in paths):
        return True
    bases = None
    for path in paths:
        full = os.path.expanduser(path)
        if os.path.isabs(full):
            dirs = [os.path.dirname(full)]
        else:
            if bases is None:
                bases = [d for d, _how in cwd_candidates(task_id)]
            dirs = [os.path.dirname(os.path.join(b, full)) for b in bases]
            if not dirs:
                return True  # no candidate directory to look in without git: run the full check
        if any(_config_mentions_sarif(d) for d in dirs):  # None (no .git above it): not in a repository
            return True
    return False


def _sarif_reports(repo: Repo) -> list:
    head = repo.try_git("rev-parse", "--verify", "-q", "HEAD^{commit}") or ""
    key = (os.path.normcase(repo.root), head)
    if key not in _SARIF_CACHE:
        if len(_SARIF_CACHE) >= _SARIF_CACHE_MAX:
            _SARIF_CACHE.clear()
        _SARIF_CACHE[key] = detector.sarif_paths_at_base(repo)
    return _SARIF_CACHE[key]


def _sarif_write_guard(paths: list, task_id: str = "") -> Optional[dict]:
    """Block a write to a report that the base's .foreman.json names under ``sarif``: emptying it (``runs: []`` is a
    valid clean scan) or adding a suppression would rig the gate. The scanner regenerates it; the agent does not edit
    it."""
    paths = [p for p in paths if isinstance(p, str) and p]
    if not paths or not _may_be_sarif_target(paths, task_id):
        return None  # the common case: no git at all on an ordinary write
    deadline = time.monotonic() + HOOK_BUDGET_SECONDS
    cwd = None
    for path in paths:
        cwd = cwd or session_cwd(task_id, deadline=deadline) or os.getcwd()
        root, rel = _repo_relative(_resolve(cwd, path))
        if not root:
            continue
        key = posixpath.normpath(rel)
        reports = _sarif_reports(Repo(root, deadline=deadline))
        fold = (lambda p: p.lower()) if os.name == "nt" else (lambda p: p)
        if any(fold(r) == fold(key) for r in reports):
            return {"action": "block", "message": "Foreman blocked this write: %s is a SARIF report that %s names as a "
                    "gate. Run the scanner again to regenerate it; do not edit it." % (_short(rel, 0),
                                                                                      detector.CONFIG_FILE)}
    return None


def gate_write(tool_name: str, args: dict, task_id: str = "") -> Optional[dict]:
    edits = []  # (path, old text or None to read it, new text or None to build it, new file or None to check)
    if _is_store_path(args.get("path")):
        return _store_guard()
    targets = [args.get("path")]
    if tool_name != "write_file" and isinstance(args.get("patch"), str):
        targets += [p for p, _old, _new, _is_new in _v4a_files(args["patch"])]
    guard = _sarif_write_guard(targets, task_id)
    if guard:
        return guard
    if tool_name == "write_file":
        path, content = args.get("path"), args.get("content")
        if isinstance(path, str) and isinstance(content, str) and detector.any_skip_marker(content, path):
            edits.append((path, None, content, None))
    else:
        patch = args.get("patch")
        if isinstance(patch, str) and (args.get("mode") == "patch" or not args.get("old_string")):
            if _names_store(patch):
                return _store_guard()
            edits += [(p, old, new, is_new) for p, old, new, is_new in _v4a_files(patch)
                      if detector.any_skip_marker(new, p)]
        new = args.get("new_string")
        if isinstance(args.get("path"), str) and isinstance(new, str) and detector.any_skip_marker(new, args["path"]):
            edits.append((args["path"], ("replace", args.get("old_string") or "", bool(args.get("replace_all"))),
                          new, False))
    if not edits:
        return None
    cwd = session_cwd(task_id) or os.getcwd()  # only to resolve a relative path; Foreman then finds its repository
    by_root = {}  # each file's repository -> its findings: a write may span several repositories
    for path, old, new, is_new in edits:
        full = _resolve(cwd, path)
        root, rel = _repo_relative(full)
        findings = by_root.setdefault(root or "", [])
        if not detector.is_test_path(rel):
            continue
        if is_new is None:
            is_new = not os.path.exists(full)
        if isinstance(old, tuple):  # patch replace: rebuild the file as it will be, to know the test that follows
            _kind, old_string, replace_all = old
            current = _read(full)
            if old_string and old_string in current:
                old, new = current, current.replace(old_string, new, -1 if replace_all else 1)
            else:
                old = old_string
        elif old is None:
            old = _read(full)
        elif not is_new and old:  # a V4A update: its old side found once in the file gives the file as it will be,
            current = _read(full)  # so a skip called in a test is bound to that test, not to the patch's context
            if current.count(old) == 1:
                old, new = current, current.replace(old, new, 1)
        for line, following in _new_marker_lines(old, new, new_file=is_new, path=rel):
            findings.append(detector.finding("test-skipped", rel, 0, allowed=MARKER in line, content=line,
                                             following=following))
    blocking, waiting, blocked_in = [], [], []
    for root, findings in by_root.items():
        b, w = split_marked(findings, root)
        blocking += b
        waiting += w
        if root and (b or w):
            blocked_in.append((root, b + w))
    if not (blocking or waiting):
        return None
    parts = ["Foreman blocked this %s: it switches off a test." % tool_name, _list(blocking + waiting)]
    if waiting:
        parts.append(_ASK_USER)
    for root, mine in blocked_in:
        try:
            from . import pipeline
            pipeline.record_gate(pipeline.local_ref(root), "fail", "%d blocker(s): test-skipped" % len(mine),
                                 "Gate blocked a write: test skipped in %s" % mine[0].location)
        except Exception:
            logger.warning("foreman: cannot record the write on the pipeline", exc_info=True)
    return {"action": "block", "message": "\n".join(parts)}


# ─── pre_verify ──────────────────────────────────────────────────────────────

def on_pre_verify(coding: bool = False, attempt: int = 0, changed_paths=None, session_id: str = "",
                  **kwargs) -> Optional[dict]:
    """The deterministic gate first (one nudge per turn, as always); with ``auto_review: finish`` and a CLEAN gate,
    the review loop (``finish.step``), which only reads stored reviews: the model runs in the tool, never here.
    Inside it nothing is sent anywhere: a notification is queued and sent from the next /foreman command or tool."""
    try:
        if not coding or turned_off():
            return None
        from . import pipeline
        with pipeline.hook_context():
            return _printable(_pre_verify(attempt, changed_paths, session_id))
    except Exception:
        logger.warning("foreman: pre_verify failed", exc_info=True)
        return None


def _pre_verify(attempt, changed_paths, session_id) -> Optional[dict]:
    try:
        attempt = attempt if isinstance(attempt, int) else 0
        sid = session_id if isinstance(session_id, str) else ""
        from . import pipeline
        finish_level = pipeline.level() == "finish"
        if attempt and not finish_level:
            return None
        if finish_level and not attempt:
            pipeline.nudge_clear("turn:%s|" % sid)  # a new turn: the last turn's nudge marks do not carry over
            pipeline.nudge_clear("owner:turn:%s|" % sid)
        deadline = time.monotonic() + HOOK_BUDGET_SECONDS
        unread, waiting = {}, {}
        roots, blockers = _scan_changed(changed_paths or [], deadline, sid, unread, waiting)
        _pipeline_verify(roots, blockers, deadline, unread, waiting)
        if blockers:
            return None if attempt else _blockers_directive(roots, blockers)
        # not while the diff could not be read, nor while a marked finding waits for a person; an unreadable report
        # does not stop the review, but its gate stays INCOMPLETE and the change never becomes ready
        if not roots or not finish_level or isinstance(unread.get(roots[0]), GitError) or waiting.get(roots[0]):
            return None
        from . import finish
        return finish.step(roots[0], sid, attempt, deadline)
    except Exception:
        logger.warning("foreman: pre_verify failed", exc_info=True)
        return None


def _pipeline_verify(roots: list, blockers: list, deadline: float, unread: Optional[dict] = None,
                     waiting: Optional[dict] = None) -> None:
    """The end-of-turn scan on the pipeline: the gate fails with the blockers, waits where something could not be
    read (``unread``: root -> why) or where marked findings wait for a person (``waiting``: root -> findings), else
    passes."""
    if time.monotonic() > deadline - 2:
        return
    try:
        from . import pipeline
        for root in roots:
            mine = [f for r, f in blockers if r == root]
            if mine:
                pipeline.record_gate(pipeline.local_ref(root, deadline=deadline), "fail",
                                     "%d blocker(s): %s" % (len(mine), ", ".join(dict.fromkeys(f.rule for f in mine))),
                                     "Gate asked the agent to undo: %s in %s" % (mine[0].message, mine[0].location))
            elif (unread or {}).get(root):
                why = _one(unread[root])
                pipeline.record_gate(pipeline.local_ref(root, deadline=deadline), "pending", "INCOMPLETE: " + why,
                                     "Gate could not inspect the agent's changes: " + why)
            elif (waiting or {}).get(root):
                marked = waiting[root]
                pipeline.record_gate(pipeline.local_ref(root, deadline=deadline), "pending",
                                     "NEEDS YOUR OK: %d marked finding(s) wait for `/foreman allow <id>`" % len(marked),
                                     "Gate found the agent's changes marked %s: %s in %s"
                                     % (MARKER, marked[0].message, marked[0].location))
            else:
                pipeline.record_gate(pipeline.local_ref(root, deadline=deadline), "pass", "CLEAN",
                                     "Gate passed the agent's changes")
    except Exception:
        logger.warning("foreman: cannot record the end-of-turn scan on the pipeline", exc_info=True)


def verify_worktrees(changed_paths: list, budget: float = HOOK_BUDGET_SECONDS, session_id: str = "") -> Optional[dict]:
    deadline = time.monotonic() + budget
    roots, blockers = _scan_changed(changed_paths, deadline, session_id)
    return _blockers_directive(roots, blockers)


def _scan_changed(changed_paths: list, deadline: float, session_id: str = "", unread: Optional[dict] = None,
                  waiting: Optional[dict] = None) -> tuple:
    """(repository roots of the changed paths, at most 3; [(root, blocking finding)] of their uncommitted changes).
    ``unread`` gets, for a root whose changes could not be read whole, why: a ``GitError`` when its diff was not read,
    the text of the first problem when only a report its configuration names was not. ``waiting`` gets, for a root,
    its marked findings no person allowed yet (recorded as pending, as for a commit)."""
    unread = unread if unread is not None else {}
    waiting = waiting if waiting is not None else {}
    cwd = session_cwd(session_id) or os.getcwd()
    roots = []
    for p in list(changed_paths)[:50]:
        if not isinstance(p, str):
            continue
        path = _resolve(cwd, p)
        try:
            root = detector.find_repo(os.path.dirname(path), deadline=deadline)
        except GitError:
            break
        # A file git ignores is not part of any change (another plugin's scratch data inside a Hermes home that is
        # itself a repository, found in a real session): it must not pull that repository's whole worktree in.
        # (`check-ignore` never reports a tracked file, so a tracked test inside an ignored folder is still scanned.)
        if root and root not in roots and \
                Repo(root, deadline=deadline).try_git("check-ignore", "-q", "--", path) is not None:
            continue
        if root and root not in roots:
            roots.append(root)
        if len(roots) >= 3:
            break
    blockers = []
    for root in roots:
        repo = Repo(root, deadline=deadline)
        try:
            report = detector.scan_worktree(repo)
        except GitError as e:
            unread[root] = e
            continue
        if repo.timed_out:
            unread[root] = GitError(repo.timed_out)
        elif report.errors:
            unread[root] = report.errors[0]
        denied, marked = split_marked(report.allowed, root, here=True)
        blockers += [(root, f) for f in report.blockers + denied]
        if marked:
            waiting[root] = marked
    return roots, blockers


def _blockers_directive(roots: list, blockers: list) -> Optional[dict]:
    if not blockers:
        return None
    many = len(roots) > 1
    lines = []
    for root, f in blockers[:MAX_LISTED]:
        where = os.path.join(root, f.location) if many else f.location
        lines.append("- [%s] %s — %s\n  Fix: %s" % (_short(f.rule, 0), _short(where, 0), _short(f.message, 0),
                                                   _short(f.fix, 0)))
    if len(blockers) > MAX_LISTED:
        lines.append("- ... and %d more" % (len(blockers) - MAX_LISTED))
    return {"action": "continue", "message":
            "Foreman: undo these before you finish, or the commit will be blocked (if you did not make one of them, "
            "tell the user instead):\n" + "\n".join(lines)}
