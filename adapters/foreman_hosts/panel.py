"""Foreman's panel in a harness that can draw one (Claude Code's mod, pi, OpenCode's TUI): what it shows and what its
buttons do, one request and one answer per run of this program.

- ``{"event": "view", "what": ...}``: what the Hermes pane reads (``plugin/foreman/read.py``), by the same functions. It
  reads git and the person's ``gh``, never a model. Only an open inbox asks GitHub for updates.
- ``{"event": "check", "path": ...}``: what the agent's one tool reads (``foreman_check``): the change of the branch it works
  on. The person's pinned repository is not the agent's, and a folder that is not there, or is in no repository, is
  refused: a verdict of somewhere else must not pass for the one it asked about.
- ``{"event": "act", "action": "allow" | "deny" | "later" | "now" | "trials" | "unfollow" | "reject", ...}``: what the pane's forms
  do (``plugin/foreman/act.py``), by the same functions: a rejection is held to the commit and the comment the form showed, an allow to one finding of
  one repository. Only for a press or a command of the person's (``attended``); the agent cannot run this program
  (``core._guard_command``).
- ``{"event": "command", ...}``: a typed ``/foreman`` command, a merge with its question included, as ``neutral.py``
  answers it for every harness whose extension is code.

In Hermes a view is worked out in a thread and the pane asks again; this program lives for one answer, so it waits.
"""
from __future__ import annotations

import contextvars
import os
import re

from foreman import act, board, read, where

from . import core, neutral, standin

ACTIONS = {"allow": act._decide, "deny": act._decide, "reject": act._reject, "later": act._later, "now": act._later,
           "trials": act._trials, "unfollow": act._unfollow}
AS_POSTED = "rejection"  # this view is the comment itself: shown word for word, or its digest would not hold


def _words(host: core.Host, value):
    """Foreman's own texts in this harness's words, wherever they are in the answer."""
    if isinstance(value, str):
        return core.reword(host, value)
    if isinstance(value, list):
        return [_words(host, v) for v in value]
    if isinstance(value, dict):
        return {k: _words(host, v) for k, v in value.items()}
    return value


def _view(host: core.Host, request: dict, cwd: str, keys: tuple) -> dict:
    what, repo, change = request.get("what"), request.get("repo"), None
    if not isinstance(what, str) or what not in read.WHAT:
        raise act.Refused("Foreman does not know that question.")
    if repo is not None and not (isinstance(repo, str) and 0 < len(repo) <= 4096):
        raise act.Refused("Foreman: that is not a repository's name.")
    if what == "change":
        change = act._change(request).strip()
    elif what == AS_POSTED:
        change = str(act._number(request))
    board.CHAT.set(where.target(cwd, keys) + (where.folder(cwd),))
    return _look(host, what, repo, change, keys, request.get("fresh") is True, request.get("look") is True)


def _look(host: core.Host, what: str, repo, change, keys: tuple, fresh: bool, look: bool = False) -> dict:
    try:
        more = {"look": look} if what == "waiting" else {}
        out = dict({"what": what, "problem": None}, **read.WHAT[what](repo, change, keys, fresh, **more))
    except read.Unanswered as e:
        out = {"what": what, "problem": str(e)}
    return out if what == AS_POSTED and not out["problem"] else _words(host, out)


def _check(host: core.Host, request: dict, cwd: str, keys: tuple) -> dict:
    given = request.get("path")
    if given is not None and not isinstance(given, str):
        raise act.Refused("Foreman: `path` is a folder's name.")
    path = os.path.join(cwd, os.path.expanduser(given)) if given and given.strip() else cwd
    path = os.path.dirname(path) if os.path.isfile(path) else path
    if not os.path.isabs(path) or not os.path.isdir(path):
        raise act.Refused("Foreman: there is no folder at %s." % (path or "the session's directory"))
    root = where.repository(path)  # of this folder or none: never the one a view falls back to
    if root is None:
        raise act.Refused("Foreman: %s is not in a git repository that git can read." % path)
    board.CHAT.set((root, "where you asked", path))
    return _look(host, "change", None, None, (), False)


def _act(host: core.Host, request: dict, cwd: str, keys: tuple) -> dict:
    prepare = ACTIONS.get(request.get("action")) if isinstance(request.get("action"), str) else None
    if prepare is None:
        raise act.Refused("Foreman does not know that action.")
    if not host.attended():
        raise act.Refused("Foreman: that is the user's decision, and nobody is attending this session.")
    work, _typed = prepare(request, keys)
    return {"reply": core.reword(host, act._in_chat(cwd, keys, work)())}


def later(host: core.Host, rest: str, cwd: str, session: str, confirm=None) -> str:
    """A typed decision uses the same row as a button. Never re-read the head after asking."""
    match = re.fullmatch(r"#?([0-9]{1,10})(\s+--undo)?", rest)
    if not match:
        return "Usage: " + host.person("later <pr> [--undo]")
    number, undo = int(match[1]), bool(match[2])
    context = {"cwd": cwd, "session": session}
    seen = answer(host, dict(context, event="view", what="waiting"))
    rows = [c for c in seen.get("put_off" if undo else "changes", []) if c.get("current") and c.get("number") == number]
    if len(rows) != 1 or rows[0].get("why") != "ready" or not re.fullmatch(r"[a-fA-F0-9]{40}", rows[0].get("head") or ""):
        return seen.get("problem") or seen.get("refused") or "Foreman: no such ready pull request on that list in this repository."
    row = rows[0]
    repo = row.get("path") or row.get("slug")
    if not repo:
        return "Foreman: the pull request has no repository."
    if confirm:
        which = "%s #%d (%s)" % (repo, number, row["head"])
        question = "Put %s back on your list?" % which if undo else "Put off %s until the pull request changes?" % which
        if not confirm(question):
            return "Foreman: you did not confirm it, so nothing was done."
    done = answer(host, dict(context, event="act", action="now" if undo else "later", number=number, repo=repo, head=row["head"]))
    return done.get("reply") or done.get("refused") or "Foreman gave no reply."


def mark(host: core.Host, name: str, rest: str, cwd: str, session: str, confirm=None) -> str:
    """``trials`` and ``unfollow`` as typed: the command's own work. ``confirm`` is asked first, of what would change."""
    from foreman import commands
    keys = standin._keys(session)

    def work() -> str:
        board.CHAT.set(where.target(cwd, keys) + (where.folder(cwd),))
        if rest and confirm:
            if name == "trials":
                words, _repo, _problem = board.take_repo_option(rest)
                slug, root, problem = commands.trials_target(rest, keys)
                if problem or [w.lower() for w in words] not in (["on"], ["off"]):
                    return problem or commands.TRIALS_USAGE
                held = "%s (%s)" % (slug, root)
                question = "Is %s for trials? What waits there will not be counted or told." if words[0].lower() == "on" else \
                    "Count what waits in %s again?"
            else:
                held, question = rest, "Stop following %s? Its changes go to the history."
            if not confirm(question % held):
                return "Foreman: you did not confirm it, so nothing was done."
            if name == "trials" and commands.trials_target(rest, keys)[:2] != (slug, root):
                return "Foreman: that is about another repository now, so nothing was changed."
        return commands.SUBCOMMANDS[name][0](rest, keys, None)
    with standin._bound(host, standin._Context(host, cwd, None)):
        return contextvars.copy_context().run(work)


DO = {"view": _view, "act": _act, "check": _check}


def answer(host: core.Host, request: dict) -> dict:
    event = request.get("event")
    if event not in DO:
        if event != "command":
            raise ValueError("unknown event %r (known: %s, command)" % (event, ", ".join(DO)))
        return neutral.answer(host, request)
    cwd, session = neutral._text(request.get("cwd")), neutral._text(request.get("session"))
    try:
        with standin._bound(host, standin._Context(host, cwd, None)):
            # in a context of its own, as Hermes's pane reads: the chat it is about and what gh answered end with it
            return contextvars.copy_context().run(DO[event], host, request, cwd, standin._keys(session))
    except act.Refused as e:
        return {"refused": core.reword(host, str(e))}
