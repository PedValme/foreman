"""A ``/foreman`` command typed in Hermes Desktop, from Enter to its result.

Desktop draws nothing between Enter and a slash command's reply, gives the call 30 seconds, and then sends the same
command a second time through another method (seen on Hermes v1.0.8). A review or a merge takes longer than that: it
ran twice while the person saw nothing, and then an error, although both runs had finished. So there:

- The command runs in its own thread, with the session's context, and its record (``running/<id>.json`` in Foreman's
  data directory) is written before it starts: Desktop's strip and pane show it at once, with the time it has taken.
- A command that ends within ``grace`` answers in the chat as always, and the pane keeps it for the day. One that does not is acknowledged there, well
  before the 30 seconds, and goes on; its result waits in the record, a notice says it is ready, and
  ``/foreman result`` prints it.
- The same command sent again by the same chat while it runs joins the run in progress.
- A command that dies says so: an exception is a failure with its text, and a run whose process stopped beating
  (a restart, a crash) reads as interrupted.

A question (``ctx.ask_choice``) cannot be answered inside a Desktop command, so none is asked there (``may_ask``) and
the command says what to type instead. Terminals and messaging chats have no such deadline: a command there runs as
it always did, in the call itself.

A record, a question and a merge's card belong to the chat, the user and the profile that asked (``owner``): anyone else
reads and answers them as if they did not exist (``mine``).
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Iterable, Iterator, Optional

from . import detector, gate, grants

logger = logging.getLogger(__name__)

RUNNING_DIR = "running"
GRACE_SECONDS = 10.0        # a command that reads git or GitHub usually answers in the chat within this
SLOW_GRACE_SECONDS = 2.0    # one that asks a model never does: acknowledged at once
SLOW = ("review", "merge")
BEAT_SECONDS = 5.0
STALE_SECONDS = 25.0        # no beat for this long: the process that ran it is gone (panel_api says the same)
KEEP_SECONDS = 24 * 3600
CHOICE_SECONDS = 30 * 60    # a question about the repository can be answered this long (panel_api says the same)
MAX_RECORDS = 30
MAX_RESULT = 40000
# The clients that send a slash command with a deadline (of gateway/session_client.py CLIENT_KINDS). Not the terminal,
# nor Hermes Mobile: seen on its 1.0 for iOS, a command of 70 seconds ran once and its question was answered, while a
# question asked after the command had returned was closed at once. There a command asks in the call itself.
WINDOW_KINDS = ("desktop", "webapp")
_ID = re.compile(r"[0-9a-f]{12}")

_lock = threading.Lock()
_jobs: dict = {}
_ASKING: contextvars.ContextVar = contextvars.ContextVar("foreman_may_ask", default=True)


class Choice(str):
    """A command's text that asks the person which repository it is for (``board.ask_repository``). ``typed`` is what
    goes on once it is answered; None for ``/foreman use`` itself."""

    def __new__(cls, text: str, typed: Optional[str], options: list, names: Optional[dict] = None):
        self = super().__new__(cls, text)
        self.typed, self.options, self.asked = typed, options, time.time()
        self.names = names or {}  # how each is shown where a whole path is not
        self.id = uuid.uuid4().hex[:12]  # its record's, where it has one: the id a button answers with
        return self


class MergeCard(str):
    """A merge that waits for the person's confirmation in Desktop (``board._merge``): the text the chat shows, what the
    card draws (``shown``) and what a confirmation is held to (``held``: the repository, the pull request, its exact
    head, the method, why it was not reviewed and the reviewer's block it showed). Answered once, by its id."""

    def __new__(cls, text: str, shown: dict, held: dict):
        self = super().__new__(cls, text)
        self.shown, self.held, self.asked, self.id = shown, held, time.time(), uuid.uuid4().hex[:12]
        return self


class Placed(str):
    """A command's reply with ``where``, the line that says which repository it is about (``where.run``). Apart from the
    text, whose first line is the result wherever only one line is shown (the pane, a notice)."""

    def __new__(cls, text: str, where: str):
        self = super().__new__(cls, text)
        self.where, self.then = where, getattr(text, "then", None)
        return self


class Reviewed(str):
    """A review's reply with ``then``, the pull request it was of (``review._what_next``): the pane offers to go on with it."""

    def __new__(cls, text: str, then: dict):
        self = super().__new__(cls, text)
        self.then = then
        return self


def shown(text: str) -> str:
    """A reply as the chat shows it."""
    return "%s\n%s" % (text.where, text) if isinstance(text, Placed) else text


OPEN = ("choose", "confirm")  # the states that wait for the person
CARD_ID = "<card>"  # in a card's text, the place of the id it gets here (``_work``)
_cards: dict = {}  # id -> MergeCard, in memory only, like the questions


# ─── Whose it is ─────────────────────────────────────────────────────────────

# Who runs the command: the user Hermes names, whether the chat is one of this machine's own (a terminal, Desktop) and
# not a messaging one, and whether the interface calls. There Hermes authorized the window for that chat and names no
# user: the chat is the proof, and only for a local one, whose owner is who Hermes let in.
_CALLER: contextvars.ContextVar = contextvars.ContextVar("foreman_caller", default=("", True, False))


@contextlib.contextmanager
def called_by(user: Any = None, local: bool = True, window: bool = False) -> Iterator[None]:
    token = _CALLER.set((str(user) if user else "", local, window))
    try:
        yield
    finally:
        _CALLER.reset(token)


def owner(sessions: Iterable) -> dict:
    """Who a command's record, question and card belong to: the chat, its user and the profile."""
    user, local, _window = _CALLER.get()
    return {"sessions": list(sessions), "home": gate.hermes_home() or "", "user": user, "local": local}


def caller(keys: Iterable) -> dict:
    """The one who asks now, for ``mine``."""
    return dict(owner(keys), window=_CALLER.get()[2])


def mine(owned: dict, who: dict) -> bool:
    """Whether ``who`` may see and answer what belongs to ``owned``. A record that names no profile is an older
    Foreman's: it has its chat only. No chat on either side: nobody's."""
    sessions = owned.get("sessions")
    if not isinstance(sessions, list) or not any(k and k in sessions for k in who["sessions"]):
        return False
    if "home" not in owned:
        return True
    if owned["home"] != who["home"] or owned.get("local") is not who["local"]:
        return False
    return who["window"] or owned.get("user") == who["user"] or (who["local"] and not owned.get("user"))


def keep_card(card: MergeCard, sessions: list) -> None:
    """Hold ``card``; an older one of the same pull request is closed, whatever chat asked for it: one pull request, one
    decision."""
    same, card.owner = (card.held["root"], card.held["number"]), owner(sessions)
    with _lock:
        old = [i for i, c in _cards.items() if (c.held["root"], c.held["number"]) == same
               or time.time() - c.asked > CHOICE_SECONDS]
        for i in old:
            del _cards[i]
        _cards[card.id] = card
    for i in old:
        close_card(i)


def close_cards(root: str, number: int) -> None:
    """The pull request was merged, or sent back: no card of it waits for an answer."""
    with _lock:
        old = [i for i, c in _cards.items() if (c.held["root"], c.held["number"]) == (root, number)]
        for i in old:
            del _cards[i]
    for i in old:
        close_card(i)


def card(card_id: str, keys: tuple) -> Optional[MergeCard]:
    """The open card ``card_id`` names, left open; None too when it is not the caller's."""
    who = caller(keys)
    with _lock:
        found = _cards.get(card_id)
        return found if found is not None and mine(found.owner, who) and _open(found) else None


def take_card(card_id: str, keys: tuple) -> Optional[MergeCard]:
    """The card ``card_id`` names, for one caller only; None when it was answered, replaced, or is too old, or is not
    the caller's: then it stays open for whom it belongs to."""
    who = caller(keys)
    with _lock:
        found = _cards.get(card_id)
        if found is not None:
            if not mine(found.owner, who):
                return None
            del _cards[card_id]
    close_card(card_id, who)
    return found if found is not None and _open(found) else None


def _open(asked: Any) -> bool:
    return time.time() - asked.asked < CHOICE_SECONDS


# id -> the question a chat's user has open, in memory only: what a click goes on with is never read from a file.
_choices: dict = {}


def open_choice(keys: tuple) -> Optional[Choice]:
    who = caller(keys)
    with _lock:
        return next((c for c in reversed(list(_choices.values())) if mine(c.owner, who) and _open(c)), None)


def take_choice(keys: tuple, choice: Choice) -> bool:
    """Close ``choice`` to answer it: True for one caller only, however many clicks or windows answer it."""
    who = caller(keys)
    with _lock:
        held = _choices.get(choice.id) is choice and mine(choice.owner, who)
        if held:
            del _choices[choice.id]
    if held:
        close_choice(keys)
    return held


def close_choice(keys: tuple) -> None:
    """The caller's question is answered, replaced or left behind: nothing on screen offers it any more."""
    who = caller(keys)
    with _lock:
        for i in [i for i, c in _choices.items() if mine(c.owner, who)]:
            del _choices[i]
    for record in records():
        if record.get("state") == "choose" and mine(record, who):
            record.update(state="done", delivered=True)
            _save(record)
    _changed()


def close_card(run_id: str, who: Optional[dict] = None) -> None:
    """A question or a merge that was answered, or that a reload forgot: its card leaves the screen. ``who``: the caller
    that names it, where one does; another's stays as it is."""
    for record in records():
        if record["id"] == run_id and record.get("state") in OPEN and (who is None or mine(record, who)):
            record.update(state="done", delivered=True)
            _save(record)
            _changed()


def keep_choice(choice: Choice, sessions: list) -> None:
    close_choice(tuple(sessions))
    choice.owner = owner(sessions)
    with _lock:
        for i in [i for i, c in _choices.items() if not _open(c)]:
            del _choices[i]
        _choices[choice.id] = choice


def may_ask() -> bool:
    """Whether the person can answer a question asked from inside the running command."""
    return bool(_ASKING.get())


def in_window(ctx: Any, platform: Optional[str]) -> bool:
    """Whether a window with a deadline (Desktop) is attached to the calling chat. False when Hermes cannot say, and
    in a messaging chat, also one that is open in Desktop too: Hermes says who is attached, not who typed, and there
    the person may be on the phone, with buttons to answer and no strip to look at."""
    if platform != "local":
        return False
    viewers = getattr(ctx, "session_viewers", None)
    if not callable(viewers):
        return False
    try:
        return any(isinstance(v, dict) and v.get("kind") in WINDOW_KINDS for v in viewers() or [])
    except Exception:
        logger.debug("foreman: cannot read the session's viewers", exc_info=True)
        return False


# ─── On the phone ────────────────────────────────────────────────────────────

PHONE_SECONDS = 3.0  # a command there that takes longer says that it is working: the app shows nothing meanwhile
_NOTICE: contextvars.ContextVar = contextvars.ContextVar("foreman_notice", default=None)


def _on_phone(ctx: Any, platform: Optional[str]) -> bool:
    if platform != "local" or not callable(getattr(ctx, "session_viewers", None)):
        return False
    try:
        return any(isinstance(v, dict) and v.get("kind") == "mobile" for v in ctx.session_viewers() or [])
    except Exception:
        logger.debug("foreman: cannot read the session's viewers", exc_info=True)
        return False


class _Notice:
    """One notice of one command: that it is working, then how it ended."""

    def __init__(self, post: Callable, command: str):
        self.post, self.command = post, command
        self.lock, self.timer, self.sent, self.over = threading.Lock(), None, None, False

    def wait(self) -> None:
        """Say that it is working, unless something is said within ``PHONE_SECONDS``."""
        self.timer = threading.Timer(PHONE_SECONDS, contextvars.copy_context().run, args=(self._working,))
        self.timer.daemon = True
        self.timer.start()

    def _working(self) -> None:
        with self.lock:
            if self.over or self.sent is not None:
                return
            try:
                self.sent = self.post("Foreman: `%s` is working. A review can take a minute or two; its question or its "
                                      "answer comes here." % self.command)
            except Exception:
                logger.warning("foreman: cannot say that a command is working", exc_info=True)

    def end(self, text: str) -> None:
        self.timer.cancel()
        with self.lock:  # a notice on its way is out before it is changed
            self.over = True
            edit = getattr(self.sent, "edit", None)
        if callable(edit):
            try:
                edit("Foreman: `%s` ended: %s" % (self.command, headline(text)))
            except Exception:
                logger.warning("foreman: cannot change the notice of a command", exc_info=True)


def in_place(work: Callable[[], str], command: str, sessions: list, ctx: Any, platform: Optional[str]) -> str:
    """``work`` in the call itself. On the phone, one that takes a while says so, and its result is kept for
    ``/foreman result``: a phone that lost its connection meanwhile never gets the reply."""
    post = getattr(ctx, "post_message", None)
    if not callable(post) or not _on_phone(ctx, platform):
        return work()
    job = _Job(None, detector.one_line(command, 160), sessions)
    notice = _Notice(post, job.record["command"])
    token = _NOTICE.set(notice)
    notice.wait()
    text, state = "Foreman failed.", "failed"
    try:
        text, state = work(), "done"
        return text
    except Exception as e:
        text = "Foreman failed: %s: %s" % (type(e).__name__, detector.one_line(e, 300))
        raise
    finally:
        _NOTICE.reset(token)
        notice.end(text)
        if time.time() - job.record["started"] >= PHONE_SECONDS:
            job.record.update(state=state, finished=time.time(), text=text[:MAX_RESULT], background=True, delivered=True,
                              where=getattr(text, "where", ""))
            _save(job.record)


def say_working(text: str, ctx: Any, platform: Optional[str]) -> None:
    """``text`` in the chat now, from inside a command that goes on for minutes: a message where Hermes can post one, a line
    in the classic terminal. On the phone its own notice says it (``in_place``). Never raises."""
    if _NOTICE.get() is not None:
        return
    post = getattr(ctx, "post_message", None)
    try:
        if callable(post) and getattr(post(text), "ok", True) is not False:
            return
        if (platform or "").lower() == "cli":  # never an adapter's: its standard output is its answer
            print(text, flush=True)
    except Exception:
        logger.warning("foreman: cannot say that a review is running", exc_info=True)


def asker(ask: Callable) -> Callable:
    """``ask``, without a notice while the person decides: the question is the news. After it the wait starts again."""
    notice = _NOTICE.get()
    if notice is None:
        return ask

    def asked(question: str, choices: list) -> Optional[str]:
        notice.timer.cancel()
        try:
            return ask(question, choices)
        finally:
            notice.wait()
    return asked


# ─── Records ─────────────────────────────────────────────────────────────────

def _dir() -> str:
    path = os.path.join(grants.store_dir(), RUNNING_DIR)
    os.makedirs(path, exist_ok=True)
    return path


def _patiently(step: Callable[[], None]) -> None:
    """Windows refuses to replace or delete a file while the panel reads it: a moment later it does not."""
    for wait in (0.02, 0.05, 0.1, 0.2, 0.4):
        try:
            return step()
        except PermissionError:
            time.sleep(wait)
    step()


def _save(record: dict) -> None:
    """Never raises: a record that cannot be kept must not stop the command it is about."""
    try:
        where = _dir()
        fd, tmp = tempfile.mkstemp(prefix=".run-", dir=where)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh)
            _patiently(lambda: os.replace(tmp, os.path.join(where, record["id"] + ".json")))
        except BaseException:
            os.unlink(tmp)
            raise
    except Exception:
        logger.warning("foreman: cannot record a running command", exc_info=True)


def _drop(run_id: str) -> None:
    try:
        path = os.path.join(_dir(), run_id + ".json")
        _patiently(lambda: os.unlink(path))
    except OSError:
        pass


def _changed() -> None:
    from . import panel_api
    panel_api.notify_changed()


def state_of(record: dict, now: Optional[float] = None) -> str:
    """running, choose, confirm, done, failed or interrupted."""
    state = record.get("state")
    if state != "running":
        return state if state in ("done", "failed", *OPEN) else "interrupted"
    beat = record.get("beat")
    fresh = isinstance(beat, (int, float)) and (time.time() if now is None else now) - beat < STALE_SECONDS
    return "running" if fresh else "interrupted"


def records() -> list:
    """Every readable record, the newest first. Old ones are deleted, and any past ``MAX_RECORDS``: what the chat
    already has goes first, never a result still to be read while there is one that was."""
    out = []
    try:
        where = _dir()
        names = [n for n in os.listdir(where) if n.endswith(".json") and _ID.fullmatch(n[:-5])]
    except OSError:
        return out
    for name in names:
        try:
            with open(os.path.join(where, name), "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("id") == name[:-5] and isinstance(record.get("started"), (int, float)):
            out.append(record)
    out.sort(key=lambda r: r["started"], reverse=True)
    now = time.time()
    kept = []
    for record in sorted(out, key=lambda r: bool(r.get("delivered"))):  # stable: each half stays newest first
        over = len(kept) >= MAX_RECORDS or now - record["started"] > KEEP_SECONDS
        if over and state_of(record, now) != "running":
            _drop(record["id"])
        else:
            kept.append(record)
    kept.sort(key=lambda r: r["started"], reverse=True)
    return kept


# ─── One run ─────────────────────────────────────────────────────────────────

class _Job:
    def __init__(self, key: Optional[tuple], command: str, sessions: list):
        self.key, self.done, self.acknowledged, self.text = key, threading.Event(), False, ""
        self.quiet = self.clicked = False
        now = time.time()
        self.record = {"id": uuid.uuid4().hex[:12], "command": command, **owner(sessions), "state": "running",
                       "started": now, "beat": now, "finished": None, "text": "", "background": False, "delivered": False}


def _beat(job: _Job) -> None:
    while not job.done.wait(BEAT_SECONDS):
        with _lock:  # never after the end: a late beat must not write "running" over the result
            if not job.done.is_set():
                job.record["beat"] = time.time()
                _save(job.record)


def _work(job: _Job, work: Callable[[], str], ctx: Any) -> None:
    _ASKING.set(False)  # this thread's own copy of the context
    try:
        text, state = work(), "done"
    except BaseException as e:  # the thread's last word: nothing else would ever tell the person
        logger.warning("foreman: /foreman failed", exc_info=True)
        text, state = "Foreman failed: %s: %s" % (type(e).__name__, detector.one_line(e, 300)), "failed"
    if isinstance(text, Choice):
        text.id = job.record["id"]
        keep_choice(text, job.record["sessions"])
        state, job.record["options"] = "choose", text.options
    elif isinstance(text, MergeCard):
        text.id = job.record["id"]
        keep_card(text, job.record["sessions"])
        state, job.record["card"] = "confirm", text.shown
        text = text.replace(CARD_ID, text.id)
    with _lock:
        job.text = text
        job.record.update(state=state, finished=time.time(), text=text[:MAX_RESULT], where=getattr(text, "where", ""))
        if getattr(text, "then", None):
            job.record["then"] = text.then
        if job.record.get("setting"):
            job.record["delivered"] = True
        late = job.acknowledged
        if late:
            _save(job.record)
        job.done.set()
    if not late:
        return  # the call is still waiting: it answers in the chat and saves the record
    _changed()
    post = getattr(ctx, "post_message", None)
    if callable(post) and not job.quiet:
        try:
            sent = post("Foreman: `%s` %s: %s %s" % (
                job.record["command"], {"done": "finished", "choose": "needs an answer",
                                           "confirm": "waits for you"}.get(state, "failed"),
                headline(text), "Pick it in Foreman's pane, or see it with `/foreman result`."
                if state in OPEN else
                "`/foreman result` prints it in the chat."))
            if getattr(sent, "ok", True) is False:  # Hermes answers a refusal, it does not raise
                # Expected of a button's: Hermes binds no chat to a plugin method, and the window that asked says it itself.
                logger.log(logging.DEBUG if job.clicked else logging.WARNING,
                           "foreman: the notice that a command finished was refused: %s",
                               detector.one_line(getattr(sent, "error", ""), 200))
        except Exception:
            logger.warning("foreman: cannot say that a command finished", exc_info=True)


def headline(text: str) -> str:
    """The first line that says something, as one line that ends like a sentence."""
    first = next((line for line in (text or "").splitlines() if line.strip()), "no output")
    first = detector.one_line(first, 160)
    return first if first[-1:] in ".!?" else first + "."


def _took(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return "%d s" % seconds if seconds < 60 else "%d min %d s" % divmod(seconds, 60)


PANEL_OFF = ("Foreman's panel is off in this Desktop. Keep it on to see what the commands of the chats on screen are doing, "
             "and their results: Hermes Market → Installed → Foreman (classic layout: Capabilities → Plugins, Desktop).")


def panel_on() -> bool:
    """Whether some Desktop window has Foreman's panel on: it asks for its data every few seconds, and the route it
    asks leaves a mark (``panel_api.mark_seen``)."""
    from . import panel_api
    try:
        return time.time() - os.stat(os.path.join(_dir(), panel_api.SEEN_FILE)).st_mtime < panel_api.SEEN_SECONDS
    except OSError:
        return False


def _acknowledge(record: dict) -> str:
    age = time.time() - record["started"]
    since = "started" if age < SLOW_GRACE_SECONDS + 1 else "still running, %s so far" % _took(age)
    if panel_on():
        return ("Foreman: `%s` %s. You can keep working: its progress and its result stay in Foreman's pane, in "
                "this chat, until you read them. `/foreman result` prints it here." % (record["command"], since))
    return ("Foreman: `%s` %s. You can keep working: a notice says when it is ready, and `/foreman result` prints it "
            "here.\n%s" % (record["command"], since, PANEL_OFF))


def _begin(work: Callable[[], str], name: str, command: str, sessions: list, ctx: Any, clicked: bool = False,
           at: Optional[str] = None, setting: bool = False) -> tuple:
    """(the job, None) of ``command`` in its thread, one however often it is asked for; or (None, its record) when it
    runs in a thread this module does not hold. ``clicked``: started from the interface, which shows how it goes, so no
    chat waits for it, and a notice says that it ended only of a review, which takes minutes. ``at``: the folder it is about,
    when its words do not say which.
    ``setting``: a change of a setting, read on the page it was made from: it is never news, nor a chat's last result."""
    shown = detector.one_line(command, 160)
    who = caller(sessions)
    # No session, nothing to join on.
    key = (who["home"], sessions[0], " ".join(command.split()), at) if sessions else None
    earlier = records()
    with _lock:
        for k in [k for k, j in _jobs.items() if j.done.is_set()]:
            del _jobs[k]
        job = _jobs.get(key) if key else None
        if job is not None and not mine(job.record, who):  # another user of the chat typed the same
            job = key = None
        if job is None:
            # A run this module does not hold: the plugin was reloaded while its thread went on.
            other = next((r for r in earlier if key and mine(r, who) and r["sessions"][0] == sessions[0]
                          and r.get("command") == shown and r.get("at") == at and state_of(r) == "running"), None)
            if other is not None:
                return None, other
            job = _Job(key, shown, sessions)
            if at:
                job.record["at"] = at
            if setting:
                job.record["setting"] = True
            if clicked:
                job.clicked = job.acknowledged = job.record["background"] = True
                job.quiet = name != "review"
            _jobs[key or job.record["id"]] = job
            _save(job.record)
            fresh = True
        else:
            fresh = False
    if fresh:
        _changed()
        threading.Thread(target=contextvars.copy_context().run, args=(_work, job, work, ctx),
                         name="foreman-" + name, daemon=True).start()
        # Its own copy too: Hermes keeps the profile, and so the folder of the record, in the context.
        threading.Thread(target=contextvars.copy_context().run, args=(_beat, job), name="foreman-beat", daemon=True).start()
    return job, None


def start(work: Callable[[], str], name: str, command: str, sessions: list, ctx: Any = None,
          at: Optional[str] = None, setting: bool = False) -> str:
    """Run ``work`` for a click in the interface: the id of its record, at once. Its result stays unread in the pane."""
    job, other = _begin(work, name, command, sessions, ctx, clicked=True, at=at, setting=setting)
    return job.record["id"] if job is not None else other["id"]


def run(work: Callable[[], str], name: str, command: str, sessions: list, ctx: Any = None,
        grace: Optional[float] = None) -> str:
    """Run ``work`` as described above and return what the chat shows now: its text, or the acknowledgement."""
    if grace is None:
        grace = SLOW_GRACE_SECONDS if name in SLOW else GRACE_SECONDS
    job, other = _begin(work, name, command, sessions, ctx)
    if job is None:
        return _acknowledge(other)
    job.done.wait(grace)
    with _lock:
        if not job.done.is_set():
            job.acknowledged = job.record["background"] = True
            _save(job.record)
            return _acknowledge(job.record)
        # The chat has it, and the pane keeps it with the day's others; a question stays open until it is answered.
        job.record["delivered"] = job.record["state"] not in OPEN
        _save(job.record)
    _changed()
    return job.text


# ─── /foreman result ─────────────────────────────────────────────────────────

def cmd_result(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    wanted = (args or "").strip().lower()
    if wanted and not _ID.fullmatch(wanted):
        return "Usage: /foreman result   (the last command of this chat that went on in the background)"
    choice, who = open_choice(keys), caller(keys)
    if choice is not None and wanted in ("", choice.id):  # what waits for the person comes first
        return str(choice)
    if wanted:
        found = [r for r in records() if r["id"] == wanted and mine(r, who)]
    else:  # never one that answered in the chat by itself: one to read, else one still running, else the last read
        found = [r for r in records() if r.get("background") and r.get("state") != "choose" and not r.get("setting")
                 and mine(r, who)
                 and not (r.get("state") == "confirm" and card(r["id"], keys) is None)]  # one nobody can answer any more
        found.sort(key=lambda r: 2 if r.get("delivered") else 1 if state_of(r) == "running" else 0)
    if not found:
        return "Foreman: no command of this chat went on in the background in the last 24 hours."
    record = found[0]
    state, command = state_of(record), detector.one_line(record.get("command"), 160)
    if state == "running":
        return "Foreman: `%s` is still running, %s so far." % (command, _took(time.time() - record["started"]))
    if not record.get("delivered") and state not in OPEN:
        record["delivered"] = True
        _save(record)
        _changed()
    if state == "confirm" and card(record["id"], keys) is None:
        return "Foreman: the confirmation `%s` asked for was not given in time, so it merged nothing." % command
    if state == "interrupted":
        return ("Foreman: `%s` was interrupted: Hermes stopped or restarted while it ran, so its result is not known. "
                "If it writes to GitHub (merge, reject), look at the pull request first; then type it again." % command)
    where = detector.one_line(record.get("where") or "", 500)
    return "Result of `%s` (%s):\n%s%s" % (command, _took((record.get("finished") or record["started"]) - record["started"]),
                                           where + "\n" if where else "", str(record.get("text") or ""))


SUBCOMMANDS = {"result": (cmd_result, "the result of this chat's last command that went on in the background")}
