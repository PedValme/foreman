"""Where a chat is and which repository Foreman acts on there: what the Desktop strip and pane show before anything is
typed (``ctx.register_rpc("where")``, read-only).

The answer follows the rules a ``/foreman`` command follows (``board.resolve``: the pinned repository, then
``gate.cwd_candidates`` in their order), so what the person reads and what a command does are the same. A command runs
inside its chat; this call does not, so two things are found another way: the chat's session key (from the commands it
typed and the pins it left, else as Hermes builds it) and its folder (the panel reads it from Hermes's own
``session.info`` for that chat). What cannot be told is said as unknown, never guessed: outside the chat Hermes answers
"the session's folder" with the profile's, which no command of the chat uses, so that answer is not taken.

The call shares the chat's connection with everything the person sends, so it never holds it: the work runs in a
thread, and what takes longer than ``WAIT_SECONDS`` (a network share that does not answer) is unknown for now.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Optional

from . import detector, gate, grants
from .detector import GitError, Repo

logger = logging.getLogger(__name__)

MAX_ID = 300
MAX_CHATS = 500
WAIT_SECONDS = 1.0
LATE_SECONDS = 30.0  # an answer that came after the wait serves the next call this long
_lock = threading.Lock()
_keys: dict = {}  # a chat's id, as its window knows it -> the keys its commands came with


def remember(sessions: list, keys: tuple) -> None:
    with _lock:
        for sid in sessions:
            _keys.pop(sid, None)
            _keys[sid] = tuple(keys)
        while len(_keys) > MAX_CHATS:
            _keys.pop(next(iter(_keys)))


def keys_of(sid: str) -> tuple:
    """The keys a command typed in chat ``sid`` comes with, the session key first."""
    from . import board
    with _lock:
        known = _keys.get(sid, ())
    home = gate.hermes_home() or ""
    profile = os.path.basename(home) if os.path.basename(os.path.dirname(home)) == "profiles" else "main"
    guess = "agent:%s:local:dm:%s" % (profile, sid)
    return tuple(dict.fromkeys([*known, *board.pinned_keys(sid), guess, sid]))


def _pinned(keys: tuple) -> Optional[str]:
    from . import board
    for key in keys:
        path = board.pinned((key,))
        if path and os.path.isdir(path):
            root = detector.find_repo(path)
            if root:
                return root
    return None


def _target(keys: tuple, cwd: Optional[str]) -> tuple:
    """(repository root, how) as ``board.resolve`` would answer inside the chat, or (None, None)."""
    from . import board
    root = _pinned(keys)
    if root:
        return root, board.PINNED
    homes, found = gate.hermes_homes(), []
    for path, how in gate.cwd_candidates(*keys, platform="local"):
        if how not in (gate.SESSION, gate.CONFIGURED):  # outside the chat both are the profile's folder
            found.append((path, how))
    if cwd and not gate._hermes_data(cwd, None, homes):
        at = next((i for i, (_path, how) in enumerate(found) if how == gate.PROCESS), len(found))
        found.insert(at, (cwd, gate.SESSION))
    for path, how in found:
        try:
            root = detector.find_repo(path)
        except GitError:
            break
        if root and (how == gate.RECORDED or not gate._hermes_data(path, root, homes)):
            return root, how
    return None, None


def seen() -> dict:
    """What the count of what waits is made of (``panel_api.gather``), of this profile's files."""
    from . import panel_api, pipeline
    data, problem = pipeline.state()
    return panel_api.gather(os.path.join(grants.store_dir(), pipeline.PIPELINE_FILE), state=(data["items"], problem, data.get("follow")))


def _waiting(root: str, slug: str) -> tuple:
    """(ids of the repository's changes on the pipeline, its findings that wait for the person, how many things wait for
    the person there: ``inbox.py``'s number, for this repository alone)."""
    from . import board, panel_api, pipeline
    now = seen()
    ids = [i["id"] for i in pipeline.items_for(slug, root)]
    here, mine = board._same_place(root), set(ids)
    asks = [a for a in now["asks"] if a["root"] and (a["root"] == slug or (os.path.isabs(a["root"])
                                                                            and board._same_place(a["root"]) == here))]
    box = panel_api.count_up(now, [c for c in now["cards"] if c["id"] in mine], asks, choices=0)
    return ids[:200], len(asks), box["total"]


def folder(cwd: Any) -> Optional[str]:
    return os.path.normpath(cwd) if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd) else None


def repository(cwd: Any) -> Optional[str]:
    """The root of the repository around a chat's folder, or None. Hermes's own data is never one to work on."""
    cwd = folder(cwd)
    if not cwd:
        return None
    try:
        root = detector.find_repo(cwd)
    except GitError:
        return None
    return None if root and gate._hermes_data(cwd, root, gate.hermes_homes()) else root


def target(cwd: Any, keys: tuple) -> tuple:
    """(root, how) of the repository Foreman acts on in the chat, or (None, None)."""
    return _target(keys, folder(cwd))


def where(sid: str, cwd: Optional[str] = None) -> dict:
    """``{"here": {"path", "name", "repository"}, "target": {"path", "name", "branch", "why", "pinned"} | None,
    "differs", "ids", "allow", "waiting"}`` for one chat. ``cwd`` is its folder. ``allow``: the exceptions that wait there;
    ``waiting``: everything that does, those included."""
    from . import board
    show = detector.one_line
    cwd = folder(cwd)
    here_root = repository(cwd)
    at = here_root or cwd
    out = {"here": {"path": show(cwd or ""), "name": show(os.path.basename(at) if at else ""),
                    "repository": show(here_root or "")},
           "target": None, "differs": False, "ids": [], "allow": 0, "waiting": 0}
    root, how = _target(keys_of(sid), cwd)
    if not root:
        return out
    out["target"], slug = _described(root, how)
    out["differs"] = bool(here_root) and board._same_place(here_root) != board._same_place(root)
    out["ids"], out["allow"], out["waiting"] = _waiting(root, slug)
    return out


def _described(root: str, how: Optional[str]) -> tuple:
    """(what is told of the repository Foreman acts on, its ``owner/name``)."""
    from . import board, review
    show, repo = detector.one_line, Repo(root, budget=5)
    try:
        branch = repo.branch() or ""
    except GitError:
        branch = ""
    try:
        slug = review.slug_of(repo)
    except GitError:
        slug = ""
    return {"path": show(root), "name": show(os.path.basename(root) or root), "branch": show(branch, 120),
            "why": board._how(how), "pinned": how == board.PINNED}, slug


# ─── The same, in the reply to a command ─────────────────────────────────────

def run(typed: str, work: Callable[[], str], platform: Optional[str] = None) -> str:
    """``work``'s reply to the command ``typed``, as a ``running.Placed`` when the person may not know which repository
    it is about and the reply does not say it."""
    from . import board, running
    token = board.ACTED.set([])
    try:
        out, acted = work(), board.ACTED.get()[:1]
    finally:
        board.ACTED.reset(token)
    name, _, rest = typed.partition(" ")
    # The board opens with all of it; a question and a card name theirs; ``--repo`` was the person's own word.
    if (not acted or name.lower() in ("", "board") or isinstance(out, (running.Choice, running.MergeCard))
            or board.take_repo_option(rest)[1] is not None):
        return out
    try:
        line = _line(*acted[0], platform, out)
    except Exception:  # a reply is never lost for its header
        logger.warning("foreman: cannot say which repository a reply is about", exc_info=True)
        return out
    return running.Placed(out, line) if line else out


def _line(root: str, how: Optional[str], platform: Optional[str], out: str) -> str:
    """The line that says it, or "" when the chat is in that very repository or ``out`` names it."""
    from . import board
    at = _folder_here(platform)
    if at and not board._probe_all([at])[at][0]:  # a share that went away: the reply does not wait for it
        return ""
    here = repository(at)
    if here and board._same_place(here) == board._same_place(root):
        return ""
    told, slug = _described(root, how)
    if told["path"] in out or slug and re.search(r"(?<![\w./-])%s(?![\w/-])" % re.escape(slug), out, re.I):
        return ""
    name, other = told["name"], detector.one_line(os.path.basename(here)) if here else ""
    if name == other:
        short = board._short_names([root, here])
        name, other = short[root], short[here]
    return "Foreman acts on %s%s (%s).%s" % (name, ", branch " + told["branch"] if told["branch"] else "", told["why"],
                                             " This chat is in %s." % other if other else "")


def _folder_here(platform: Optional[str]) -> Optional[str]:
    """The folder the person sees the chat in. None in a messaging chat: it has one, and nobody there sees it."""
    from . import board
    chat = board.CHAT.get()
    if chat is not None:
        return chat[2]
    platform = (gate._session_env("HERMES_SESSION_PLATFORM") if platform is None else platform).lower()
    if platform not in gate.LOCAL_PLATFORMS:
        return None
    session = getattr(gate._CTX, "session_cwd", None)
    at = session() if callable(session) else ""
    return at or (None if platform == "local" else os.getcwd())  # "local": the gateway's own folder means nothing


class _Ask:
    def __init__(self):
        self.done, self.answer, self.ended = threading.Event(), None, 0.0


_asks: dict = {}  # (chat, folder) -> the work under way, or an answer that came late


def _answer(sid: str, cwd: Optional[str]) -> Optional[dict]:
    """``where``, waited for ``WAIT_SECONDS`` at most; one thread per chat and folder, however often it is asked."""
    key = (sid, cwd)
    with _lock:
        for k in [k for k, a in _asks.items() if a.done.is_set() and time.monotonic() - a.ended > LATE_SECONDS]:
            del _asks[k]
        ask = _asks.get(key)
        fresh = ask is None
        if fresh:
            ask = _asks[key] = _Ask()

    def work() -> None:
        try:
            ask.answer = where(sid, cwd)
        except Exception:
            logger.warning("foreman: cannot tell where a chat is", exc_info=True)
        ask.ended = time.monotonic()
        ask.done.set()

    if fresh:  # with the call's own context: Hermes keeps the profile there
        threading.Thread(target=contextvars.copy_context().run, args=(work,), name="foreman-where", daemon=True).start()
    if not ask.done.wait(WAIT_SECONDS):
        return None
    with _lock:
        if _asks.get(key) is ask:
            del _asks[key]
    return ask.answer


def rpc(params: Any = None, *, session_id: Optional[str] = None, **_kwargs) -> dict:
    """``plugin.foreman.where`` with ``{"session_id", "cwd"}``. Reads; changes nothing."""
    if gate.turned_off() or not isinstance(session_id, str) or not 0 < len(session_id) <= MAX_ID:
        return {"off": True}
    cwd = params.get("cwd") if isinstance(params, dict) else None
    return _answer(session_id, cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None) or {"off": True}
