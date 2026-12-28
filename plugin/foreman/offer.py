"""The one question a new person gets: whether a second model reviews changes too (docs/decisions/0021.md).

``auto_review`` is off as installed, and nobody would know that the choice exists. So Foreman asks once per Hermes profile,
while nothing is saved for that setting, whatever version the person comes from:

- in Hermes Desktop, a card of the pane with buttons (``pending``, read by ``plugin.foreman.read``);
- elsewhere, words after the reply of the first ``/foreman`` command (``after``), with the exact commands that answer.

It is said after the command's own reply, in the same message, and nothing waits for it: Hermes delivers a command's reply only when
its handler ends, so a question asked in place (``ctx.ask_choice``) would hold back the reply the person is waiting for. That
question is ``/foreman auto-review``'s, which the person types to be asked.

That it was asked is an empty file whose time is the first time. Without an answer the setting stays as it is, and what the person
does not answer in a day is not on screen any more. The agent has no way in: a slash command and the window's method are the
person's, no tool says that there is a question, and the gate refuses a command that writes the setting or this file.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

from . import board, gate, grants, pipeline, review, running

logger = logging.getLogger(__name__)

ASKED_FILE = "foreman-asked-review"  # in ``gate.STORE_FILES``
OPEN_SECONDS = 24 * 3600  # how long the pane's card waits for an answer
UNATTENDED = ("webhook", "msgraph_webhook", "api_server", "cron")  # nobody reads the question there, and it is asked once

WHAT = ("It reads a change and catches what fixed rules cannot, such as a test loosened until it passes. Each review sends "
        "the change's diff to the model you choose and uses its quota.")
MEANS = ("Turned on, a merge of a change nobody reviewed suggests a review first. It never starts one by itself, and a merge never waits "
         "for one.")
LATER = "You can change it whenever you want, with the same commands or in Foreman's settings in Hermes Desktop."
COMMANDS = "  Turn it on:    /foreman auto-review on\n  Leave it off:  /foreman auto-review off"


def chosen() -> bool:
    """Whether the person has a level saved, whatever it is. True too where Hermes cannot say: never a question by mistake."""
    get = getattr(board._CTX, "get_config", None)
    if not callable(get):
        return True
    try:
        return get("auto_review", None) is not None
    except Exception:
        logger.warning("foreman: cannot read whether the review was chosen", exc_info=True)
        return True


def _first() -> bool:
    """True for one caller only, of all the chats and processes of the profile. A question that cannot be noted would be
    asked for ever, so it is not asked."""
    try:
        with open(os.path.join(grants.store_dir(), ASKED_FILE), "x", encoding="utf-8"):
            return True
    except FileExistsError:
        return False
    except OSError:
        logger.warning("foreman: cannot note that the review was offered", exc_info=True)
        return False


def pending() -> bool:
    """Whether the pane shows its card now. The pane asks when the card would be on screen: that is the first time."""
    if chosen():
        return False
    if _first():
        return True
    try:
        return time.time() - os.stat(os.path.join(grants.store_dir(), ASKED_FILE)).st_mtime < OPEN_SECONDS
    except OSError:
        return False


def after(out: str, typed: str, ctx: Any, platform: Optional[str]) -> str:
    """The reply ``out`` to the command ``typed``, with the question under it the first time. Never raises, and never touches what
    the command said."""
    try:
        if (typed.split() or [""])[0].lower() == "auto-review" or (platform or "").lower() in UNATTENDED or gate.turned_off():
            return out
        if running.in_window(ctx, platform) and running.panel_on():  # the pane asks it, with buttons
            return out
        if chosen() or not _first():
            return out
        return "%s\n\n%s\n%s\n%s\n%s" % (
            out, board.wrap("Foreman asks you this once: do you want a second model to review changes too? " + WHAT),
            board.wrap(MEANS + " It is off now, and stays off if you do not answer."), COMMANDS, board.wrap(LATER))
    except Exception:
        logger.warning("foreman: cannot offer the review", exc_info=True)
        return out


# ─── /foreman auto-review ────────────────────────────────────────────────────

USAGE = "Usage: /foreman auto-review [on|off]. Nothing was changed."
_NOW = {"off": "off: a review runs only when you ask for it", "merge": "on: a merge without a review of that change suggests one first",
        "finish": "on, for every turn of the agent, and a merge without a review suggests one first"}


def _reviewer() -> str:
    """Who would review now, and where to choose another."""
    who = review.reviewer_now()
    if not who["name"]:
        return "There is no model to review with now: %s." % "; ".join(who["notes"]).rstrip(".")
    return ("The reviewer is %s%s. To choose another: Foreman's settings in Hermes Desktop, or `hermes model` → Configure auxiliary models "
            "→ Foreman review in a terminal." % (who["name"], ", the same model that writes the code: another one finds more"
                                                  if who["same_model"] else ""))


def cmd_auto_review(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    """The person's answer, typed; without one, the question, asked in place where Hermes can."""
    from . import act
    word, now = args.strip().lower(), pipeline.level()
    if word not in ("", "on", "off"):
        return USAGE
    if not word:
        _first()  # it was asked now
        word = board._confirm("Do you want a second model to review changes too?\n%s\n%s\nIt is %s." % (WHAT, MEANS, _NOW[now]),
                              [("on", "Turn it on" if now == "off" else "Leave it on"), ("off", "Leave it off" if now == "off" else "Turn it off")]) or ""
        if word not in ("on", "off"):
            return "%s\n%s\n%s" % (board.wrap("Foreman: the second model's review is %s. Nothing was changed. %s %s" % (_NOW[now], WHAT, MEANS)),
                                   COMMANDS, board.wrap(LATER))
    if word == "on" and now != "off":  # "every turn" is on too, and more: it is not turned down
        return board.wrap("Foreman: the second model's review is already %s. %s" % (_NOW[now], _reviewer()))
    said = act._save("auto_review", "merge" if word == "on" else "off")
    return board.wrap("%s %s" % (said, _reviewer())) if word == "on" and pipeline.level() == "merge" else said


SUBCOMMANDS = {"auto-review": (cmd_auto_review, "[on|off]  whether a second model reviews changes too (off as installed; you only)")}
