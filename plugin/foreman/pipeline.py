"""The pipeline: one state per change (a pull request or a branch), from the gate to the merge.

write -> gate -> second-model review -> bounce back to the agent -> ready -> the owner approves -> merge

The state lives in the plugin data directory as ``pipeline.json`` (written atomically, by one process at a time; a
missing file starts empty, and one that is there and cannot be read is left as it is and nothing is recorded: ``state``
says so; nothing here ever raises into a hook). Its shape is a contract with the messaging notifier and the Desktop
panel::

    {"version": 1, "items": [{
      "id": "owner/repo#pr:6" | "owner/repo#branch:feat/x" | "local/<dirname>#branch:x",
      "repo": "owner/repo", "root": "/abs/path",
      "target": {"kind": "pr" | "branch", "number": 6 | null, "branch": "feat/x", "title": "...", "url": "..." | null},
      "head": "<full sha>" | null,
      "stage": "gate|review|bounced|ready|awaiting_owner|merged|rejected",
      "stages": [{"name": "gate", "status": "pass|fail|pending|skipped", "detail": "...", "at": "<ISO UTC>"},
                 {"name": "review", "status": "pass|notes|fail|pending|skipped|error", "detail": "...",
                  "model": "provider/model" | null, "at": "..."},
                 {"name": "owner", "status": "pending|approved|rejected|skipped", "detail": "", "at": "..."},
                 {"name": "merge", "status": "pending|done|refused|skipped", "detail": "squash", "at": "..."}],
      "bounces": 1, "max_bounces": 3, "updated": "<ISO UTC>",
      "events": [{"at": "...", "text": "..."}]}]}            # newest last, at most 50

Beside ``items``, ``follow`` is what the person said of whole repositories (``inbox.py``): of trials, or not followed any more.

An item may also carry what ``inbox.py`` documents (``github``, ``evidence``, ``later``, ``stuck``, ``gone``, ``left``) and::

      "question": {"until": <epoch>, "pid": 123 | null, "back": "ready"}  # the merge question open now: when it ends at the
                   # latest, the process that holds it (null: a harness asks it itself) and the stage it returns to
      "fork": true                                                        # a fork's: its branch is not the clone's
      "stuck": {..., "local": "<sha>"}  # the agent's own commit, when its pull request does not have it yet

Bookkeeping that is not part of that contract (notifications already sent, which diff a turn was nudged for,
which reviews counted as a bounce) lives next to it in ``pipeline-meta.json``. Both files are Foreman's store: the
agent cannot write them (``gate.STORE_FILES``).
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any, Callable, Optional

from . import detector, grants, inbox

logger = logging.getLogger(__name__)

PIPELINE_FILE = "pipeline.json"
META_FILE = "pipeline-meta.json"
VERSION = 1
MAX_ITEMS = 200
MAX_EVENTS = 50
MAX_NOTIFIED = 2000
MAX_PENDING = 100
MAX_REPOS = 50  # what GitHub answered per repository, past those with a change here
MAX_FOLLOW = 500  # repositories the person said something of
MAX_SEND_PER_CALL = 3
QUESTION_SECONDS = 30 * 60  # as long as Desktop's card can be answered (running.CHOICE_SECONDS)
STAGES = ("gate", "review", "bounced", "ready", "awaiting_owner", "merged", "rejected")
STATUSES = {"gate": ("pass", "fail", "pending", "skipped"),
            "review": ("pass", "notes", "fail", "pending", "skipped", "error"),
            "owner": ("pending", "approved", "rejected", "skipped"),
            "merge": ("pending", "done", "refused", "skipped")}
DONE = ("merged", "rejected")
LEVELS = ("merge", "finish", "off")
DEFAULT_LEVEL = "off"
DEFAULT_MAX_BOUNCES = 3
MOST_MINUTES = 30  # the most a review may take, all its tries together
MOST_BOUNCES = 10  # the most the interface offers: each one may be a model call
NOTIFY_KINDS = ("ready", "needs_owner", "merged", "rejected", "agent_merge")

# Tests replace these: the clock (epoch seconds), the settings and the notifier.
CLOCK: Callable[[], float] = time.time
SETTINGS_OVERRIDE: Optional[dict] = None
NOTIFIER: Optional[Callable[[dict], Any]] = None

_lock = threading.Lock()


# ─── Settings ────────────────────────────────────────────────────────────────

def _ctx():
    from . import review
    return review._CTX


def setting(key: str, default: Any = None) -> Any:
    if SETTINGS_OVERRIDE is not None:
        return SETTINGS_OVERRIDE.get(key, default)
    ctx = _ctx()
    try:
        value = ctx.get_config(key, default) if ctx is not None else default
    except Exception:
        return default
    return default if value is None else value


def level() -> str:
    """``auto_review``: off (the default), merge or finish. Anything else counts as the default. No level makes a merge
    wait for a model or call one: at merge and finish it suggests a review first when it has none."""
    raw = setting("auto_review", DEFAULT_LEVEL)
    if raw is False:  # YAML 1.1 reads an unquoted `off` as false
        return "off"
    value = str(raw or DEFAULT_LEVEL).strip().lower()
    return value if value in LEVELS else DEFAULT_LEVEL


def hermes_nudge_bound() -> int:
    """Hermes's own bound on consecutive pre_verify nudges in one turn (``agent.max_verify_nudges``, default 3)."""
    try:
        from . import review
        agent = review.hermes_config().get("agent")
        value = agent.get("max_verify_nudges") if isinstance(agent, dict) else None
        return max(1, int(value)) if value is not None else 3
    except Exception:
        return 3


def wanted_bounces() -> int:
    """``max_bounces`` as it is set (default 3), at least 1."""
    try:
        return max(1, int(setting("max_bounces", DEFAULT_MAX_BOUNCES)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BOUNCES


def max_bounces() -> int:
    """``max_bounces``, never more than Hermes's own nudge bound."""
    return min(wanted_bounces(), hermes_nudge_bound())


def review_minutes() -> int:
    """``review_minutes`` as the person set it, 1 to ``MOST_MINUTES``; 0 when they did not."""
    try:
        value = setting("review_minutes", 0)
        return 0 if isinstance(value, bool) else min(max(0, int(value)), MOST_MINUTES)
    except (TypeError, ValueError, OverflowError):
        return 0


# ─── Time ────────────────────────────────────────────────────────────────────

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(CLOCK()))


# ─── Store ───────────────────────────────────────────────────────────────────

def _path(name: str) -> str:
    return os.path.join(grants.store_dir(), name)


def _read(name: str) -> Any:
    return _read_file(name)[0]


def _read_file(name: str) -> tuple:
    """(content, None), or (None, why): "missing", "unreadable" (the system refuses it now) or "damaged"."""
    for wait in (0.02, 0.05, 0.1, None):
        try:
            with open(_path(name), "r", encoding="utf-8") as fh:
                return json.load(fh), None
        except FileNotFoundError:
            return None, "missing"
        except (ValueError, RecursionError):
            return None, "damaged"
        except OSError:  # Windows refuses it while another process replaces it
            if wait is None:
                return None, "unreadable"
            time.sleep(wait)


def _write(name: str, data: Any) -> None:
    path = _path(name)
    fd, tmp = tempfile.mkstemp(prefix=".pipeline-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _valid_item(item: Any) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("target"), dict)
            and isinstance(item.get("stages"), list) and isinstance(item.get("events"), list))


def _load() -> tuple:
    """(the state, None, the file's own content); or (an empty one, "unreadable" | "unsupported", {}) when there is a
    file that cannot be used."""
    data, problem = _read_file(PIPELINE_FILE)
    empty = {"version": VERSION, "items": [], "follow": {}}
    if problem == "missing":
        return empty, None, {}
    if problem or not isinstance(data, dict):
        return empty, "unreadable", {}
    if data.get("version") != VERSION:
        return empty, "unsupported", {}
    if not isinstance(data.get("items"), list):
        return empty, "unreadable", {}
    return {"version": VERSION, "items": [i for i in data["items"] if _valid_item(i)],
            "follow": dict(inbox._dict(data.get("follow")))}, None, data


def _whole_file(data: dict, was: dict) -> dict:
    """What is written: ``data``, and what the file had that is not understood here, as it was: a card without the
    documented shape does not count, and is not thrown away either."""
    whole = dict(was, version=VERSION, items=data["items"] + [i for i in was.get("items", []) if not _valid_item(i)])
    whole.pop("follow", None)
    return dict(whole, follow=data["follow"]) if data["follow"] else whole


def _meta_usable() -> bool:
    """Whether the bookkeeping can be written. A damaged one is put aside, whole, and starts again: without it no
    change could be recorded any more, and no decision is in it. One the system refuses to read now is left alone."""
    data, problem = _read_file(META_FILE)
    if problem == "damaged" or (problem is None and not isinstance(data, dict)):
        logger.warning("foreman: %s is damaged; it is kept as %s.damaged and starts again", META_FILE, META_FILE)
        os.replace(_path(META_FILE), _path(META_FILE) + ".damaged")
        return True
    return problem in (None, "missing")


def _load_meta() -> dict:
    data = _read(META_FILE)
    data = data if isinstance(data, dict) else {}
    notified = data.get("notified")
    nudged = data.get("nudged")
    counted = data.get("counted")
    pending = data.get("pending_notifications")
    calls = data.get("model_calls")
    last = data.get("last_review")
    return {"notified": [n for n in notified if isinstance(n, str)] if isinstance(notified, list) else [],
            "nudged": {k: v for k, v in nudged.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(nudged, dict) else {},
            "counted": {k: [x for x in v if isinstance(x, str)] for k, v in counted.items()
                        if isinstance(k, str) and isinstance(v, list)} if isinstance(counted, dict) else {},
            "pending_notifications": [e for e in pending if isinstance(e, dict)][-MAX_PENDING:]
            if isinstance(pending, list) else [],
            "model_calls": {k: v for k, v in calls.items() if isinstance(k, str) and isinstance(v, int)
                            and not isinstance(v, bool)} if isinstance(calls, dict) else {},
            "last_review": {k: v for k, v in last.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(last, dict) else {},
            "repos": _repos(data.get("repos"))}


def _repos(raw: Any) -> dict:
    """What GitHub last answered per repository (``reconcile``): ``{"owner/name": {"at": <epoch of the last answer>,
    "why": None | "why the last try failed", "tried": <epoch>, "fails": how many in a row, "missing": true}}``, the last one only
    when GitHub shows no repository by that name."""
    def moment(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e12 else None
    return {k: dict({"at": moment(v.get("at")), "why": v["why"] if isinstance(v.get("why"), str) and v["why"] else None,
                     "tried": moment(v.get("tried")) or 0, "fails": int(moment(v.get("fails")) or 0)},
                    **{"missing": True} if v.get("missing") is True else {})
            for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(raw, dict) else {}


def _prune(data: dict, meta: dict) -> None:
    items = data["items"]
    if len(items) > MAX_ITEMS:
        # Only what is in the history goes, the oldest first: a change under way is kept, however many there are.
        now = CLOCK()
        order = sorted((i for i, it in enumerate(items) if inbox.place(it, now)[0] == inbox.HISTORY),
                       key=lambda i: str(items[i].get("updated") or ""))
        drop = set(order[:len(items) - MAX_ITEMS])
        data["items"] = [it for i, it in enumerate(items) if i not in drop]
    meta["nudged"] = dict(list(meta["nudged"].items())[-MAX_ITEMS * 2:])
    ids = {i["id"] for i in data["items"]}
    meta["counted"] = {k: v[-20:] for k, v in meta["counted"].items() if k in ids}
    meta["last_review"] = {k: v for k, v in meta["last_review"].items() if k in ids}
    budgets = {_budget_key(i) for i in data["items"]}
    meta["model_calls"] = {k: v for k, v in meta["model_calls"].items() if k in budgets}
    here = {i.get("repo") for i in data["items"]}
    others = sorted((k for k in meta["repos"] if k not in here), key=lambda k: meta["repos"][k]["tried"])
    for k in others[:max(0, len(others) - MAX_REPOS)]:
        del meta["repos"][k]
    meta["notified"] = meta["notified"][-MAX_NOTIFIED:]
    if len(meta["pending_notifications"]) > MAX_PENDING:
        logger.warning("foreman: %d queued notification(s) dropped (more than %d waiting)",
                       len(meta["pending_notifications"]) - MAX_PENDING, MAX_PENDING)
        meta["pending_notifications"] = meta["pending_notifications"][-MAX_PENDING:]


# ─── Inside a hook ───────────────────────────────────────────────────────────

# Set by the hook wrappers (gate.on_pre_tool_call, gate.on_pre_verify) for the duration of the hook call. Inside a
# hook nothing is sent: a notification runs `hermes send` (up to 60 s) and Hermes gives a hook callback about 30 s.
_IN_HOOK: contextvars.ContextVar = contextvars.ContextVar("foreman_in_hook", default=False)


# What is left of the time one hook may wait for the store's lock, however many things it records; None outside a hook.
_WAIT_LEFT: contextvars.ContextVar = contextvars.ContextVar("foreman_wait_left", default=None)


@contextlib.contextmanager
def hook_context():
    token, wait = _IN_HOOK.set(True), _WAIT_LEFT.set([grants.LOCK_SECONDS])
    try:
        yield
    finally:
        _IN_HOOK.reset(token)
        _WAIT_LEFT.reset(wait)


def in_hook() -> bool:
    return bool(_IN_HOOK.get())


@contextlib.contextmanager
def patience(seconds: float = grants.LOCK_SECONDS):
    """What one command may wait for the store's lock in all, however many things it records."""
    token = _WAIT_LEFT.set([seconds])
    try:
        yield
    finally:
        _WAIT_LEFT.reset(token)


def flush_notifications() -> None:
    """Start sending the notifications that wait (queued inside hooks, or left by a process that ended). Called from
    non-hook entry points (every /foreman command, the tool handlers), which do not wait for it. Never raises; does
    nothing inside a hook."""
    if in_hook():
        return
    try:
        with _lock:
            waiting = bool(_load_meta()["pending_notifications"])
    except Exception:
        return
    if waiting and _notices_on():
        _send_apart()
    elif waiting:
        _mutate(lambda data, meta: None)  # turned off: they are for nobody


# ─── Notices, apart from every command ───────────────────────────────────────
# A notification runs `hermes send`, up to 60 s: no command waits for it. It waits in the store, one worker sends them one
# at a time, and each leaves the store only once it was tried: what a process that ends could not send, the next one sends.

EXIT_SECONDS = 2.0  # a process that ends (a one-shot session) waits this long for the notice on its way
_sending: dict = {}  # the state's folder -> [how many its worker may still send, how many times it was asked to]
_sending_lock = threading.Lock()
_workers: list = []
_closing = threading.Event()


def _notices_on() -> bool:
    if NOTIFIER is not None:
        return True
    try:
        from . import notify
        return notify.enabled()
    except Exception:
        return False


def _start_sender(run: Callable[[], None]) -> None:  # the tests send at once
    def apart() -> None:  # in the command's context (Hermes keeps the profile there), without its limits of time
        detector.WITHIN.set(None)
        _WAIT_LEFT.set(None)
        run()
    worker = threading.Thread(target=contextvars.copy_context().run, args=(apart,), name="foreman-notices", daemon=True)
    _workers[:] = [w for w in _workers if w.is_alive()] + [worker]
    worker.start()


def _send_apart() -> None:
    """Have a few of the notices that wait sent, by the one worker of this state; it is started when there is none."""
    key = grants.store_dir()
    with _sending_lock:
        asked = _sending.get(key)
        _sending[key] = [MAX_SEND_PER_CALL, asked[1] + 1 if asked else 1]
    if asked:
        return
    try:
        _start_sender(lambda: _send_waiting(key))
    except RuntimeError:  # no thread can start: this process is ending, and they stay in the store
        with _sending_lock:
            _sending.pop(key, None)


def _send_waiting(key: str) -> None:
    ours = True  # the entry of ``_sending``, until this worker takes it out: then another one may have its own
    try:
        with grants.held(_path(".notices.lock"), "the notices", 0) as mine:  # not when another process sends them now
            while mine and not _closing.is_set():
                with _sending_lock:
                    left, asked = _sending[key]
                    if left <= 0:
                        del _sending[key]
                        ours = False
                        return
                    _sending[key][0] = left - 1
                if not _notices_on():  # turned off since: nothing more goes out
                    _change_waiting(lambda waiting: waiting.clear())
                    return
                event = _next_to_send(key)
                if event is None:
                    with _sending_lock:
                        if _sending[key][1] == asked:  # else one came while this looked
                            del _sending[key]
                            ours = False
                            return
                    continue
                said = _send(event)
                if _closing.is_set() and not (isinstance(said, dict) and said.get("sent")):
                    return  # cut short by the end of the process: it stays
                _sent_away(event, key)
    except Exception:
        logger.warning("foreman: cannot send the notices that wait", exc_info=True)
    finally:
        if ours:
            with _sending_lock:
                _sending.pop(key, None)


MAX_TRIES = 2  # processes that may end while they send one notice, before it goes behind the others for its last try
_tried: dict = {}  # the state's folder -> the notices this process has sent, or tried to: once each at most


def _name_of(event: dict) -> str:
    return json.dumps({k: v for k, v in event.items() if k not in ("tries", "last")}, sort_keys=True, default=str)


def _change_waiting(change: Callable[[list], Any]) -> Any:
    """``change`` applied to the notices that wait, and saved; None, and nothing written, without the store's lock."""
    with _alone() as mine:
        if not mine or not _meta_usable():
            return None
        meta = _load_meta()
        out = change(meta["pending_notifications"])
        _write(META_FILE, meta)
        return out


def _next_to_send(key: str) -> Optional[dict]:
    """The first notice this process has not tried, with the try noted in the store before it is made: a process that dies
    sending it has counted. After ``MAX_TRIES`` it goes to the back, for one more, and then it is dropped."""
    tried = _tried.setdefault(key, set())

    def pick(waiting: list) -> Optional[dict]:
        waiting[:] = [e for e in waiting if _name_of(e) not in tried]  # one that could not be taken out when it was sent
        for event in list(waiting):
            tries = event.get("tries") if type(event.get("tries")) is int else 0
            if event.get("last"):
                if tries > MAX_TRIES:
                    waiting.remove(event)
                    logger.warning("foreman: a notice about %s was dropped: %d processes ended while they sent it", _label(event), tries)
                    continue
            elif tries >= MAX_TRIES:
                waiting.remove(event)
                waiting.append(dict(event, last=True))
                continue
            event["tries"] = tries + 1
            return event
        later = next((e for e in waiting if e.get("last") and e.get("tries") == MAX_TRIES), None)
        if later is not None:
            later["tries"] = MAX_TRIES + 1
        return later
    event = _change_waiting(pick)
    if event is not None:
        tried.add(_name_of(event))
        event = {k: v for k, v in event.items() if k not in ("tries", "last")}
    return event


def _sent_away(event: dict, key: str) -> None:
    """Out of the store. Without its lock it stays there, and ``_tried`` keeps this process from sending it again."""
    name = _name_of(event)

    def out(waiting: list) -> bool:
        waiting[:] = [e for e in waiting if _name_of(e) != name]
        return True
    if _change_waiting(out):
        _tried[key].discard(name)  # a later one that says the same is another notice


@atexit.register
def _before_the_end() -> None:
    end = time.monotonic() + EXIT_SECONDS
    for worker in list(_workers):
        worker.join(max(0.0, end - time.monotonic()))
    _closing.set()


def state() -> tuple:
    """(the whole state in the contract's shape, None); or (an empty one, why) when the file is there and cannot be
    used: "unreadable", or "unsupported" (another version's). A question that ended is not shown as open."""
    with _lock:
        data, problem, _was = _load()
    for item in data["items"]:
        if _question_over(item):
            _close_question(item)
    return data, problem


def snapshot() -> dict:
    """The whole state, in the contract's shape (``state`` also says whether it could be read)."""
    return {k: v for k, v in state()[0].items() if k != "follow"}


@contextlib.contextmanager
def _alone():
    """The only writer, among the processes and the threads; gives False when another one kept the lock too long. The
    threads' own lock comes second: nobody that only reads waits for another process."""
    left, began = _WAIT_LEFT.get(), time.monotonic()
    with grants.held(_path(PIPELINE_FILE) + ".lock", "the pipeline", left[0] if left else None) as mine:
        if left:
            left[0] = max(0.0, left[0] - (time.monotonic() - began))
        with _lock:
            yield mine


def _mutate(fn: Callable[[dict, dict], Any]) -> Any:
    """Apply ``fn(data, meta)`` under the lock and save both files; have the notifications it queued sent, without waiting.
    One writer at a time, among the processes too: without the lock it could erase what another one just wrote. When the
    lock does not come, or a state that is there cannot be read, nothing is written and the answer is None. Never raises: the pipeline is a record, and a failure to keep it must not
    break a hook or a command."""
    try:
        with _alone() as mine:
            if not mine:
                logger.warning("foreman: the pipeline is busy: nothing is recorded")
                return None
            data, problem, was = _load()
            if problem or not _meta_usable():
                logger.warning("foreman: the pipeline's files cannot be read (%s): nothing is recorded, and they are left "
                               "as they are", problem or META_FILE)
                return None
            meta = _load_meta()
            for item in data["items"]:
                if _question_over(item):
                    _close_question(item)
                    _event(item, "The merge question is no longer open; nobody answered it", now_iso())
            meta["_outbox"] = []
            result = fn(data, meta)
            outbox = [e for e in meta.pop("_outbox")  # a repository for trials tells nothing
                      if inbox.followed_as(data["follow"], e.get("repo"), e.get("root")) != inbox.TRIALS]
            # They wait in the store, and are sent apart from this (each event was de-duplicated when queued); from inside a
            # hook, not until the next command.
            meta["pending_notifications"].extend(outbox)
            if not in_hook() and not _notices_on():
                meta["pending_notifications"] = []
            waiting = bool(meta["pending_notifications"]) and not in_hook()
            _prune(data, meta)
            _write(PIPELINE_FILE, _whole_file(data, was))
            _write(META_FILE, meta)
    except Exception:
        logger.warning("foreman: cannot update the pipeline", exc_info=True)
        return None
    _panel_changed()
    if waiting:
        _send_apart()
    return result


def _panel_changed() -> None:
    """Tell an open Desktop panel that ``pipeline.json`` changed (it polls anyway). Never raises."""
    try:
        from . import panel_api
        panel_api.notify_changed()
    except Exception:
        logger.debug("foreman: cannot tell the panel", exc_info=True)


def _send(event: dict) -> Any:
    """What the notifier answered (``notify.send``: whether it was sent); None when it failed."""
    sender = NOTIFIER
    if sender is None:
        try:
            from . import notify  # written by another slice; may not exist
            sender = getattr(notify, "send", None)
        except Exception:
            sender = None
    if not callable(sender):
        return None
    try:
        return sender(event)
    except Exception:
        logger.warning("foreman: the notifier failed", exc_info=True)
        return None


# ─── Items ───────────────────────────────────────────────────────────────────

class Ref:
    """Which change: a pull request or a branch of a repository. ``fork``: the pull request comes from a fork, whose
    branch is not this clone's whatever its name. ``over``: GitHub says it is merged or closed."""

    def __init__(self, slug: str, root: str, kind: str = "branch", number: Optional[int] = None,
                 branch: str = "", title: str = "", url: Optional[str] = None, head: Optional[str] = None,
                 fork: bool = False, over: bool = False):
        self.slug, self.root, self.kind, self.number = slug or "local/unknown", root or "", kind, number
        self.branch, self.title, self.url, self.head = branch or "", title or "", url, head or None
        self.fork, self.over = bool(fork), bool(over)

    @property
    def id(self) -> str:
        if self.kind == "pr":
            return "%s#pr:%d" % (self.slug, self.number)
        return "%s#branch:%s" % (self.slug, self.branch)


def item_id(slug: str, kind: str, ref) -> str:
    return "%s#pr:%s" % (slug, ref) if kind == "pr" else "%s#branch:%s" % (slug, ref)


def _stages(at: str) -> list:
    return [{"name": "gate", "status": "pending", "detail": "", "at": at},
            {"name": "review", "status": "pending", "detail": "", "model": None, "at": at},
            {"name": "owner", "status": "pending", "detail": "", "at": at},
            {"name": "merge", "status": "pending", "detail": "", "at": at}]


def _new_item(ref: Ref, at: str) -> dict:
    return {"id": ref.id, "repo": ref.slug, "root": ref.root,
            "target": {"kind": ref.kind, "number": ref.number if ref.kind == "pr" else None, "branch": ref.branch,
                       "title": ref.title, "url": ref.url if ref.kind == "pr" else None},
            "head": ref.head, "stage": "gate", "stages": _stages(at), "bounces": 0, "max_bounces": max_bounces(),
            "updated": at, "events": []}


def stage_of(item: dict, name: str) -> dict:
    for s in item["stages"]:
        if isinstance(s, dict) and s.get("name") == name:
            return s
    s = {"name": name, "status": "pending", "detail": "", "at": item.get("updated") or now_iso()}
    if name == "review":
        s["model"] = None
    item["stages"].append(s)
    return s


def _over(item: dict) -> bool:
    """Finished: merged, closed on GitHub, or a branch that was rejected. A pull request rejected without closing it is
    not: the agent goes on with it."""
    state = inbox._dict(item.get("github")).get("state")
    is_pr, stage = item["target"].get("kind") == "pr", item.get("stage")
    if stage == "merged" or (is_pr and state in ("MERGED", "CLOSED")):
        return True
    if stage != "rejected" or state == "OPEN":
        return False
    return not is_pr or any(isinstance(e, dict) and str(e.get("text")).startswith("Rejected and closed")
                            for e in item["events"])


def _same_repo(one: Any, other: Any) -> bool:
    """GitHub's names do not tell capitals apart, and a clone's remote may be typed either way."""
    one, other = str(one or ""), str(other or "")
    return one == other or (one.lower() == other.lower() and not one.startswith("local/"))


def _pr_card(data: dict, slug: str, number: Any) -> Optional[dict]:
    return next((i for i in data["items"] if i["target"].get("kind") == "pr" and i["target"].get("number") == number
                 and _same_repo(i.get("repo"), slug)), None)


def _branch_card(data: dict, slug: str, branch: str) -> Optional[dict]:
    return next((i for i in data["items"] if i["target"].get("kind") == "branch" and i["target"].get("branch") == branch
                 and _same_repo(i.get("repo"), slug)), None)


def _prs_of(data: dict, slug: str, branch: str) -> list:
    """The cards of the pull requests of this clone's ``branch``, the newest first; never a fork's."""
    return [i for i in reversed(data["items"]) if branch and i["target"].get("kind") == "pr" and not i.get("fork")
            and i["target"].get("branch") == branch and _same_repo(i.get("repo"), slug)]


def _moved_on(own: dict, head: Any) -> bool:
    """A branch's card with other commits than the finished pull request's ``head``."""
    return bool(own.get("head") and head and own["head"] != head)


def _find(data: dict, ref: Ref) -> Optional[dict]:
    """The item for ``ref``, unchanged. A branch with a pull request under way is that pull request's item; a pull
    request without one is its branch's active item (``join`` makes them one)."""
    if ref.kind == "pr":
        found = _pr_card(data, ref.slug, ref.number)
        if found is not None or ref.fork or not ref.branch:
            return found
        own = _branch_card(data, ref.slug, ref.branch)
        return None if own is None or _over(own) or (ref.over and _moved_on(own, ref.head)) else own
    own = _branch_card(data, ref.slug, ref.branch)
    if own is not None and not _over(own):
        return own
    return next((i for i in _prs_of(data, ref.slug, ref.branch) if not _over(i)), own)


def join(data: dict, repo: str, branch: str, number: int, meta: Optional[dict] = None,
         finished_head: Optional[str] = None) -> Optional[dict]:
    """One change, one card: the card of pull request ``number``, with what its branch's card had, whichever came
    first; None when neither is there. For a caller inside ``_mutate``, which gives its ``meta`` too. Never call it for
    a fork's pull request. ``finished_head``: the head of one that GitHub says is merged or closed; a branch with other
    commits since is another change, and stays its own card. Two pull requests of one branch stay two."""
    pr, own = _pr_card(data, repo, number), _branch_card(data, repo, branch)
    if pr is not None and pr.get("fork"):
        return pr
    if own is not None and (_over(own) or _moved_on(own, finished_head or (
            inbox.head_of(pr) if pr is not None and _over(pr) else None))):
        own = None
    if own is None:
        if pr is not None and branch and not pr["target"].get("branch"):
            _name_branch(pr, branch, meta)
        return pr
    if pr is None:
        was, own["id"] = own["id"], item_id(own["repo"], "pr", number)
        own["target"].update(kind="pr", number=number, url=None)
        own.pop("gone", None)
        own.pop("left", None)
        _rekey(meta, was, own["id"])
        return own
    if not pr["target"].get("branch"):
        _name_branch(pr, branch, meta)
    _absorb(pr, own, _bounces(pr, own, meta))
    _rekey(meta, own["id"], pr["id"])
    data["items"][:] = [i for i in data["items"] if i is not own]
    return pr


def _name_branch(item: dict, branch: str, meta: Optional[dict]) -> None:
    was = _budget_key(item)
    item["target"]["branch"] = branch
    calls = (meta or {}).get("model_calls", {})
    if was in calls:  # the review budget goes by the branch
        calls[_budget_key(item)] = calls.get(_budget_key(item), 0) + calls.pop(was)


def _rekey(meta: Optional[dict], was: str, now: str) -> None:
    """The reviews already counted as a bounce, and the last one, go with the card."""
    if meta is None or was == now:
        return
    counted = meta["counted"].pop(was, [])
    if counted:
        kept = meta["counted"].setdefault(now, [])
        kept[:0] = [k for k in counted if k not in kept]
    last = meta["last_review"].pop(was, None)
    if last is not None:
        meta["last_review"].setdefault(now, last)


def _bounces(pr: dict, own: dict, meta: Optional[dict]) -> int:
    """The bounces of both cards: each reviewed diff once, and never fewer than either had. Of the diffs counted under a
    card's name, those of this round: as many of the last ones as the card has bounces."""
    counts = [max(0, int(i.get("bounces") or 0)) for i in (pr, own)]
    diffs = {k for i, n in zip((pr, own), counts) if n for k in (meta or {}).get("counted", {}).get(i["id"], [])[-n:]}
    most = max(int(pr.get("max_bounces") or 0), int(own.get("max_bounces") or 0))
    return max(counts + [min(len(diffs), most)])


def _absorb(pr: dict, own: dict, bounces: int) -> None:
    """``own``, the branch's card, into its pull request's."""
    pr["events"] = sorted(pr["events"] + own["events"],
                          key=lambda e: str(e.get("at") or "") if isinstance(e, dict) else "")[-MAX_EVENTS:]
    pr["bounces"] = bounces
    newer = str(own.get("updated") or "") > str(pr.get("updated") or "")
    if own.get("head") and pr.get("head") in (None, "", own["head"]):  # the same commit: the last word on each stage
        for name in ("gate", "review"):
            mine, its = stage_of(pr, name), stage_of(own, name)
            if its.get("status") != "pending" and (mine.get("status") == "pending"
                                                   or str(its.get("at") or "") > str(mine.get("at") or "")):
                mine.update(its)
        if pr.get("stage") not in DONE + ("awaiting_owner",) and (newer or not pr.get("head")):
            pr["stage"] = own.get("stage")
        pr["head"] = own["head"]
    scans = [i["evidence"] for i in (pr, own) if isinstance(i.get("evidence"), dict)]
    if scans:
        pr["evidence"] = max(scans, key=lambda e: (e.get("head") == inbox.head_of(pr), inbox._number(e.get("at")) or 0))
    if isinstance(own.get("stuck"), dict) and not pr.get("stuck") and not _over(pr):
        pr["stuck"] = dict(own["stuck"], head=inbox.head_of(pr) or None, local=own["stuck"].get("head"))
    for key, value in own.items():  # what another version keeps on a card
        if key not in ("gone", "left", "question", "stuck"):
            pr.setdefault(key, value)
    if newer:
        pr["updated"] = own["updated"]


def _ensure(data: dict, ref: Ref, at: str, meta: Optional[dict] = None) -> dict:
    """The item for ``ref``, made when there is none, as it is at ``ref``'s head. Something is recorded there: a repository the
    person had stopped following is followed again, with this change; the others it had come back when GitHub says that they are open."""
    if inbox.followed_as(data.get("follow"), ref.slug, ref.root) == inbox.LEFT:
        del data["follow"][inbox.repo_key(ref.slug, ref.root)]
    if ref.kind == "pr" and ref.branch and not ref.fork:
        item = join(data, ref.slug, ref.branch, ref.number, meta, ref.head if ref.over else None)
    else:
        item = _find(data, ref)
        pr = None if ref.kind == "pr" else next((i for i in _prs_of(data, ref.slug, ref.branch) if not _over(i)), None)
        if pr is not None:
            item = join(data, ref.slug, ref.branch, pr["target"].get("number"), meta)
    if item is not None and ref.kind == "branch" and item["target"].get("kind") == "pr":
        # the local branch of an open pull request: its HEAD is not the pull request's head on GitHub
        stuck = item.get("stuck")
        if ref.head and isinstance(stuck, dict) and stuck.get("local") not in (None, ref.head):
            del item["stuck"]
        ref = Ref(ref.slug, ref.root, "branch", branch=ref.branch, title=ref.title)
    moved = item is not None and bool(ref.head and item.get("head") and ref.head != item["head"])
    if item is None:
        item = _new_item(ref, at)
        data["items"].append(item)
    elif item.get("stage") in DONE and moved and not ref.over:
        # a finished change whose branch moved on: a new round on the same line
        fresh = _new_item(ref, at)
        fresh["events"] = item["events"]
        for key, value in item.items():  # what is told by its own commit, or by GitHub, still holds
            if key not in ("stuck", "question", "gone", "left"):
                fresh.setdefault(key, value)
        item.clear()
        item.update(fresh)
    elif moved and item.get("stage") not in DONE:
        # new commits: what was checked, reviewed and approved was another head
        for s in (stage_of(item, name) for name in ("gate", "review", "owner", "merge")):
            if s.get("status") != "pending" or s.get("detail"):
                s.update(status="pending", detail="", at=at)
        item["stage"] = "gate"
        item.pop("stuck", None)
        item.pop("question", None)
    t = item["target"]
    if ref.title:
        t["title"] = ref.title
    if ref.kind == "pr" and ref.url:
        t["url"] = ref.url
    if ref.branch and not t.get("branch"):
        _name_branch(item, ref.branch, meta)
    if ref.root:
        item["root"] = ref.root
    if ref.head:
        item["head"] = ref.head
    if ref.kind == "pr" and ref.fork:
        item["fork"] = True
    item.pop("gone", None)
    item.pop("left", None)
    if moved:
        _gate_says(item, at)
    item["max_bounces"] = max_bounces()
    item["updated"] = at
    return item


# ─── The merge question ──────────────────────────────────────────────────────

def _question_over(item: dict) -> bool:
    """A question that nobody can answer any more: its time passed, or the process that held it is gone. One written
    by a version that did not say when it ends is left as it is: no view trusts the stage for it (``inbox.py``)."""
    question = item.get("question")
    if item.get("stage") != "awaiting_owner" or not isinstance(question, dict):
        return False
    until = inbox._number(question.get("until"))
    return until is None or until <= CLOCK() or _gone(question.get("pid"))


def _gone(pid: Any) -> bool:
    """The process is known to have ended. Not asked on Windows, where the question's time ends it."""
    if type(pid) is not int or pid <= 0 or pid == os.getpid() or os.name != "posix":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _close_question(item: dict) -> None:
    question = inbox._dict(item.pop("question", None))
    if item.get("stage") == "awaiting_owner":
        back = question.get("back")
        item["stage"] = back if back in ("gate", "review", "bounced", "ready") else _stage_given(item)


def _stage_given(item: dict) -> str:
    """The stage a change's gate and review give it."""
    if stage_of(item, "gate").get("status") != "pass":
        return "gate"
    return "ready" if stage_of(item, "review").get("status") in ("pass", "notes") else "review"


# ─── What the person says of a whole repository ──────────────────────────────

def set_trials(slug: str, root: str, on: bool) -> Optional[bool]:
    """This repository is for trials, or no longer is: whether that changed anything, None when it could not be saved."""
    at = _same_path(root)

    def apply(data, meta):
        # One with no remote goes by its folder, which its cards may have written in another way (a symbolic link).
        roots = {root} | {str(i.get("root") or "") for i in data["items"] if i.get("repo") == slug and _same_path(str(i.get("root") or "")) == at}
        keys = {inbox.repo_key(slug, r) for r in roots}
        was = any(inbox._dict(data["follow"].get(k)).get("as") == inbox.TRIALS for k in keys)
        if on:
            data["follow"].update({k: {"as": inbox.TRIALS, "at": CLOCK(), "repo": slug, "root": root} for k in keys})
            oldest = sorted(data["follow"], key=lambda k: inbox._number(inbox._dict(data["follow"][k]).get("at")) or 0)
            for old in oldest[:max(0, len(oldest) - MAX_FOLLOW)]:
                del data["follow"][old]
        elif was:
            data["follow"] = {k: v for k, v in data["follow"].items() if k not in keys}
        return was != on
    return _mutate(apply)


def trials() -> list:
    """The repositories for trials, by the name to show."""
    marked = [dict(v, repo=str(v.get("repo") or k)) for k, v in state()[0]["follow"].items()
              if isinstance(v, dict) and v.get("as") == inbox.TRIALS]
    return sorted({"%s (%s)" % (v["repo"], v.get("root")) if v["repo"].startswith("local/") else v["repo"] for v in marked})


def stop_following(name: str) -> Any:
    """The person leaves a repository that GitHub does not find: how many changes went to the history, None when it could not be
    saved, or why not. Only such a one: what GitHub does answer for is never put away whole."""
    def apply(data, meta):
        key = inbox.repo_key(name)
        known = [k for k in meta["repos"] if k.lower() == key]
        if not any(meta["repos"][k].get("missing") for k in known):
            return "%s is not a repository that GitHub fails to find, so Foreman goes on following it" % _one_line(name, 120)
        now, count = CLOCK(), 0
        for item in data["items"]:
            if inbox.repo_key(item.get("repo")) == key and inbox.place(item, now)[0] != inbox.HISTORY:
                item["left"] = True
                item.pop("question", None)
                _event(item, "You stopped following its repository", now_iso())
                count += 1
        for k in known:
            del meta["repos"][k]
        data["follow"][key] = {"as": inbox.LEFT, "at": now, "repo": known[0]}
        return count
    return _mutate(apply)


# ─── Evidence: a scan of the whole change ────────────────────────────────────

def _put_evidence(item: dict, at: str, head: str, base: str, status: str, detail: str = "",
                  until: Optional[float] = None) -> None:
    item["evidence"] = scan_result(head, base, status, detail, until)
    _gate_says(item, at)


def scan_result(head: str, base: str, status: str, detail: str = "", until: Optional[float] = None) -> dict:
    """A card's ``evidence``. A look at GitHub writes it alone: only what Foreman did moves the line."""
    return {"head": head, "base": base or "", "status": status, "detail": _one_line(detail, 200), "until": until, "at": CLOCK()}


def _gate_says(item: dict, at: str) -> None:
    """The gate's stage as the scan of the whole change at this very head left it: what it did not pass is not passed,
    and where nothing else was recorded its pass counts."""
    ev, gate = inbox._dict(item.get("evidence")), stage_of(item, "gate")
    if not item.get("head") or ev.get("head") != item["head"] or ev.get("status") not in ("pass", "fail", "pending") \
            or item.get("stage") in DONE:
        return
    if ev["status"] != "pass":
        gate.update(status=ev["status"], detail=_one_line(ev.get("detail"), 200), at=at)
        item["stage"] = "gate"
        item.pop("question", None)
    elif gate.get("status") == "pending" and not gate.get("detail"):
        gate.update(status="pass", detail=_one_line(ev.get("detail"), 200), at=at)
        if item.get("stage") == "gate":
            item["stage"] = "review"


def record_evidence(ref: Ref, head: str, base: str, status: str, detail: str, until: Optional[float] = None) -> bool:
    """What a scan of the whole change found, from where it leaves ``base`` (a branch's name, without its remote) to
    ``head``, the commit that was read. Never of a part of it, nor of uncommitted changes. ``until``: when the first of
    the exceptions it relies on ends. On the card ``ref`` has, a branch's on its pull request's; it makes none."""
    if status not in ("pass", "fail", "pending") or not head:
        return False

    def apply(data, meta):
        item = _find(data, ref)
        if item is None:
            return False
        _put_evidence(item, now_iso(), head, base, status, detail, until)
        return True
    return bool(_mutate(apply))


def _event(item: dict, text: str, at: str) -> None:
    item["events"].append({"at": at, "text": _one_line(text, 300)})
    del item["events"][:-MAX_EVENTS]


def _one_line(text: str, limit: int) -> str:
    return detector.one_line(text or "", limit)


def _label(item: dict) -> str:
    t = item["target"]
    return "PR #%s" % t.get("number") if t.get("kind") == "pr" else "branch %s" % t.get("branch")


def _actions(item: dict, kind: str) -> list:
    t = item["target"]
    if t.get("kind") == "pr":
        n = t.get("number")
        if kind == "ready":
            return [{"label": "Merge", "command": "/foreman merge %s --yes" % n},
                    {"label": "Reject", "command": "/foreman reject %s" % n}]
        if kind == "needs_owner":
            return [{"label": "Details", "command": "/foreman pipeline %s" % n},
                    {"label": "Reject", "command": "/foreman reject %s" % n}]
        return []
    if kind in ("ready", "needs_owner"):
        return [{"label": "Details", "command": "/foreman pipeline %s" % t.get("branch")}]
    return []


def _queue(meta: dict, item: dict, kind: str, summary: str, notes: bool = False) -> None:
    """Queue one notification of ``kind`` for this item and head, at most once. A "ready" with review notes offers
    the merge without ``--yes``, so the notes are in the question a person answers."""
    key = "%s|%s|%s" % (kind, item["id"], item.get("head") or "")
    if key in meta["notified"]:
        return
    meta["notified"].append(key)
    actions = _actions(item, kind)
    if notes:
        actions = [dict(a, command=a["command"].replace(" --yes", "")) for a in actions]
    meta["_outbox"].append({"kind": kind, "id": item["id"], "repo": item.get("repo"), "root": item.get("root"),
                            "target": dict(item["target"]), "head": item.get("head"),
                            "summary": _one_line(summary, 200), "actions": actions})


# ─── Recording ───────────────────────────────────────────────────────────────

def _is_trunk(ref: Ref) -> bool:
    """The repository's base branch, or a detached HEAD: with nothing wrong there, there is no change to follow."""
    if ref.branch in ("main", "master", "HEAD"):
        return True
    heads = detector.Repo(ref.root, budget=3).try_git("for-each-ref", "--format=%(symref)", "refs/remotes/*/HEAD") \
        if ref.root and os.path.isdir(ref.root) else None
    return any(name.split("/", 3)[-1] == ref.branch for name in (heads or "").splitlines())


def _nothing_new(data: dict, ref: Ref) -> bool:
    """The branch of a finished pull request, with no commit that was not in it."""
    heads = [h for i in _prs_of(data, ref.slug, ref.branch) if _over(i)
             for h in (inbox.head_of(i), i.get("head")) if h]
    if not heads or not ref.head:
        return False
    if ref.head in heads:
        return True
    repo = detector.Repo(ref.root, budget=3) if ref.root and os.path.isdir(ref.root) else None
    return repo is not None and any(repo.try_git("merge-base", "--is-ancestor", ref.head, h) is not None for h in heads)


def _no_change(ref: Ref, status: str) -> bool:
    """Nothing to make a card of. Asked before the store's lock: git may answer it."""
    if ref.kind != "branch":
        return False
    data = snapshot()
    return _find(data, ref) is None and ((status == "pass" and _is_trunk(ref)) or _nothing_new(data, ref))


def record_gate(ref: Ref, status: str, detail: str = "", event: str = "", evidence: Optional[dict] = None) -> None:
    """The deterministic gate's verdict: pass, fail or pending (INCOMPLETE, or marked findings waiting).
    ``evidence``: what ``record_evidence`` takes, when that verdict is of the whole change; without it, a pass is of a
    part, and does not undo what the whole change at the same head did not pass."""
    if status not in STATUSES["gate"] or _no_change(ref, status):
        return

    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        if evidence:
            _put_evidence(item, at, **evidence)
        s, whole = stage_of(item, "gate"), inbox._dict(item.get("evidence"))
        last = item["events"][-1].get("text") if item["events"] else None
        if status == "pass" and whole.get("status") in ("fail", "pending") and whole.get("head") == (ref.head or item.get("head")):
            if event and last != _one_line(event, 300):
                _event(item, event, at)
            return
        same = s.get("status") == status and s.get("detail") == _one_line(detail, 200)
        s.update(status=status, detail=_one_line(detail, 200), at=at)
        if item["stage"] not in DONE:
            if status != "pass":
                item["stage"] = "gate"
            elif item["stage"] == "gate":
                item["stage"] = "review"
        if event and not (same and (status == "pass" or last == _one_line(event, 300))):  # no repeated lines
            _event(item, event, at)
    _mutate(apply)


def unquoted_concerns(record: dict) -> str:
    """Why a review with no finding is not a clean pass although every quote it gave was checked: the model's own
    verdict was not PASS and it named nothing. "" for any other review."""
    said = str(record.get("model_verdict") or "").strip().upper()
    if record.get("error") or record.get("findings") or said not in ("CONCERNS", "BLOCK"):
        return ""
    return "the model answered %s and gave nothing that could be checked" % said


def review_status(record: dict) -> tuple:
    """(status, detail, model) of a stored review record."""
    verdict = record.get("verdict")
    counts = {}
    for f in record.get("findings") or []:
        if isinstance(f, dict):
            counts[f.get("severity")] = counts.get(f.get("severity"), 0) + 1
    parts = ["%d %s" % (counts[k], k.lower()) for k in ("BLOCKING", "HIGH", "MEDIUM") if counts.get(k)]
    if record.get("dropped_unverified"):
        parts.append("%d unverified" % record["dropped_unverified"])
    if unquoted_concerns(record):
        parts.append(unquoted_concerns(record))
    cov = record.get("coverage") or {}
    if cov and not cov.get("complete", True):
        parts.append("partial")
    m = record.get("model") or {}
    model = "/".join(p for p in (m.get("provider"), m.get("model")) if p) or None
    if verdict == "NOTHING TO REVIEW" or (record.get("error") or "").startswith("nothing to review"):
        return "skipped", "nothing to review", model
    if verdict == "COULD NOT RUN" or record.get("error"):
        return "error", "could not run: %s" % (record.get("error") or "?"), model
    if counts.get("BLOCKING") or counts.get("HIGH"):
        return "fail", ", ".join(parts), model
    if verdict not in ("PASS", "PASS WITH NOTES"):  # the deterministic gate blocks; the review waits on it
        return "pending", ", ".join(["the gate blocks"] + parts), model
    gate_word = str((record.get("deterministic") or {}).get("verdict") or "")
    if gate_word in ("INCOMPLETE", "NEEDS YOUR OK"):  # the model found nothing, but the gate is not CLEAN
        return "pending", ", ".join(["the gate is %s" % gate_word] + parts), model
    if parts:
        return "notes", ", ".join(parts), model
    return "pass", "no findings", model


def blocking_findings(record: dict) -> list:
    """The verified BLOCKING and HIGH findings of a review record: what the agent must fix."""
    return [f for f in record.get("findings") or [] if isinstance(f, dict) and f.get("severity") in ("BLOCKING", "HIGH")]


def record_review(ref: Ref, record: dict, then: str = "ready", bounce: bool = False) -> dict:
    """A review result. ``then``: "ready", and a passing review says so to the person; or "awaiting_owner" inside a
    merge, where the question that follows (``record_waiting``) is what tells them.
    ``bounce`` counts a failing review as one bounce back to the agent (the finish loop), once per reviewed diff.
    Returns {"bounces", "max_bounces", "limit"} after the update."""
    status, detail, model = review_status(record)
    key = str(record.get("cache_key") or "")

    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        s = stage_of(item, "review")
        s.update(status=status, detail=_one_line(detail, 200), model=model, at=at)
        # The same stored review recorded again for this head (the review tool, then the finish loop reading it
        # back; a turn that ended without changing the diff) adds no event: the line already says it. A review
        # that could not run is always recorded (each try is news), and so is a bounce counted now. A person's
        # `--fresh` is another review of the same diff: its own time tells it apart.
        seen = "%s|%s|%s|%s" % (key, status, item.get("head") or "", record.get("time") or "")
        again = bool(key) and status in ("pass", "notes", "fail") and meta["last_review"].get(item["id"]) == seen
        meta["last_review"][item["id"]] = seen
        counted_now = []

        def event(text):
            if not again or counted_now:
                _event(item, text, at)
        limit = False
        if item["stage"] not in DONE:
            # a passing gate, or one never recorded here (the review's own gate verdict, CLEAN, then decides): a
            # recorded "pending" is INCOMPLETE or NEEDS YOUR OK, never a step to ready
            gate = stage_of(item, "gate")
            if gate.get("status") == "pending" and not gate.get("detail") and status in ("pass", "notes") \
                    and inbox._dict(record.get("deterministic")).get("verdict") == "CLEAN":
                gate.update(status="pass", detail="CLEAN", at=at)
            gate_ok = gate.get("status") == "pass" or (gate.get("status") == "pending" and not gate.get("detail"))
            if status == "fail":
                counted = meta["counted"].setdefault(item["id"], [])
                if bounce and key not in counted:
                    counted.append(key)
                    counted_now.append(key)
                    item["bounces"] = int(item.get("bounces") or 0) + 1
                # "bounced" means the finish loop sent the change back to the agent; a review that fails anywhere
                # else (a merge, a review a person asked for) leaves it at the review, which reads "Review failed"
                item["stage"] = "bounced" if bounce and int(item.get("bounces") or 0) > 0 else "review"
                limit = bounce and item["bounces"] >= item["max_bounces"]
                event("Review sent it back (%s)%s" % (detail, ", bounce %d/%d" % (
                    item["bounces"], item["max_bounces"]) if bounce else ""))
                if limit:
                    _give_up(item, ref, "the reviewer still finds problems after %d bounce(s)" % item["bounces"])
                    _queue(meta, item, "needs_owner", "%s: the reviewer still finds problems after %d bounce(s); "
                           "it needs you" % (_label(item), item["bounces"]))
            elif status in ("pass", "notes") and gate_ok:
                # bounces stay: they count every time this change went back (the line shows "bounced 1/3")
                worktree_on_pr = ref.kind == "branch" and item["target"].get("kind") == "pr"
                # a review of the local working tree says nothing about the pull request's head on GitHub
                item["stage"] = "review" if worktree_on_pr else "ready"
                item.pop("question", None)
                item.pop("stuck", None)
                event("Review %s (%s)%s" % ("passed" if status == "pass" else "passed with notes", detail,
                                            " on the local changes" if worktree_on_pr else ""))
                if then == "ready" and not worktree_on_pr:
                    _queue(meta, item, "ready", "%s is ready for you: gate %s, review %s" % (
                        _label(item), stage_of(item, "gate").get("status"), detail), notes=status == "notes")
            else:
                if item["stage"] in ("gate", "bounced", "ready"):
                    item["stage"] = "review" if gate_ok else "gate"
                event("Review: %s" % detail)
        return {"bounces": item["bounces"], "max_bounces": item["max_bounces"], "limit": limit}
    return _mutate(apply) or {"bounces": 0, "max_bounces": max_bounces(), "limit": False}


def _give_up(item: dict, ref: Ref, why: str) -> None:
    """The loop stops sending the change back: it waits for the person, until its commit is another."""
    item["stuck"] = {"head": inbox.head_of(item) or None, "why": _one_line(why, 200), "at": CLOCK()}
    if ref.kind == "branch" and item["target"].get("kind") == "pr" and ref.head:
        item["stuck"]["local"] = ref.head  # what the agent works on, that GitHub does not have yet


def record_waiting(ref: Ref, detail: str = "") -> None:
    """A person is being asked to approve the merge. The question ends with their answer (``record_question_ended``),
    with this process or with its time, whichever comes first."""
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        if item["stage"] in DONE:
            return
        _close_question(item)
        item["question"] = {"until": CLOCK() + QUESTION_SECONDS, "pid": os.getpid(), "back": item["stage"]}
        item["stage"] = "awaiting_owner"
        stage_of(item, "owner").update(status="pending", detail=_one_line(detail, 200), at=at)
        _event(item, "Waiting for your merge decision%s" % (": " + detail if detail else ""), at)
    _mutate(apply)


def record_question_ended(ref: Ref, text: str = "") -> None:
    """The merge question was answered, cancelled or left without an answer: the change is back where its gate and
    review put it. ``ref`` may be of the commit that was asked about: the card keeps the one it has now."""
    def apply(data, meta):
        item = _find(data, ref)
        if item is None:
            return
        at = now_iso()
        _close_question(item)
        if text:
            _event(item, text, at)
        item["updated"] = at
    _mutate(apply)


def record_asked_elsewhere(ref: Ref) -> None:
    """The harness asks the question itself, after this process ends: only its time or an answer ends it."""
    def apply(data, meta):
        item = _find(data, ref)
        if item is not None and isinstance(item.get("question"), dict):
            item["question"]["pid"] = None
    _mutate(apply)


def record_merge_refused(ref: Ref, detail: str, event: str = "") -> None:
    """Foreman or Hermes's approval refused the merge; the change stays where its gate and review put it."""
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        _close_question(item)
        stage_of(item, "merge").update(status="refused", detail=_one_line(detail, 200), at=at)
        _event(item, event or "Merge refused: %s" % detail, at)
    _mutate(apply)


def _finish(item: dict, stage: str, meta: dict) -> None:
    item["stage"] = stage
    item.pop("question", None)
    item.pop("stuck", None)
    meta["model_calls"].pop(_budget_key(item), None)


OVER_THE_BLOCK = "merged over the reviewer's block"


def record_merged(ref: Ref, method: str, over: str = "") -> None:
    """``over``: what the reviewer's block said, when the person merged in spite of it."""
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        stage_of(item, "owner").update(status="approved", at=at, **({"detail": OVER_THE_BLOCK} if over else {}))
        stage_of(item, "merge").update(status="done", detail=method, at=at)
        item.pop("agent_merge", None)  # one that was let through and did not happen
        _finish(item, "merged", meta)
        _event(item, "Merged (%s) after your approval%s" % (method, ", over the reviewer's block: %s" % over if over else ""), at)
        _queue(meta, item, "merged", "%s merged (%s)" % (_label(item), method))
    _mutate(apply)


def record_agent_merge(ref: Ref, method: str, under: str) -> bool:
    """The gate let the agent merge ``ref``'s commit, ``under`` the check that says so. Whether it was merged is GitHub's to say
    (``agent_merged``): this is written before the command runs. True once it is written."""
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        item["agent_merge"] = {"head": ref.head, "method": method, "under": _one_line(under, 200)}
        text = "Foreman let the agent merge %s (%s), under %s" % ((ref.head or "")[:7], method, under)
        if not item["events"] or item["events"][-1].get("text") != _one_line(text, 300):
            _event(item, text, at)
        _queue(meta, item, "agent_merge", text)
        return True
    return _mutate(apply) is True


def agent_merged(item: dict, meta: dict, head: Optional[str], at: str) -> bool:
    """GitHub shows ``item`` as merged: when it is the commit that the agent was allowed to merge, that is written beside it. Not that the
    agent did it: a person may have merged that commit there, with the same account."""
    let = inbox._dict(item.get("agent_merge"))
    if not head or let.get("head") != head:
        item.pop("agent_merge", None)
        return False
    stage_of(item, "owner").update(status="skipped", detail="", at=at)
    stage_of(item, "merge").update(status="done", detail="on GitHub", at=at)
    _finish(item, "merged", meta)
    _event(item, "Merged on GitHub, after Foreman let the agent merge it, under %s" % let.get("under"), at)
    return True


def record_seen_merged(ref: Ref) -> None:
    """GitHub shows as merged a pull request Foreman did not see merge: who approved it there is not known here."""
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        if item["stage"] == "merged" or agent_merged(item, meta, ref.head, at):
            return
        stage_of(item, "owner").update(status="skipped", detail="", at=at)
        stage_of(item, "merge").update(status="done", detail="on GitHub", at=at)
        _finish(item, "merged", meta)
        _event(item, "Merged on GitHub", at)
    _mutate(apply)


def record_rejected(ref: Ref, note: str = "", closed: bool = False) -> None:
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        stage_of(item, "owner").update(status="rejected", detail=_one_line(note, 200), at=at)
        stage_of(item, "merge").update(status="skipped", detail="", at=at)
        _finish(item, "rejected", meta)
        if closed:
            item["github"] = dict(inbox._dict(item.get("github")), state="CLOSED", at=CLOCK())
        _event(item, "Rejected%s%s" % (" and closed" if closed else "", ": " + note if note else ""), at)
        _queue(meta, item, "rejected", "%s rejected%s" % (_label(item), ": " + note if note else ""))
    _mutate(apply)


def record_event(ref: Ref, text: str) -> None:
    def apply(data, meta):
        at = now_iso()
        _event(_ensure(data, ref, at, meta), text, at)
    _mutate(apply)


def record_needs_owner(ref: Ref, summary: str) -> None:
    def apply(data, meta):
        at = now_iso()
        item = _ensure(data, ref, at, meta)
        if item["stage"] in DONE:
            return
        item.pop("question", None)
        _give_up(item, ref, summary)
        if int(item.get("bounces") or 0) > 0:
            item["stage"] = "bounced"
        elif item["stage"] in ("ready", "awaiting_owner"):  # never "bounced 0/3", and never "ready" for unreviewed work
            item["stage"] = "review"
        _event(item, summary, at)
        _queue(meta, item, "needs_owner", "%s: %s" % (_label(item), summary))
    _mutate(apply)


def event_in_repo(root: str, text: str) -> None:
    """An event on every active item of the repository at ``root``: the person allowed an exception there, or did not
    (``/foreman allow``). A scan whose result that may change speaks for nothing any more, in any of its worktrees."""
    def apply(data, meta):
        at = now_iso()
        key = _same_path(root or "")
        here = [i for i in data["items"] if _same_path(i.get("root") or "") == key]
        slugs = {i.get("repo") for i in here if not str(i.get("repo")).startswith("local/")}
        for item in data["items"]:
            if any(item is i for i in here) or item.get("repo") in slugs:
                scan = item.get("evidence")
                if isinstance(scan, dict) and (scan.get("status") != "pass" or scan.get("until") is not None):
                    del item["evidence"]
        for item in here:
            if item.get("stage") not in DONE:
                _event(item, text, at)
    if root:
        _mutate(apply)


# ─── The agent's review budget (auto_review: finish) ─────────────────────────
# Every model call the agent's foreman_review tool makes for a change counts, passing or failing. Only a person
# resets it: a merge, a rejection, or a review they type (/foreman review). Editing files, committing or a passing
# review does not, so the agent cannot buy more calls.

def review_budget() -> int:
    return max_bounces() + 1


def _budget_key(item: dict) -> str:
    """The budget belongs to the change's branch, so it survives the branch item becoming its pull request's. A fork's
    branch is not the clone's: its pull request has its own."""
    branch = "" if item.get("fork") else item["target"].get("branch") or ""
    return "%s#branch:%s" % (item.get("repo"), branch) if branch else item["id"]


def _ref_budget_key(ref: Ref) -> str:
    return "%s#branch:%s" % (ref.slug, ref.branch) if ref.branch and not ref.fork else ref.id


def model_calls(ref: Ref) -> int:
    item = find(ref)
    try:
        with _lock:
            calls = _load_meta()["model_calls"]
    except Exception:
        return 0
    return int(calls.get(_budget_key(item) if item else _ref_budget_key(ref), 0))


def count_model_call(ref: Ref) -> int:
    """The calls of this change with one more; 0 when it could not be counted, and then none is to be made."""
    def apply(data, meta):
        key = _budget_key(_ensure(data, ref, now_iso(), meta))
        meta["model_calls"][key] = meta["model_calls"].get(key, 0) + 1
        return meta["model_calls"][key]
    return _mutate(apply) or 0


def uncount_model_call(ref: Ref) -> None:
    """The call that was counted was not made."""
    def apply(data, meta):
        item = _find(data, ref)
        key = _budget_key(item) if item else _ref_budget_key(ref)
        if meta["model_calls"].get(key, 0) > 0:
            meta["model_calls"][key] -= 1
    _mutate(apply)


def reset_model_calls(ref: Ref) -> None:
    def apply(data, meta):
        item = _find(data, ref)
        meta["model_calls"].pop(_budget_key(item) if item else _ref_budget_key(ref), None)
    _mutate(apply)


def nudge_mark(item: str, key: str) -> bool:
    """Remember that ``item`` was nudged for ``key`` (a turn and a diff); False when it already was."""
    def apply(data, meta):
        if meta["nudged"].get(item) == key:
            return False
        meta["nudged"][item] = key
        return True
    return bool(_mutate(apply))


def nudge_clear(prefix: str) -> None:
    """Forget the nudge marks whose name starts with ``prefix`` (a new turn of a session)."""
    def apply(data, meta):
        meta["nudged"] = {k: v for k, v in meta["nudged"].items() if not k.startswith(prefix)}
    _mutate(apply)


def get(item: str) -> Optional[dict]:
    return next((i for i in snapshot()["items"] if i["id"] == item), None)


def find(ref: Ref) -> Optional[dict]:
    """The item ``ref`` would update (a branch's open pull request included), without creating it."""
    try:
        return _find(snapshot(), ref)
    except Exception:
        return None


# ─── Building a Ref ──────────────────────────────────────────────────────────

def local_ref(root: str, deadline: Optional[float] = None) -> Ref:
    """The current branch of the repository at ``root``."""
    from . import review
    from .detector import Repo
    repo = Repo(root, budget=None if deadline else 10, deadline=deadline)
    head = repo.try_git("rev-parse", "--verify", "-q", "HEAD^{commit}")
    return Ref(review.slug_of(repo), root, "branch", branch=repo.branch(), head=head)


def pr_ref(root: str, v: dict) -> Ref:
    """A pull request from a ``board.pr_verdict`` result."""
    from . import review
    from .detector import Repo
    slug = v.get("name") or review.slug_of(Repo(root, budget=5))
    return Ref(slug, root, "pr", int(v["number"]), branch=v.get("head") or "", title=v.get("title") or "",
               url=v.get("url") or None, head=v.get("head_oid") or None, fork=bool(v.get("fork")),
               over=v.get("state") in ("MERGED", "CLOSED"))


def gate_from_verdict(v: dict) -> tuple:
    """(status, detail) of the gate stage from a verdict dict (status, board or pull request)."""
    from .detector import note_groups
    from .verdicts import BLOCKED, CLEAN, INCOMPLETE, NEEDS_OK
    verdict = v.get("verdict")
    blockers, marked, errors = v.get("blockers") or [], v.get("marked") or [], v.get("errors") or []
    notes = v.get("sarif_notes")
    if notes is None:
        notes = [n for n in v.get("notes") or [] if isinstance(n, dict)]
    tail = "".join("; %d %s note(s)" % (len(group), label) for label, group in note_groups(notes))
    if v.get("error"):
        return "pending", "INCOMPLETE: %s" % v["error"]
    if verdict == BLOCKED:
        rules = ", ".join(dict.fromkeys(d.get("rule", "?") for d in blockers))
        return "fail", "%d blocker(s): %s%s" % (len(blockers), rules, tail)
    if verdict == INCOMPLETE:
        return "pending", "INCOMPLETE: %s%s" % (errors[0] if errors else "could not inspect", tail)
    if verdict == NEEDS_OK:
        return "pending", "NEEDS YOUR OK: %d marked finding(s)%s" % (len(marked), tail)
    if verdict == CLEAN:
        return "pass", "CLEAN%s" % tail
    return "pending", str(verdict or "?")


# ─── Text views ──────────────────────────────────────────────────────────────

_WORDS = {"gate": {"pass": "ok", "fail": "FAIL", "pending": "-", "skipped": "skip"},
          "review": {"pass": "ok", "notes": "notes", "fail": "FAIL", "pending": "-", "skipped": "skip",
                     "error": "could not run"},
          "owner": {"pending": "-", "approved": "ok", "rejected": "REJECTED", "skipped": "skip"},
          "merge": {"pending": "-", "done": "done", "refused": "refused", "skipped": "skip"}}


def _short_detail(detail: str) -> str:
    """``1 blocker(s): test-skipped`` -> ``1 blocker``; ``2 blocking, 1 high, 1 medium`` -> ``2 blocking, 1 high``."""
    head = (detail or "").split(":")[0]
    m = re.match(r"(\d+) blocker\(s\)$", head)
    if m:
        return "%s blocker%s" % (m.group(1), "" if m.group(1) == "1" else "s")
    parts = [p.strip() for p in head.split(",") if re.match(r"\s*\d+ (blocking|high)$", p)]
    return ", ".join(parts)


def shown_stage(item: dict) -> str:
    """The stage as the views name it. A state file written before a merge-time review stopped counting as a bounce
    can hold ``bounced`` with no bounce; that is a failed review, as the Desktop panel shows it."""
    stage = str(item.get("stage") or "?")
    return "review" if stage == "bounced" and not int(item.get("bounces") or 0) else stage


def line(item: dict) -> str:
    """One line: ``gate ok > review FAIL (2 blocking) > bounced 1/3 > owner - > merge -``; the bounce part only when
    the change went back to the agent at least once."""
    parts = []
    for name in ("gate", "review"):
        s = stage_of(item, name)
        word = _WORDS[name].get(s.get("status"), s.get("status") or "?")
        if name == "gate" and s.get("status") == "pending" and str(s.get("detail") or "").startswith(
                ("INCOMPLETE", "NEEDS YOUR OK")):
            word = s["detail"].split(":")[0]
        extra = _short_detail(s.get("detail") or "") if s.get("status") == "fail" else ""
        parts.append("%s %s%s" % (name, word, " (%s)" % extra if extra else ""))
    if int(item.get("bounces") or 0) > 0:
        parts.append("bounced %d/%d" % (int(item.get("bounces") or 0), int(item.get("max_bounces") or 0)))
    owner = stage_of(item, "owner")
    word = "waiting" if item.get("stage") == "awaiting_owner" and owner.get("status") == "pending" else \
        _WORDS["owner"].get(owner.get("status"), "?")
    parts.append("owner %s" % word)
    parts.append("merge %s" % _WORDS["merge"].get(stage_of(item, "merge").get("status"), "?"))
    return _one_line(" > ".join(parts), 400)


def _same_path(path: str) -> str:
    try:
        return os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return os.path.normcase(os.path.normpath(path))


def items_for(slug: str = "", root: str = "") -> list:
    """Items of one repository (by slug or by local root), most recently updated first."""
    key = _same_path(root) if root else ""
    out = [i for i in snapshot()["items"]
           if (slug and i.get("repo") == slug) or (key and _same_path(i.get("root") or "") == key)]
    return sorted(out, key=lambda i: str(i.get("updated") or ""), reverse=True)


def board_lines(slug: str, root: str, width: int = 78, limit: int = 6) -> list:
    """The board's pipeline block: one title line and one stage line per change."""
    items = items_for(slug, root)
    if not items:
        return []
    out = ["Pipeline (%d change%s):" % (len(items), "" if len(items) == 1 else "s")]
    for item in items[:limit]:
        t = item["target"]
        name = "#%s" % t.get("number") if t.get("kind") == "pr" else _one_line(t.get("branch") or "?", 40)
        head = "  %s  %s" % (name, shown_stage(item))
        out.append(head if len(head) <= width else head[:width - 3] + "...")
        text = "    " + line(item)
        out.append(text if len(text) <= width else text[:width - 3] + "...")
    if len(items) > limit:
        out.append("  ... and %d more (`/foreman pipeline`)" % (len(items) - limit))
    return out


def _when(at: str) -> str:
    m = re.match(r"\d{4}-(\d{2}-\d{2})T(\d{2}:\d{2})", at or "")
    return "%s %s" % (m.group(1), m.group(2)) if m else _one_line(at or "?", 11)


def format_item(item: dict, width: int = 78, events: int = 8) -> str:
    import textwrap
    t = item["target"]
    name = "PR #%s" % t.get("number") if t.get("kind") == "pr" else "branch %s" % _one_line(t.get("branch"), 80)
    lines = ["Pipeline: %s %s" % (_one_line(item.get("repo"), 120), name)]
    if t.get("kind") == "pr" and t.get("branch"):
        lines[0] += " (%s)" % _one_line(t["branch"], 80)
    if t.get("title"):
        lines.append("  " + _one_line(t["title"], width - 2))
    lines.append("  stage: %s, head %s, updated %s UTC" % (shown_stage(item), (item.get("head") or "-")[:7],
                                                           _when(item.get("updated"))))
    lines.append("  " + line(item))
    for name_ in ("gate", "review", "owner", "merge"):
        s = stage_of(item, name_)
        detail = _one_line(s.get("detail"), 600)
        if name_ == "review" and s.get("model"):
            detail = (detail + " " if detail else "") + "[%s]" % _one_line(s["model"], 80)
        lines.append(textwrap.fill("%-7s %-8s %s" % (name_, _one_line(s.get("status"), 20), detail), width=width,
                                   initial_indent="  ", subsequent_indent=" " * 19, break_long_words=True))
    lines.append("  bounces %d of %d" % (int(item.get("bounces") or 0), int(item.get("max_bounces") or 0)))
    evs = item.get("events") or []
    if evs:
        lines.append("Last events:")
        for e in evs[-events:]:
            lines.append(textwrap.fill(_one_line(e.get("text"), 300), width=width, initial_indent="  %s  " % _when(
                e.get("at")), subsequent_indent=" " * 15, break_long_words=True))
    if t.get("kind") == "pr" and item.get("stage") not in DONE:
        lines.append("Next: `/foreman merge %s` or `/foreman reject %s [note]`." % (t.get("number"), t.get("number")))
    return "\n".join(lines)


def diff_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
