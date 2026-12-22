"""Where a chat is and which repository Foreman acts on there: what the Desktop strip and pane show before anything is
typed (``ctx.register_rpc("where")``, read-only).

The answer follows the rules a ``/foreman`` command follows (``board.resolve``: the pinned repository, then
``gate.cwd_candidates`` in their order), so what the person reads and what a command does are the same. A command runs
inside its chat; this call does not, so two things are found another way: the chat's session key (from the commands it
typed and the pins it left, else as Hermes builds it) and its folder (sent by the window that shows it). What cannot
be told is said as unknown, never guessed.
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Any, Optional

from . import detector, gate, grants
from .detector import GitError, Repo

logger = logging.getLogger(__name__)

MAX_ID = 300
MAX_CHATS = 500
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
    homes, first, rest = gate.hermes_homes(), [], []
    for path, how in gate.cwd_candidates(*keys, platform="local"):
        if how in (gate.RECORDED, gate.GATED):
            first.append((path, how))
        else:  # outside the chat Hermes answers with the profile's folder, not with this chat's
            rest.append((path, gate.CONFIGURED if how == gate.SESSION else how))
    if cwd and not gate._hermes_data(cwd, None, homes):
        first.append((cwd, gate.SESSION))
    for path, how in first + rest:
        try:
            root = detector.find_repo(path)
        except GitError:
            break
        if root and (how == gate.RECORDED or not gate._hermes_data(path, root, homes)):
            return root, how
    return None, None


def _waiting(root: str, slug: str) -> tuple:
    """(ids of the repository's changes on the pipeline, its findings that wait for the person)."""
    from . import board, pipeline
    ids = [i["id"] for i in pipeline.items_for(slug, root)]
    here = board._same_place(root)
    mine = 0
    for entry in grants.pending():
        repo = entry.get("repo") or ""
        if repo == slug or (os.path.isabs(repo) and board._same_place(repo) == here):
            mine += 1
    return ids[:200], mine


def where(sid: str, cwd: Optional[str] = None) -> dict:
    """``{"here": {"path", "name", "repository"}, "target": {"path", "name", "branch", "why", "pinned"} | None,
    "differs", "ids", "allow"}`` for one chat. ``cwd`` is the folder its window shows for it."""
    from . import board, review
    show = detector.one_line
    cwd = os.path.normpath(cwd) if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd) else None
    here_root = None
    if cwd:
        try:
            here_root = detector.find_repo(cwd)
        except GitError:
            pass
        if here_root and gate._hermes_data(cwd, here_root, gate.hermes_homes()):
            here_root = None  # Hermes's own data is never a repository to work on
    at = here_root or cwd
    out = {"here": {"path": show(cwd or ""), "name": show(os.path.basename(at) if at else ""),
                    "repository": show(here_root or "")},
           "target": None, "differs": False, "ids": [], "allow": 0}
    root, how = _target(keys_of(sid), cwd)
    if not root:
        return out
    repo = Repo(root, budget=5)
    try:
        branch = repo.branch() or ""
    except GitError:
        branch = ""
    try:
        slug = review.slug_of(repo)
    except GitError:
        slug = ""
    out["target"] = {"path": show(root), "name": show(os.path.basename(root) or root), "branch": show(branch, 120),
                     "why": board._how(how), "pinned": how == board.PINNED}
    out["differs"] = bool(here_root) and board._same_place(here_root) != board._same_place(root)
    out["ids"], out["allow"] = _waiting(root, slug)
    return out


def rpc(params: Any = None, *, session_id: Optional[str] = None, **_kwargs) -> dict:
    """``plugin.foreman.where`` with ``{"session_id", "cwd"}``. Reads; changes nothing."""
    if gate.turned_off() or not isinstance(session_id, str) or not 0 < len(session_id) <= MAX_ID:
        return {"off": True}
    cwd = params.get("cwd") if isinstance(params, dict) else None
    return where(session_id, cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None)
