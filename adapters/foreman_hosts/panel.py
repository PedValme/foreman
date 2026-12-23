"""Foreman's panel in a harness that can draw one (Claude Code's mod, pi, OpenCode's TUI): what it shows and what its
buttons do, one request and one answer per run of this program.

- ``{"event": "view", "what": ...}``: what the Hermes pane reads (``plugin/foreman/read.py``), by the same functions. It
  reads git and the person's ``gh``, never a model, and records nothing.
- ``{"event": "act", "action": "allow" | "deny" | "reject", ...}``: what the pane's forms do (``plugin/foreman/act.py``),
  by the same functions: a rejection is held to the commit and the comment the form showed, an allow to one finding of
  one repository. Only for a press or a command of the person's (``attended``); the agent cannot run this program
  (``core._guard_command``).
- ``{"event": "command", ...}``: a typed ``/foreman`` command, a merge with its question included, as ``neutral.py``
  answers it for every harness whose extension is code.

In Hermes a view is worked out in a thread and the pane asks again; this program lives for one answer, so it waits.
"""
from __future__ import annotations

import contextvars

from foreman import act, board, read, where

from . import core, neutral, standin

ACTIONS = {"allow": act._decide, "deny": act._decide, "reject": act._reject}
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
    try:
        out = dict({"what": what, "problem": None}, **read.WHAT[what](repo, change, keys, request.get("fresh") is True))
    except read.Unanswered as e:
        out = {"what": what, "problem": str(e)}
    return out if what == AS_POSTED and not out["problem"] else _words(host, out)


def _act(host: core.Host, request: dict, cwd: str, keys: tuple) -> dict:
    prepare = ACTIONS.get(request.get("action")) if isinstance(request.get("action"), str) else None
    if prepare is None:
        raise act.Refused("Foreman does not know that action.")
    if not host.attended():
        raise act.Refused("Foreman: that is the user's decision, and nobody is attending this session.")
    work, _typed = prepare(request, keys)
    return {"reply": core.reword(host, act._in_chat(cwd, keys, work)())}


def answer(host: core.Host, request: dict) -> dict:
    event = request.get("event")
    if event not in ("view", "act"):
        if event != "command":
            raise ValueError("unknown event %r (known: view, act, command)" % (event,))
        return neutral.answer(host, request)
    cwd, session = neutral._text(request.get("cwd")), neutral._text(request.get("session"))
    do = _view if event == "view" else _act
    try:
        with standin._bound(host, standin._Context(host, cwd, None)):
            # in a context of its own, as Hermes's pane reads: the chat it is about and what gh answered end with it
            return contextvars.copy_context().run(do, host, request, cwd, standin._keys(session))
    except act.Refused as e:
        return {"refused": core.reword(host, str(e))}
