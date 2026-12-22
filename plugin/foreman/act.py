"""What a button of the Desktop interface does (``ctx.register_rpc("act")``): the same work as the ``/foreman`` command a
person would type, started without a chat box on screen, its progress and its result kept in the pane.

- One core: an action is turned into the arguments of its command and runs that command's own function, with every check
  and confirmation it has. No rule lives here or in the interface.
- A closed list: what is not in ``ACTIONS`` does not exist, and each value is read into a number, an id or a name before
  it becomes an argument; nothing the interface sends is passed on as text.
- Who may: Hermes gives a plugin method the permission of a plugin's command (``session:control``) and, since the call
  names its chat, that chat's own authorization. No tool and no REST route leads here, so the agent has no way in.
- The call answers at once, with the id of the command's record; the work goes on in its thread (``running.start``).

Outside its chat a command cannot ask Hermes where it is, so the repository is what ``where`` tells the pane for that
chat (``board.CHAT``), or one named by the card, which has to be one Foreman already knows.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

from . import board, detector, gate, running, where

logger = logging.getLogger(__name__)

_RUN = re.compile(r"[0-9a-f]{12}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")


class Refused(Exception):
    """The action cannot be started; its text is shown to the person."""


def _number(params: dict) -> int:
    n = params.get("number")
    if isinstance(n, bool) or not isinstance(n, int) or not 0 < n < 10 ** 9:
        raise Refused("Foreman: that is not a pull request number.")
    return n


def _id(params: dict) -> str:
    value = params.get("id")
    if not isinstance(value, str) or not _RUN.fullmatch(value):
        raise Refused("Foreman: that question is no longer open.")
    return value


def _repo(params: dict) -> str:
    """`` --repo owner/name`` of the card, or nothing: then it is the chat's repository."""
    value = params.get("repo")
    if value is None:
        return ""
    if not isinstance(value, str) or not _REPO.fullmatch(value) or ".." in value:
        raise Refused("Foreman: that is not a repository's name.")
    return " --repo " + value


def _change(params: dict) -> str:
    """A pull request's number, a branch's name, or nothing: then it is the chat's own branch."""
    branch = params.get("branch")
    if branch is None:
        return "" if params.get("number") is None else " %d" % _number(params)
    if (not isinstance(branch, str) or not _BRANCH.fullmatch(branch) or ".." in branch
            or branch.isdigit()):  # all digits would read as a pull request
        raise Refused("Foreman: that branch's name cannot be used here. Type the command instead.")
    return " " + branch


def _merge(params: dict) -> str:
    method = params.get("method", "squash")
    if method not in ("squash", "merge", "rebase"):
        raise Refused("Foreman: that is not a way to merge.")
    return "merge %d%s%s" % (_number(params), "" if method == "squash" else " --" + method, _repo(params))


# The action -> its command's arguments. Never ``--yes``: what needs a confirmation is confirmed on its card.
ACTIONS: dict = {
    "verdict": lambda p: "verdict%s%s" % (_change(p), _repo(p)),
    "review": lambda p: "review%s%s%s" % (_change(p), " --fresh" if p.get("fresh") is True else "", _repo(p)),
    "merge": _merge,
    "confirm": lambda p: "merge %d --confirm %s" % (_number(p), _id(p)),
    "cancel": lambda p: "merge %d --cancel %s" % (_number(p), _id(p)),
    "repositories": lambda p: "use",  # the ones to choose from, as the question the pane draws
}


def _command(typed: str, keys: tuple) -> Callable[[], str]:
    """The function of the typed command, bound to its arguments, as ``commands.handle_slash`` calls it."""
    from . import commands
    name, _, rest = typed.partition(" ")
    fn = commands.SUBCOMMANDS[name][0]
    return lambda: fn(rest, keys, "local")


def _in_chat(cwd: Optional[str], keys: tuple, work: Callable[[], str]) -> Callable[[], str]:
    """``work`` with the chat's own repository, looked up in the work's thread: a share may take its time."""
    def run() -> str:
        from . import commands
        commands._flush()  # as a typed command: what the hooks queued is sent outside them
        token = board.CHAT.set(where.target(cwd, keys))
        try:
            return work()
        finally:
            board.CHAT.reset(token)
    return run


def _point(params: dict, keys: tuple) -> tuple:
    """Foreman acts on the chat's own repository from now on."""
    def work() -> str:
        root = where.repository(params.get("cwd"))
        return board.cmd_use(root, keys, "local") if root else "Foreman: this chat is not in a repository."
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return work, "use"


def _choose(params: dict, keys: tuple) -> tuple:
    """The answer to "which repository?", and the command that was waiting for it goes on."""
    from . import commands
    wanted, option = _id(params), params.get("option")
    choice = running.open_choice(keys)
    if choice is None or choice.id != wanted:
        running.close_card(wanted)
        raise Refused("Foreman: that question is no longer open, so nothing was changed.")
    if isinstance(option, bool) or not isinstance(option, int) or not 1 <= option <= len(choice.options):
        raise Refused("Foreman: that repository is not one of the options.")

    def work() -> str:
        said, typed = commands._answer_choice("%d --for %s" % (option, wanted), keys, "local")
        if typed is None:
            return said
        name = typed.split(None, 1)[0].lower() if typed.strip() else "board"
        entry = commands.SUBCOMMANDS.get(name)
        if entry is None:
            return said
        board.CHAT.set((board.pinned(keys), board.PINNED))  # this thread's own context: it ends with the work
        return entry[0](typed.partition(" ")[2], keys, "local")  # its own text or card: the pane shows which repository
    return work, choice.typed or "use"


def act(params: Any, sid: str) -> dict:
    params = params if isinstance(params, dict) else {}
    action, cwd = params.get("action"), params.get("cwd")
    cwd = cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None
    keys = where.keys_of(sid)
    if action == "point":
        work, typed = _point(params, keys)
    elif action == "choose":
        work, typed = _choose(params, keys)
    elif isinstance(action, str) and action in ACTIONS:
        typed = ACTIONS[action](params)
        if running.open_choice(keys) is not None:
            running.close_choice(keys)  # the person moved on, as when they type another command
        work = _in_chat(cwd, keys, _command(typed, keys))
    else:
        raise Refused("Foreman does not know that action. Update Foreman, or type the command.")
    sessions = list(dict.fromkeys([keys[0], sid, *keys]))
    return {"id": running.start(work, typed.split(None, 1)[0], "/foreman " + typed, sessions, board._CTX)}


def rpc(params: Any = None, *, session_id: Optional[str] = None, **_kwargs) -> dict:
    """``plugin.foreman.act`` with ``{"session_id", "cwd", "action", …}``: ``{"id"}`` of the command's record, or
    ``{"refused"}`` with what to tell the person. Never waits for the work."""
    if gate.turned_off():
        return {"refused": "Foreman: " + gate.TURNED_OFF}
    if not isinstance(session_id, str) or not 0 < len(session_id) <= where.MAX_ID:
        return {"refused": "Foreman: open a chat first; an action belongs to one."}
    try:
        return act(params, session_id)
    except Refused as e:
        return {"refused": str(e)}
    except Exception as e:  # the answer to a click is always something to read
        logger.warning("foreman: an action could not be started", exc_info=True)
        return {"refused": "Foreman failed: %s: %s" % (type(e).__name__, detector.one_line(e, 300))}
