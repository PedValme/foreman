"""The Desktop panel's reader: Foreman's pipeline snapshot (``pipeline.json``), read-only.

The agent half keeps ``pipeline.json`` in Foreman's data directory (``<hermes home>/plugin-data/foreman/``): one item
per change (a pull request or a branch) and where it stands on the line gate -> review -> owner -> merge. This module
only reads it. ``dashboard/plugin_api.py`` serves :func:`read_snapshot` at ``GET /api/plugins/foreman/pipeline``, the
route the Desktop half (``desktop/plugin.js``) reaches through ``ctx.rest``.

Everything in the file is treated as untrusted text: titles, branch names, paths and event lines come from pull
requests and from the agent. The reader never interprets them; it keeps the documented fields, drops what does not
fit the shape, caps every string and strips control and bidirectional-override characters. A missing, unreadable,
oversized or malformed file reads as "no items", with ``problem`` saying why, and never raises.

Whose turn each change is, and how many things wait for the person, is worked out by ``inbox.py`` from what is stored
(:func:`gather`, :func:`count_up`): every surface, in this process or in Hermes's, counts with these two.

Standard library only, and no imports from the rest of the package: ``dashboard/plugin_api.py`` loads this file on
its own, by path, and this file loads ``inbox.py`` the same way.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import time
from typing import Any, Callable, Optional

PIPELINE_FILE = "pipeline.json"
META_FILE = "pipeline-meta.json"  # pipeline.py: here only what GitHub last answered per repository
GRANTS_FILE = "foreman-grants.json"  # grants.py: here only which findings wait for the person
ASK_SECONDS = 7 * 24 * 3600
SNAPSHOT_VERSION = 1
MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 100
MAX_EVENTS = 20
MAX_TEXT = 500
MAX_TITLE = 300
MAX_SHORT = 200

STAGES = ("gate", "review", "bounced", "ready", "awaiting_owner", "merged", "rejected")
TARGET_KINDS = ("pr", "branch")
STATION_NAMES = ("gate", "review", "owner", "merge")
STATION_STATUS = {
    "gate": ("pass", "fail", "pending", "skipped"),
    "review": ("pass", "notes", "fail", "pending", "skipped", "error"),
    "owner": ("pending", "approved", "rejected", "skipped"),
    "merge": ("pending", "done", "refused", "skipped"),
}

# The records of running commands (running.py): the same folder and the same silence that means "its process is gone".
RUNNING_DIR = "running"
STALE_SECONDS = 25.0
SHOWN_SECONDS = 24 * 3600   # the pane keeps the day's commands
CHOICE_SECONDS = 30 * 60    # a question nobody answered leaves the screen
MAX_OPTIONS = 9
SEEN_FILE = "panel-seen"    # touched when a window asks for the data: how a command knows the panel is on
SEEN_SECONDS = 60.0         # the panel asks at least every 15 s
MAX_OUTPUT = 4000
MAX_RUN_FILES = 200
MAX_RUN_BYTES = 512 * 1024
MAX_COMMANDS = 30           # every record running.py keeps (its MAX_RECORDS)
_RUN_FILE = re.compile(r"[0-9a-f]{12}\.json")

# Tests point this at a file of their own.
PATH_OVERRIDE: Optional[str] = None

# C0/C1 controls, line/paragraph separators, lone surrogates (JSON allows them; the route could not encode them),
# and the bidirectional overrides and isolates that can make text read differently from what it is.
_UNSAFE_RANGES = ((0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F), (0x061C, 0x061C), (0x180E, 0x180E), (0x200B, 0x200B), (0x200E, 0x200F),
                  (0x202A, 0x202E), (0x2060, 0x2069), (0x2028, 0x2029), (0xD800, 0xDFFF), (0xFEFF, 0xFEFF))
_UNSAFE_CHARS = re.compile("[%s]" % "".join("%s-%s" % (re.escape(chr(a)), re.escape(chr(b))) for a, b in _UNSAFE_RANGES))
ELLIPSIS = chr(0x2026)
_SPACES = re.compile(r"[\t\n\r]+")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")


def data_dir() -> str:
    """Foreman's data directory for the active profile, the same one the agent half writes to."""
    try:
        from plugins.plugin_storage import plugin_data_dir
        return str(plugin_data_dir("foreman"))
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".foreman")


def pipeline_path() -> str:
    return PATH_OVERRIDE or os.path.join(data_dir(), PIPELINE_FILE)


def empty(problem: Optional[str] = None) -> dict:
    return {"version": SNAPSHOT_VERSION, "items": [], "problem": problem}


_inbox: tuple = (None, None)  # (what the file was when it was read, the module)


def inbox_module():
    """``inbox.py``, read again when its file changed, as ``dashboard/plugin_api.py`` does with this one."""
    global _inbox
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inbox.py")
    was, module = _inbox
    try:
        st = os.stat(path)
        now = (st.st_mtime_ns, st.st_size, st.st_ino)
        if module is None or now != was:
            spec = importlib.util.spec_from_file_location("foreman_inbox", path)
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            module, _inbox = fresh, (now, fresh)
    except Exception:  # an update half written: the version before counts until the next request
        if module is None:
            raise
    return module


def _load(path: str) -> tuple:
    """(the JSON in a file of Foreman's, None), or (None, why not): "missing", "unreadable" or "too_large"."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):  # a FIFO or a device would block the reading thread
            return None, "unreadable"
        if st.st_size > MAX_BYTES:
            return None, "too_large"
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read(MAX_BYTES + 1)
        return (None, "too_large") if len(raw) > MAX_BYTES else (json.loads(raw), None)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, RecursionError):  # not UTF-8 is a ValueError
        return None, "unreadable"


def read_asks(path: str) -> list:
    """The marked findings that wait for the person's yes or no, ``{"id", "root"}`` each. Never raises."""
    return [{"id": a["id"], "root": a["root"]} for a in _asks(_load(path)[0]) or []]


def ask_id(key: Any) -> Optional[str]:
    """How a view names one marked finding of the approvals' file."""
    return text(key, 80)


def _asks(data: Any) -> Optional[list]:
    """``read_asks`` of the approvals' file, however many, each with its repository's ``slug``; None when it is not one."""
    try:
        now = time.time()
        return [{"id": ask_id(key), "root": text(entry.get("repo"), MAX_TEXT), "slug": text(entry.get("slug"), MAX_SHORT)}
                for key, entry in data["pending"].items()
                if ":" in key and isinstance(entry, dict) and (_moment(entry.get("created")) or 0) + ASK_SECONDS > now]
    except (KeyError, TypeError, AttributeError):
        return None


def read_pipeline(path: str) -> dict:
    """``{"version": 1, "items": [...], "problem": None | "missing" | "unreadable" | "too_large" | "unsupported"}``.

    Never raises. Items keep the documented shape (see ``normalize_item``); anything else is dropped."""
    data, problem = _load(path)
    return normalize(data) if problem is None else empty(problem)


# ─── What waits for the person ───────────────────────────────────────────────

_PROBLEMS = {"unreadable": "its file is damaged or cannot be opened", "too_large": "its file is too large",
             "unsupported": "its file is of another version"}


def gather(path: Optional[str] = None, now: Optional[float] = None, state: Optional[tuple] = None) -> dict:
    """What the count is made of, from the files beside ``pipeline.json``: ``{"cards": [as stored], "asks", "questions":
    [(repository, number)], "choices", "repos", "follow": what the person said of each repository, "problem": in words or
    None, "file": what ``read_pipeline`` says of it}``. ``state``: the cards as the package read them, its problem and that
    ``follow`` (``where.seen``). Never raises."""
    path = path or pipeline_path()
    directory = os.path.dirname(path)
    if state is None:
        data, problem = _load(path)
    else:
        data, problem = {"version": SNAPSHOT_VERSION, "items": state[0], "follow": state[2]}, state[1]
    cards, problem = _cards(data) if problem is None else ([], problem)
    follow = data.get("follow") if problem is None and isinstance(data.get("follow"), dict) else {}
    given, unread = _load(os.path.join(directory, GRANTS_FILE))
    asks = [] if unread == "missing" else _asks(given)
    slugs = {c.get("root"): c.get("repo") for c in cards}  # for one noted by a version that did not say whose it is
    inbox = inbox_module()
    for ask in asks or []:
        ask["trials"] = inbox.followed_as(follow, ask.pop("slug") or slugs.get(ask["root"]), ask["root"]) == inbox.TRIALS
    words = _PROBLEMS.get(problem) if problem else "the file of its approvals is damaged" if asks is None else None
    meta, unread = _load(os.path.join(directory, META_FILE))
    repos = meta.get("repos") if isinstance(meta, dict) and isinstance(meta.get("repos"), dict) else {}
    if unread not in (None, "missing"):  # a request that failed may be written only there
        repos = {"GitHub": {"at": None, "why": "what it last said cannot be read"}}
    # Only a question of a live record: one older than ``CHOICE_SECONDS`` is over, and read_commands says so.
    commands = read_commands(os.path.join(directory, RUNNING_DIR), now)
    numbers = {(str(c.get("repo") or "").lower(), c["target"].get("number")) for c in cards if not c.get("fork")}
    asked = [(c["card"]["repo"], c["card"]["number"]) for c in commands if c["state"] == "confirm"]
    questions = [q for q in asked if (q[0].lower(), q[1]) in numbers]
    # A merge asked of a change that has no card, or that does not count, is a question all the same.
    return {"cards": cards, "asks": asks or [], "questions": questions,
            "choices": sum(c["state"] == "choose" for c in commands) + len(asked) - len(questions),
            "repos": {k: dict(v, at=_moment(v.get("at"))) for k, v in repos.items() if isinstance(v, dict)},
            "follow": follow, "problem": words, "file": problem}


def count_up(seen: dict, cards: Optional[list] = None, asks: Optional[list] = None, choices: Optional[int] = None,
             now: Optional[float] = None) -> dict:
    """``inbox.inbox`` of what ``gather`` saw, or of a part of it (one repository's ``cards`` and ``asks``). Every card
    counts, however many a view shows, but a fork's: it has a place and never waits by itself. ``news``: the total without
    the ready ones that were already like this when GitHub first answered for their repository; what a notice compares."""
    cards, now, inbox = seen["cards"] if cards is None else cards, time.time() if now is None else now, inbox_module()
    asks = seen["asks"] if asks is None else asks
    apart = sum(a["trials"] for a in asks)
    box = inbox.inbox([c for c in cards if not c.get("fork")], asks=len(asks) - apart, trial_asks=apart, follow=seen["follow"],
                      questions=seen["questions"], choices=seen["choices"] if choices is None else choices,
                      repos=seen["repos"], now=now, problem=seen["problem"])
    for card in cards:
        if card.get("fork"):
            view, why = inbox.place(card, now)
            view, why = (inbox.MOVING, "fork") if view == inbox.YOURS or why == "not_inspected" else (view, why)
            apart = inbox.followed_as(seen["follow"], card.get("repo"), card.get("root")) == inbox.TRIALS
            box["rows"][card["id"]] = {"view": view, "why": why, "later": False, "trials": apart}
            box["counts"][inbox.TRIALS if apart else view] += 1
    old = sum(_is_old(c) and box["rows"][c["id"]] == {"view": inbox.YOURS, "why": "ready", "later": False, "trials": False} for c in cards)
    box["news"] = box["total"] - old
    return box


def _is_old(raw: dict) -> bool:
    """It was already like this when GitHub first answered for its repository, so it is not news."""
    github = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    return github.get("baseline") is True and github.get("head") == inbox_module().head_of(raw)


def summary(box: dict, now: Optional[float] = None) -> dict:
    """What a surface shows of ``count_up``'s answer: the number, its sentence and what is not known. The age is counted
    here: the window may be on another machine, with another clock."""
    now = time.time() if now is None else now
    big, small = inbox_module().headline(box, now)
    return {"total": box["total"], "news": box["news"], "sentence": inbox_module().sentence(box, now), "headline": big, "detail": small,
            "repos": box["repos"], "counts": box["counts"], "asks": box["asks"],
            "not_inspected": box["not_inspected"],
            "checked_age": None if box["checked"] is None else max(0, int(now - box["checked"])),
            "unchecked": [{"repo": text(u["repo"], MAX_SHORT), "why": text(u["why"], MAX_SHORT), "missing": u["missing"]} for u in box["unchecked"][:MAX_ITEMS]],
            "certain": box["certain"], "problem": box["problem"]}


def placed(raw: dict, row: dict) -> dict:
    """What a view shows of a card besides its own fields. ``said``: why it is there, in words. ``at``: when it ended, or last
    moved. ``head``: the commit "Not now" is held to. ``baseline``: ``_is_old``."""
    github, inbox = raw.get("github") if isinstance(raw.get("github"), dict) else {}, inbox_module()
    head = inbox.head_of(raw)
    return {"view": row["view"], "why": row["why"], "later": row["later"], "trials": row["trials"],
            "said": text(inbox.say(raw, row["why"]), MAX_SHORT),
            "at": text(inbox.ended(raw) if row["view"] == inbox.HISTORY else raw.get("updated"), 40), "ci": text(github.get("ci"), MAX_SHORT),
            "head": head if _SHA.match(head) else None,
            "baseline": _is_old(raw)}


def in_order(cards: list, rows: dict) -> list:
    """The active ones first, then the newest: of what is finished, what ended last."""
    ended = inbox_module().ended
    newest = sorted(cards, key=lambda c: ended(c) if rows[c["id"]]["view"] == "history" else str(c.get("updated") or ""), reverse=True)
    return sorted(newest, key=lambda c: rows[c["id"]]["view"] == "history")


def read_snapshot(path: Optional[str] = None) -> dict:
    """The panel's whole answer: ``read_pipeline``'s, each item with ``placed``, the inbox (``summary``), and ``asks``
    when a marked finding waits for the person (``read_asks``)."""
    seen = gather(path)
    box = count_up(seen)
    out = empty(seen["file"])
    for raw in in_order(seen["cards"], box["rows"])[:MAX_ITEMS]:
        out["items"].append(dict(normalize_item(raw), **placed(raw, box["rows"][raw["id"]])))
    out["inbox"] = summary(box)
    asks = [{"id": a["id"], "root": a["root"]} for a in seen["asks"] if not a["trials"]][:MAX_ITEMS]
    return {**out, "asks": asks} if asks else out


def read_commands(directory: Optional[str] = None, now: Optional[float] = None,
                  mine: Optional[Callable[[dict], bool]] = None) -> list:
    """The day's ``/foreman`` commands (``running.py`` writes one record each), the newest first: ``{"id", "command",
    "sessions", "state", "elapsed", "headline", "output", "cut", "read", "options", "card"}``; ``read`` when the chat has the
    result, ``options`` the repositories to choose from when ``state`` is ``choose``, ``card`` the
    merge to confirm when it is ``confirm``. ``elapsed`` is in seconds,
    counted here: the window may be on another machine, with another clock. ``mine`` says of a record whether the one who
    asks may see it (``running.mine``): the route, which cannot tell who asks, serves none. Never raises."""
    directory = directory or os.path.join(data_dir(), RUNNING_DIR)
    now = time.time() if now is None else now
    try:
        names = [n for n in os.listdir(directory) if _RUN_FILE.fullmatch(n)]
    except OSError:
        return []
    out = []
    for name in names[:MAX_RUN_FILES]:
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RUN_BYTES:
                continue
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            command = normalize_command(raw, name[:-5], now)
        except (OSError, ValueError, RecursionError):
            continue
        if command is not None and (mine is None or mine(raw)):
            out.append(command)
    out.sort(key=lambda c: (c[1]["read"], -c[0]))  # what is running or unread is never crowded out
    return [c[1] for c in sorted(out[:MAX_COMMANDS], key=lambda c: c[0], reverse=True)]


def mark_seen(directory: Optional[str] = None) -> None:
    """Leave the mark that a window has the panel on, at most every few seconds. Never raises."""
    path = os.path.join(directory or os.path.join(data_dir(), RUNNING_DIR), SEEN_FILE)
    try:
        if time.time() - os.stat(path).st_mtime < SEEN_SECONDS / 6:
            return
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8"):
            pass
    except OSError:
        pass


def normalize_command(raw: Any, run_id: str, now: float) -> Optional[tuple]:
    """(when it started, the record in the shape above), or None for one that is not to be shown."""
    if not isinstance(raw, dict) or raw.get("id") != run_id:
        return None
    started, beat, finished = (_moment(raw.get(k)) for k in ("started", "beat", "finished"))
    command = text(raw.get("command"), MAX_SHORT)
    if started is None or not command:
        return None
    state = raw.get("state")
    if state == "running" and (beat is None or now - beat >= STALE_SECONDS):
        state, finished = "interrupted", beat or started
    options, card = [], None
    if state == "confirm":
        card = normalize_card(raw.get("card"))
        if card is None or finished is None:
            return None
        if now - finished > CHOICE_SECONDS:  # said once, like any result: a card must not just vanish
            state, card, raw = "done", None, dict(raw, text="Not confirmed in %d minutes, so this command merged nothing."
                                                  % (CHOICE_SECONDS // 60))
    elif state == "choose":
        given = raw.get("options") if isinstance(raw.get("options"), list) else []
        # Every option keeps its place: its number is what the button sends.
        options = [text(o, MAX_TEXT) or "?" for o in given[:MAX_OPTIONS]]
        if not options or finished is None or now - finished > CHOICE_SECONDS:
            return None
    elif state not in ("running", "done", "failed", "interrupted"):
        return None
    if state != "running" and (finished is None or now - finished > SHOWN_SECONDS):
        return None
    lines = raw["text"].splitlines() if isinstance(raw.get("text"), str) else []
    output = "\n".join(_UNSAFE_CHARS.sub("", line.replace("\t", "    ")).rstrip() for line in lines).strip("\n")
    sessions = raw.get("sessions") if isinstance(raw.get("sessions"), list) else []
    return started, {
        "id": run_id,
        "command": command,
        "sessions": [s for s in sessions if isinstance(s, str) and len(s) <= MAX_TEXT][:4],
        "state": state,
        "elapsed": max(0, int((now if state == "running" else finished) - started)),
        "headline": text(next((line for line in lines if line.strip()), ""), MAX_SHORT) or "",
        "output": output[:MAX_OUTPUT],
        "cut": len(output) > MAX_OUTPUT,
        "read": raw.get("delivered") is True,
        "options": options,
        "card": card,
        "then": _then(raw.get("then")) if state == "done" else None,
    }


def _then(raw: Any) -> Optional[dict]:
    """The pull request a review was of: what the pane goes on with."""
    if not isinstance(raw, dict) or not isinstance(raw.get("head"), str) or not _SHA.match(raw["head"]):
        return None
    number, path = count(raw.get("number"), 1, 10 ** 9), text(raw.get("path"), 4096)
    return None if number is None or not path else {
        "number": number, "head": raw["head"], "path": path, "repo": text(raw.get("repo"), MAX_SHORT) or "",
        "blocked": raw.get("blocked") is True}


def normalize_card(raw: Any) -> Optional[dict]:
    """A merge that waits for the person, or None without its number and its whole commit."""
    if not isinstance(raw, dict) or not isinstance(raw.get("head"), str) or not _SHA.match(raw["head"]):
        return None
    number = count(raw.get("number"), 1, 10 ** 9)
    if number is None or raw.get("method") not in ("squash", "merge", "rebase"):
        return None

    def lines(value: Any, most: int) -> list:
        return [line for line in (text(x, MAX_SHORT) for x in (value if isinstance(value, list) else [])[:most]) if line]
    return {"number": number, "head": raw["head"], "method": raw["method"], "repo": text(raw.get("repo"), MAX_SHORT) or "",
            "title": text(raw.get("title"), MAX_TITLE) or "", "base": text(raw.get("base"), MAX_SHORT) or "",
            "ci": text(raw.get("ci"), MAX_SHORT) or "", "closes": lines(raw.get("closes"), 10),
            "notes": lines(raw.get("notes"), 8), "unreviewed": text(raw.get("unreviewed"), MAX_SHORT) or "",
            "late": text(raw.get("late"), MAX_SHORT) or "", "review": _card_review(raw.get("review"), lines)}


def _card_review(raw: Any, lines: Callable[[Any, int], list]) -> Optional[dict]:
    """What a merge's card says of the stored review (``board._review_for_merge``)."""
    if not isinstance(raw, dict) or raw.get("state") not in ("passed", "none", "failed", "blocked", "unread"):
        return None
    found = [f for f in (raw.get("findings") if isinstance(raw.get("findings"), list) else [])[:MAX_ITEMS] if isinstance(f, dict)]
    return {"state": raw["state"], "line": text(raw.get("line"), MAX_TITLE) or "", "notes": lines(raw.get("notes"), 8),
            "can": raw.get("can") is True, "first": raw.get("first") is True, "all": raw.get("all") is True,
            "findings": [dict({k: text(f.get(k), 1000) or "" for k in ("severity", "file", "title", "why", "quote", "fix")},
                              line=count(f.get("line"), 0, 10 ** 9) or 0) for f in found]}


def _moment(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e11:
        return None
    return float(value)


def _cards(data: Any) -> tuple:
    """(the cards that can be shown, each once and as stored but for a target that is none; None or why there are none)."""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return [], "unreadable"
    if data.get("version") != SNAPSHOT_VERSION:
        return [], "unsupported"
    found: dict = {}
    for raw in data["items"]:
        item = normalize_item(raw)
        if item is not None:
            target = raw["target"] if isinstance(raw.get("target"), dict) else {}
            found.setdefault(item["id"], dict(raw, target=dict(target, number=item["target"]["number"])))
    return list(found.values()), None


def normalize(data: Any) -> dict:
    cards, problem = _cards(data)
    return dict(empty(problem), items=[normalize_item(raw) for raw in cards[:MAX_ITEMS]])


def normalize_item(raw: Any) -> Optional[dict]:
    """One change, in the documented shape, or None when it has no usable id or stage."""
    if not isinstance(raw, dict):
        return None
    item_id = text(raw.get("id"), MAX_SHORT)
    stage = raw.get("stage")
    if not item_id or stage not in STAGES:
        return None
    target = raw.get("target") if isinstance(raw.get("target"), dict) else {}
    kind = target.get("kind")
    return {
        "id": item_id,
        "repo": text(raw.get("repo"), MAX_SHORT),
        "root": text(raw.get("root"), MAX_TEXT),
        "target": {
            "kind": kind if kind in TARGET_KINDS else None,
            "number": count(target.get("number"), 1, 10 ** 9),
            "branch": text(target.get("branch"), MAX_SHORT),
            "title": text(target.get("title"), MAX_TITLE),
            "url": https_url(target.get("url")),
        },
        "head": raw["head"] if isinstance(raw.get("head"), str) and _SHA.match(raw["head"]) else None,
        "stage": stage,
        "stages": stations(raw.get("stages")),
        "bounces": count(raw.get("bounces"), 0, 999) or 0,
        "max_bounces": count(raw.get("max_bounces"), 1, 999),
        "updated": text(raw.get("updated"), 40),
        "events": events(raw.get("events")),
    }


def stations(raw: Any) -> list:
    """The four stations in line order; a missing one is pending, an unknown status is None (shown as unknown)."""
    given = {}
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict) and entry.get("name") in STATION_NAMES and entry["name"] not in given:
                given[entry["name"]] = entry
    out = []
    for name in STATION_NAMES:
        entry = given.get(name)
        if entry is None:
            out.append({"name": name, "status": "pending", "detail": "", "at": None})
            continue
        status = entry.get("status")
        station = {
            "name": name,
            "status": status if status in STATION_STATUS[name] else None,
            "detail": text(entry.get("detail"), MAX_TEXT),
            "at": text(entry.get("at"), 40),
        }
        if name == "review":
            station["model"] = text(entry.get("model"), MAX_SHORT)
        out.append(station)
    return out


def events(raw: Any) -> list:
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw[-MAX_EVENTS:]:
        if isinstance(entry, dict):
            line = text(entry.get("text"), MAX_TEXT)
            if line:
                out.append({"at": text(entry.get("at"), 40), "text": line})
    return out


def text(value: Any, limit: int) -> Optional[str]:
    """A string as plain, single-line text: unsafe characters removed, capped at ``limit``. None for a non-string."""
    if not isinstance(value, str):
        return None
    value = _SPACES.sub(" ", _UNSAFE_CHARS.sub("", value)).strip()
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + ELLIPSIS
    return value


def count(value: Any, low: int, high: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def https_url(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.startswith("https://") and len(value) <= MAX_TEXT \
            and not _UNSAFE_CHARS.search(value) and not any(c.isspace() for c in value):
        return value
    return None


def notify_changed() -> bool:
    """Tell an open Desktop panel that ``pipeline.json`` changed, so it refreshes now instead of at its next poll.

    For the code that writes the file; safe anywhere. True when Hermes's event bridge took the event (it delivers
    only to Desktop windows connected to this process: from the CLI or cron nobody hears it); False without Hermes
    (the tests, CI). The panel also polls, so a lost event costs at most a few seconds."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event("foreman", "pipeline.updated", {})
        return True
    except Exception:
        return False
