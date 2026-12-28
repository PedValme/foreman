"""What a button of the Desktop interface does (``ctx.register_rpc("act")``): the same work as the ``/foreman`` command a
person would type, started without a chat box on screen, its progress and its result kept in the pane.

- One core: an action is turned into the arguments of its command and runs that command's own function, with every check
  and confirmation it has. No rule lives here or in the interface.
- A closed list: what ``act`` does not name does not exist, and each value is read into a number, an id or a name before
  it becomes an argument; nothing the interface sends is read as a command's text. A rejection's note is the one free
  text, and it goes to ``board.reject`` as the note, never through the words of a command. A setting is one of three
  keys, each with the values it takes (``SETTINGS``), or the reviewer picked in Hermes's own model menu (``_reviewer``).
- Who may: Hermes gives a plugin method the permission of a plugin's command (``session:control``) and, since the call
  names its chat, that chat's own authorization. No tool and no REST route leads here, so the agent has no way in.
- The call answers at once, with the id of the command's record; the work goes on in its thread (``running.start``).

Outside its chat a command cannot ask Hermes where it is, so the repository is what ``where`` tells the pane for that
chat (``board.CHAT``), or one named by the card, which has to be one Foreman already knows. With neither, the command
asks which one, as it does when typed.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Callable, Optional

from . import board, detector, gate, notify, pipeline, review, running, where

logger = logging.getLogger(__name__)

_RUN = re.compile(r"[0-9a-f]{12}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")
_HEAD = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FINDING = re.compile(r"[0-9a-f]{8}(?::[0-9a-f]{6})?")  # as ``read`` gives it (``grants._shown_ids``)
MAX_NOTE = 4000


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
    """`` --repo owner/name`` of the card, or its folder, or nothing: then it is the chat's repository. A folder goes
    through the same check as a typed one (``board.known_repository``)."""
    value = params.get("repo")
    if value is None:
        return ""
    if isinstance(value, str) and os.path.isabs(value) and len(value) <= 4096:
        shown = board._repo_suffix('--repo "%s"' % value.replace("\\", "\\\\")) if '"' not in value else ""
        if shown:
            return shown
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


# The action -> its command's arguments. Never ``--yes``: what needs a confirmation is confirmed on its card.
ACTIONS: dict = {
    "verdict": lambda p: "verdict%s%s" % (_change(p), _repo(p)),
    "review": lambda p: "review%s%s%s" % (_change(p), " --fresh" if p.get("fresh") is True else "", _repo(p)),
    "merge": lambda p: "merge %d%s" % (_number(p), _repo(p)),
    "confirm": lambda p: "merge %d --confirm %s" % (_number(p), _id(p)),
    "anyway": lambda p: "merge %d --anyway %s" % (_number(p), _id(p)),  # over the block that card showed, and no other
    "cancel": lambda p: "merge %d --cancel %s" % (_number(p), _id(p)),
    "repositories": lambda p: "use",  # the ones to choose from, as the question the pane draws
    "notify_test": lambda p: "notify test",
}


def _in_chat(cwd: Optional[str], keys: tuple, do: Callable[[], str]) -> Callable[[], str]:
    """``do`` with the chat's repository and folder, looked up in the work's thread: a share may take its time."""
    def work() -> str:
        token = board.CHAT.set(where.target(cwd, keys) + (where.folder(cwd),))
        try:
            return do()
        finally:
            board.CHAT.reset(token)
    return work


def _typed(typed: str, keys: tuple) -> Callable[[], str]:
    """The typed command's own work. Without a repository it asks which one, as the typed command does."""
    from . import commands
    name, _, rest = typed.partition(" ")
    fn = commands.SUBCOMMANDS[name][0]
    return lambda: commands.run_or_ask(fn, typed, rest, keys, "local")


def _note(params: dict) -> str:
    """The note of the form, its lines kept and each one cleaned."""
    value = params.get("note")
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_NOTE:
        raise Refused("Foreman: a note is text of at most %d characters. Nothing was posted." % MAX_NOTE)
    value = value.encode("utf-8", "replace").decode("utf-8")  # half an emoji cannot be written to a file
    return "\n".join(detector.printable(line) for line in value.splitlines()).strip()


def _reject(params: dict, keys: tuple) -> tuple:
    """``/foreman reject`` from a form: it showed the comment, and whether it closes, for one commit."""
    number, repo, note, close = _number(params), _repo(params), _note(params), params.get("close") is True
    head = params.get("head")
    if not isinstance(head, str) or not _HEAD.fullmatch(head):
        raise Refused("Foreman: that form does not say which commit it showed. Nothing was posted.")
    digest = params.get("digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise Refused("Foreman: that form does not say which comment it showed. Nothing was posted.")

    def do() -> str:
        root, _number_, _rest, problem = board._prepare_pr("%d%s" % (number, repo), keys, "local", "reject")
        return problem or board.reject(root, number, note, close, True, repo, head, digest)
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    # The note is in the record's words too: another note is another rejection, not the same click twice.
    return do, "reject %d%s%s%s" % (number, repo, " --close" if close else "", " · " + note if note else "")


def _later(params: dict, keys: tuple) -> tuple:
    """"Not now", held to the commit the view showed, and taking it back, which needs none."""
    number, repo = _number(params), _repo(params)
    if params["action"] == "now":
        typed = "later %d --undo%s" % (number, repo)
    else:
        head = params.get("head")
        if not isinstance(head, str) or not _HEAD.fullmatch(head):
            raise Refused("Foreman: that button does not say which commit it showed. Nothing was changed.")
        typed = "later %d --head %s%s" % (number, head, repo)
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return _typed(typed, keys), typed


def _trials(params: dict, keys: tuple) -> tuple:
    """This repository is for trials, or no longer is: the one the view names."""
    if type(params.get("on")) is not bool:
        raise Refused("Foreman: that button does not say what it changes. Nothing was changed.")
    typed = "trials %s%s" % ("on" if params["on"] else "off", _repo(params))
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return _typed(typed, keys), typed


def _unfollow(params: dict, keys: tuple) -> tuple:
    value = params.get("repo")
    if not isinstance(value, str) or not _REPO.fullmatch(value) or ".." in value:
        raise Refused("Foreman: that is not a repository's name.")
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return _typed("unfollow " + value, keys), "unfollow " + value


def _decide(params: dict, keys: tuple) -> tuple:
    """The person's yes or no to one marked finding, in the repository its card is about."""
    from . import commands
    wanted, path, deny = params.get("id"), params.get("path"), params["action"] == "deny"
    if not isinstance(wanted, str) or not _FINDING.fullmatch(wanted):
        raise Refused("Foreman: that is not a finding's id.")
    if not isinstance(path, str) or not 0 < len(path) <= 4096 or not os.path.isabs(path) or detector.printable(path) != path:
        raise Refused("Foreman: that finding's card names no repository.")
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return (lambda: commands.decide(wanted, deny, path)), "allow %s%s" % ("--deny " if deny else "", wanted)


def _point(params: dict, keys: tuple) -> tuple:
    """Foreman acts on the chat's own repository from now on: the one the button named, or nothing."""
    drawn = params.get("root")
    if not isinstance(drawn, str) or not drawn:
        raise Refused("Foreman: that button names no repository.")

    def work() -> str:
        root = where.repository(params.get("cwd"))
        if not root or board._same_place(root) != board._same_place(drawn):
            return "Foreman: this chat moved to another folder meanwhile, so nothing was changed."
        return board.cmd_use(root, keys, "local")
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return work, "use"


def _use(params: dict, keys: tuple) -> tuple:
    """Foreman acts in this chat on the repository around a path the person picked or typed, as ``/foreman use <path>``."""
    path = params.get("path")
    path = path.strip() if isinstance(path, str) else ""
    if not 0 < len(path) <= 4096 or detector.printable(path) != path or not os.path.isabs(os.path.expanduser(path)):
        raise Refused("Foreman: give a whole path, from / or ~.")
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    return (lambda: board.cmd_use(path, keys, "local")), "use " + path


def _review_first(params: dict, keys: tuple) -> tuple:
    """A merge's card answered with "Review first": the card is spent, nothing is merged, and the pull request's review runs
    as the command it is."""
    number, wanted = _number(params), _id(params)
    card = running.card(wanted, keys)
    if card is None or card.held["number"] != number or running.take_card(wanted, keys) is None:
        raise Refused("Foreman: that question is no longer open, so nothing was started.")
    held = card.held
    board._pipeline_call(pipeline.record_question_ended, held.get("ref"), "You asked for a review first")
    running.close_choice(keys)  # the person moved on: no older command goes on with it
    fresh = held.get("fresh") is True  # the last one could not run
    args = "%d%s" % (number, " --fresh" if fresh else "")
    # In the very folder the card was about, whatever repository the chat is in by now.
    return (lambda: review.reply_of(args, keys, "local", held["root"], fresh)), "review %s%s" % (args, held["where"])


def _choose(params: dict, keys: tuple) -> tuple:
    """The answer to "which repository?", and the command that was waiting for it goes on."""
    from . import commands
    wanted, option = _id(params), params.get("option")
    choice = running.open_choice(keys)
    if choice is None or choice.id != wanted:
        running.close_card(wanted, running.caller(keys))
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
        board.CHAT.set((board.pinned(keys), board.PINNED, None))  # this thread's own context: it ends with the work
        return entry[0](typed.partition(" ")[2], keys, "local")  # its own text or card: the pane shows which repository
    return work, choice.typed or "use"


# The settings the interface may change, and what each one takes. Where notices go is text a person types, in Hermes's own
# form or with ``/foreman notify``: never from here. Which model reviews has an action of its own (``_reviewer``).
SETTINGS: dict = {
    "auto_review": lambda v: isinstance(v, str) and v in pipeline.LEVELS,
    "max_bounces": lambda v: type(v) is int and 1 <= v <= pipeline.MOST_BOUNCES,  # not True, which is an int too
    "review_minutes": lambda v: type(v) is int and 0 <= v <= pipeline.MOST_MINUTES,  # 0: back to Hermes's
    "notify": lambda v: isinstance(v, str) and v in ("on", "off"),
}
_LEVEL_SAYS = {"merge": "a merge without a review of that change suggests to review it first",
               "finish": "the second model reviews every coding turn, and a merge without a review suggests one first",
               "off": "a review runs only when you ask for it"}


def _save(key: str, value: Any) -> str:
    problem = notify._set(key, value)
    if problem is not None:
        return notify.not_saved(problem)
    if key == "auto_review":
        return "Foreman: automatic review is now `%s`: %s." % (value, _LEVEL_SAYS[value])
    if key == "review_minutes":
        return ("Foreman: Hermes's own limit counts again for the reviewer: %g minutes in all." % review.minutes_now()
                if not value else "Foreman: a review now has %d minute%s in all." % (value, "" if value == 1 else "s"))
    bound = pipeline.hermes_nudge_bound()
    return "Foreman: a change now goes back to the agent at most %d time%s.%s" % (
        value, "" if value == 1 else "s", " Hermes stops at %d (its `agent.max_verify_nudges`), so that is what counts."
        % bound if bound < value else "")


def _set(params: dict, keys: tuple) -> tuple:
    """One setting of ``SETTINGS``, saved through Hermes."""
    key, value = params.get("key"), params.get("value")
    if not isinstance(key, str) or key not in SETTINGS:
        raise Refused("Foreman: that setting cannot be changed from here.")
    if not SETTINGS[key](value):
        raise Refused("Foreman: that is not a value `%s` takes. Nothing was changed." % key)
    if key != "notify":
        return (lambda: _save(key, value)), "%s %s" % (key, value)
    if value == "on" and not notify.valid_target(notify.destination()):
        raise Refused(notify.say_where("on"))
    return _typed("notify " + value, keys), "notify " + value


MAX_MODEL = 200
_saving = threading.Lock()  # two windows' choices are saved one after the other


def _named(value: Any) -> bool:
    """A provider's or a model's id as Hermes lists it, or "": one printable line."""
    return isinstance(value, str) and len(value) <= MAX_MODEL and value == value.strip() and \
        detector.printable(value) == value == detector.one_line(value)


def _save_reviewer(provider: str, model: str) -> str:
    # The model goes first out and last in: a review that starts meanwhile, or a write that fails, finds no choice of
    # Foreman's own (Hermes's pick counts), never one provider with another's model.
    with _saving:
        for done, (key, value) in enumerate([("reviewer_model", ""), ("reviewer_provider", provider)]
                                            + ([("reviewer_model", model)] if model else [])):
            problem = notify._set(key, value)
            if problem is not None:
                return notify.not_saved(problem) + (". Until you choose again, Hermes's own pick reviews." if done else "")
    who = review.reviewer_now(board._CTX)
    same = " It is the same model that writes the code: another one finds more." if who["same_model"] else ""
    if not model:
        return "Foreman: Hermes's own pick reviews again: %s.%s" % (who["name"] or "there is none now", same)
    return "Foreman: %s reviews from now on.%s" % (review._label(provider, model), same)


def _reviewer(params: dict) -> tuple:
    """The model picked in the settings page's menu; with both empty, back to the one picked in Hermes."""
    provider, model = params.get("provider"), params.get("model")
    if not _named(provider) or not _named(model) or bool(provider) != bool(model):
        raise Refused("Foreman: that is not a model Hermes lists. Nothing was changed.")
    # A choice that Hermes would refuse at the review is not saved.
    refused = review.may_ask(board._CTX, review.hermes_config(), provider, model)[1] if model else ""
    if refused:
        raise Refused("Foreman: it cannot ask for %s: %s. You can also choose the reviewer in Settings → Models → Auxiliary "
                      "→ Foreman review. Nothing was changed." % (review._label(provider, model), refused))
    return (lambda: _save_reviewer(provider, model)), "reviewer %s" % (review._label(provider, model) if model else "Hermes's pick")


def act(params: Any, sid: str) -> dict:
    params = params if isinstance(params, dict) else {}
    action, cwd = params.get("action"), params.get("cwd")
    cwd = cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None
    keys = where.keys_of(sid)
    if action == "point":
        work, typed = _point(params, keys)
    elif action == "use":
        work, typed = _use(params, keys)
    elif action == "choose":
        work, typed = _choose(params, keys)
    elif action == "review_first":
        work, typed = _review_first(params, keys)
    elif action == "reject":
        do, typed = _reject(params, keys)
        work = _in_chat(cwd, keys, do)
    elif action in ("later", "now", "trials", "unfollow"):
        do, typed = {"trials": _trials, "unfollow": _unfollow}.get(action, _later)(params, keys)
        work = _in_chat(cwd, keys, do)
    elif action in ("allow", "deny"):
        work, typed = _decide(params, keys)
    elif action == "set":
        work, typed = _set(params, keys)
    elif action == "reviewer":
        work, typed = _reviewer(params)
    elif isinstance(action, str) and action in ACTIONS:
        typed = ACTIONS[action](params)
        if running.open_choice(keys) is not None:
            running.close_choice(keys)  # the person moved on, as when they type another command
        work = _in_chat(cwd, keys, _typed(typed, keys))
    else:
        raise Refused("Foreman does not know that action. Update Foreman, or type the command.")
    # The chat's own id goes last, as a typed command leaves it: the pane answers a card there (and reads four of them).
    sessions = [k for k in keys if k != sid][:3] + [sid]
    # The same words in another folder may be about another repository: not the same run.
    setting = action in ("set", "reviewer")
    at = params["path"] if action in ("allow", "deny") else None if setting or action == "notify_test" else \
        cwd if params.get("repo") is None and params.get("id") is None else None
    command = ("Setting: " if setting else "/foreman ") + typed  # a setting has no command to type
    return {"id": running.start(work, typed.split(None, 1)[0], command, sessions, board._CTX, at,
                                setting=setting)}


def rpc(params: Any = None, *, session_id: Optional[str] = None, **_kwargs) -> dict:
    """``plugin.foreman.act`` with ``{"session_id", "cwd", "action", …}``: ``{"id"}`` of the command's record, or
    ``{"refused"}`` with what to tell the person. Never waits for the work."""
    if gate.turned_off():
        return {"refused": "Foreman: " + gate.TURNED_OFF}
    if not isinstance(session_id, str) or not 0 < len(session_id) <= where.MAX_ID:
        return {"refused": "Foreman: open a chat first; an action belongs to one."}
    try:
        with running.called_by(window=True):
            return act(params, session_id)
    except Refused as e:
        return {"refused": str(e)}
    except Exception as e:  # the answer to a click is always something to read
        logger.warning("foreman: an action could not be started", exc_info=True)
        return {"refused": "Foreman failed: %s: %s" % (type(e).__name__, detector.one_line(e, 300))}
