"""One-time exceptions a person grants with ``/foreman allow <id>``.

A finding marked ``foreman:allow`` by the agent stays blocked and is recorded here as *pending*. Only a person can
turn it into a *grant*: slash commands are typed by the user, never called by the model. A grant is bound to the
finding's fingerprint (rule, file and the marked line's content) and to the repository it was found in, so an
unrelated change, or the same line in another repository, cannot reuse it; and it expires after 24 hours.

The person can also say no (``/foreman allow --deny <id>``): the finding is kept as *denied*, by the same key. It then
waits for nobody and blocks like one that was never marked (``with_denials``), until the marked line changes (another
key) or the person allows it after all.

The store is a JSON file in the plugin's data directory (``plugin_data_dir``), outside the repository. Its keys are
``<fingerprint>:<repository tag>``; a key without a tag (written before grants were scoped) matches nothing.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterable, Iterator, Optional

logger = logging.getLogger(__name__)

GRANTS_FILE = "foreman-grants.json"
GRANT_TTL_SECONDS = 24 * 3600
PENDING_TTL_SECONDS = 7 * 24 * 3600
MAX_PENDING = 200
MAX_DENIED = 200  # the newest: a denial has no end of its own, and one that is dropped is only asked about again
_SECTIONS = {"pending": "created", "granted": "expires", "denied": "denied_at"}  # each with the time its entries carry

# Tests point this at a temporary directory.
STORE_DIR_OVERRIDE: Optional[str] = None

_lock = threading.Lock()
LOCK_SECONDS = 2.0


@contextmanager
def held(path: str, what: str, seconds: Optional[float] = None) -> Iterator[bool]:
    """The file ``path`` locked among the processes, for one that reads a store, changes it and writes it whole. Gives
    False when another one kept it for ``seconds`` (``LOCK_SECONDS``): the caller says whether it goes on without it.
    Where a file cannot be locked at all, waiting would never end that: it goes on."""
    fh, mine = None, True
    try:
        fh = open(path, "a+b")
        limit = time.monotonic() + (LOCK_SECONDS if seconds is None else seconds)
        while not _try_lock(fh):
            if time.monotonic() >= limit:
                logger.warning("foreman: the lock of %s did not come", what)
                mine = False
                break
            time.sleep(0.01)
    except OSError:
        logger.warning("foreman: cannot lock %s; going on without it", what, exc_info=True)
    try:
        yield mine
    finally:
        if fh is not None:
            fh.close()  # and with it, the lock


@contextmanager
def _writing() -> Iterator[None]:
    """One writer at a time, in this process and among the others (each adapter's hook is its own): the store is read,
    changed and written whole, so another's write in between would undo a person's no. When the lock does not come it
    goes on without it: a person's answer is not lost for that."""
    with _lock, held(store_path() + ".lock", "the approvals"):
        yield


def _try_lock(fh) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise


def store_dir() -> str:
    if STORE_DIR_OVERRIDE:
        os.makedirs(STORE_DIR_OVERRIDE, exist_ok=True)
        return STORE_DIR_OVERRIDE
    try:
        from plugins.plugin_storage import plugin_data_dir
        return str(plugin_data_dir("foreman"))
    except Exception:
        path = os.path.join(os.path.expanduser("~"), ".foreman")
        os.makedirs(path, exist_ok=True)
        return path


def store_path() -> str:
    return os.path.join(store_dir(), GRANTS_FILE)


def _valid_section(section) -> bool:
    return isinstance(section, dict) and all(isinstance(k, str) and isinstance(v, dict) for k, v in section.items())


def _load() -> dict:
    """The store, or an empty one when it is missing or malformed: a damaged store must never raise (the gate would
    then fall back to asking for approval) and never grant anything."""
    from .detector import _pause
    _pause()  # it is read again for each marked finding, and a change may have thousands
    try:
        with open(store_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = None
    out = {}
    for name, at in _SECTIONS.items():
        section = data.get(name, {}) if isinstance(data, dict) else {}
        out[name] = section if _valid_section(section) else {}
        for entry in out[name].values():
            if not isinstance(entry.get(at), (int, float)):
                entry[at] = 0
    return out


def _save(data: dict) -> None:
    path = store_path()
    fd, tmp = tempfile.mkstemp(prefix=".grants-", dir=os.path.dirname(path))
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


def _prune(data: dict, now: float) -> None:
    # a key without a repository tag was written before grants were scoped: it matches nothing, so it goes
    data["granted"] = {k: v for k, v in data["granted"].items() if ":" in k and v.get("expires", 0) > now}
    pending = {k: v for k, v in data["pending"].items()
               if ":" in k and v.get("created", 0) + PENDING_TTL_SECONDS > now}
    if len(pending) > MAX_PENDING:
        newest = sorted(pending.items(), key=lambda kv: kv[1].get("created", 0))[-MAX_PENDING:]
        pending = dict(newest)
    data["pending"] = pending
    denied = [(k, v) for k, v in data["denied"].items() if ":" in k]
    data["denied"] = dict(sorted(denied, key=lambda kv: kv[1]["denied_at"])[-MAX_DENIED:])


_TAGS: dict = {}  # resolved root -> tag: one git call per repository and process
_TAGS_MAX = 64


def repo_tag(repo: str) -> str:
    """A stable tag of a repository ("" when none is known), from its git directory shared by all its worktrees
    (``git rev-parse --git-common-dir``): a worktree and its clone share a tag, two clones do not, and the same root
    spelled otherwise (a trailing separator, a symbolic link to it) gives the same tag. When git cannot say, the
    resolved root is the tag's source, so a worktree's grant is then asked for again."""
    if not repo:
        return ""
    root = os.path.realpath(os.path.abspath(repo))
    if root not in _TAGS:
        source = root
        try:
            from .detector import Repo
            common = Repo(root, budget=5).try_git("rev-parse", "--git-common-dir")
            if common:
                source = "git:" + os.path.realpath(os.path.join(root, common))
        except Exception:  # noqa: BLE001 — only a tag: without git it falls back to the root
            pass
        if len(_TAGS) >= _TAGS_MAX:
            _TAGS.clear()
        _TAGS[root] = hashlib.sha256(os.path.normcase(source).encode("utf-8", "surrogateescape")).hexdigest()[:20]
    return _TAGS[root]


def _key(fingerprint: str, repo: str) -> str:
    return "%s:%s" % (fingerprint, repo_tag(repo))


def is_granted(fingerprint: str, repo: str) -> bool:
    """A person allowed this finding in this repository, and the grant has not expired."""
    if not fingerprint:
        return False
    with _lock:
        grant = _load()["granted"].get(_key(fingerprint, repo))
    return bool(grant and grant.get("expires", 0) > time.time())


def judged(findings: Iterable, repo: str) -> tuple:
    """(what blocks, what waits for the person, when the first exception the rest leans on ends or None), all from one
    reading of the store: between two of them the person may withdraw an exception."""
    findings = list(findings)
    keys = {f.fingerprint: _key(f.fingerprint, repo) for f in findings if f.allowed and f.fingerprint}
    with _lock:
        data = _load()
    ends = {f: data["granted"][k]["expires"] for f, k in keys.items()
            if k not in data["denied"] and data["granted"].get(k, {}).get("expires", 0) > time.time()}
    blocking = [f for f in findings if not f.allowed or keys.get(f.fingerprint) in data["denied"]]
    waiting = [f for f in findings if f.allowed and keys.get(f.fingerprint) not in data["denied"] and f.fingerprint not in ends]
    return blocking, waiting, min(ends.values(), default=None)


def first_end(fingerprints: Iterable, repo: str) -> tuple:
    """(True, when the first of the exceptions of these findings ends, None without findings); (False, None) when one of
    them is not allowed any more, so its end is not known."""
    keys = [_key(f or "", repo) for f in fingerprints]
    with _lock:
        granted = _load()["granted"]
    ends = [granted.get(k, {}).get("expires", 0) for k in keys]
    if any(end <= time.time() for end in ends):
        return False, None
    return True, min(ends, default=None)


def with_denials(findings: Iterable, repo: str) -> list:
    """``findings``, each marked one the person did not allow in ``repo`` turned into a blocker that says so. What
    judges findings starts here, so a denied one blocks everywhere and waits nowhere."""
    findings = list(findings)
    if not any(f.allowed for f in findings):
        return findings
    with _lock:
        denied = _load()["denied"]
    return [replace(f, allowed=False, message="%s (the user did not allow its `foreman:allow` mark, id %s: it has to be "
                                              "fixed)" % (f.message, f.short_id))
            if f.allowed and denied and _key(f.fingerprint, repo) in denied else f for f in findings]


def _place(repo: str, branch: Optional[str]) -> tuple:
    """(whose the finding is and on which branch, for ``end`` and for what the person says of a whole repository; the
    branch checked out)."""
    try:
        from . import review
        from .detector import Repo
        git = Repo(repo, budget=5)
        now = git.branch()
        return {"slug": review.slug_of(git), "branch": now if branch is None else branch}, now
    except Exception:  # noqa: BLE001 - without it the finding only waits until it is decided or too old
        logger.debug("foreman: cannot place a finding", exc_info=True)
        return {}, ""


def record_pending(findings: Iterable, repo: str = "", branch: Optional[str] = None) -> None:
    """Remember marked findings so the user can list and allow them. One already decided does not wait again. ``branch``: the
    one a read found them on, None for the one checked out and "" when only a command showed them. A finding is one for all the
    worktrees of a clone: found on two branches, in two folders, or by a command that may be about another branch, it is of
    none of them (``several``) and no read ends it."""
    findings = [f for f in findings if getattr(f, "fingerprint", "")]
    if not findings:
        return
    repo_tag(repo)  # it asks git, so before the lock: others wait less for it than git may take
    place, now_on = _place(repo, branch) if repo else ({}, "")
    with _writing():
        data, now = _load(), time.time()
        _prune(data, now)
        for f in findings:
            key = _key(f.fingerprint, repo)
            if key in data["granted"] or key in data["denied"]:
                continue
            was, at = data["pending"].get(key, {}), dict(place)
            if at.get("branch") == "" and was.get("branch") and was["branch"] == now_on:
                at.update(branch=was["branch"])  # a push of the branch where a read found it
            if at.get("branch") == "" or was.get("several") or (was.get("branch") and (was["branch"] != at.get("branch") or was.get("repo") != repo)):
                at.update(branch="", several=True)
            data["pending"][key] = {"id": f.short_id, "rule": f.rule, "location": f.location,
                                    "message": f.message, "repo": repo, "created": now, **at}
        _save(data)


def end(keys: Iterable) -> None:
    """These findings wait for nobody any more: what was marked is not there. Nothing is allowed by it, and one that comes
    back is asked about again."""
    keys = set(keys)
    with _writing():
        data = _load()
        if keys & set(data["pending"]):
            data["pending"] = {k: v for k, v in data["pending"].items() if k not in keys}
            _save(data)


def end_missing(repo: str, branch: str, found: Iterable, since: float) -> None:
    """``end`` for what waits on this branch of ``repo`` and was not in ``found``, the fingerprints of a whole read of it that
    began at ``since``."""
    found, here = set(found), os.path.normcase(os.path.realpath(repo))
    gone = [e["key"] for e in pending() if e.get("branch") == branch and (e.get("created") or 0) < since
            and e["key"].partition(":")[0] not in found and os.path.normcase(os.path.realpath(str(e.get("repo") or ""))) == here]
    if gone:
        end(gone)


def _shown_ids(data: dict) -> dict:
    """key -> the id to show: the finding's short id, with its repository's tag when the same finding waits, or was
    decided, in more than one repository."""
    by_short = {}
    for key in {**data["pending"], **data["granted"], **data["denied"]}:
        by_short.setdefault(key[:8], []).append(key)
    out = {}
    for short, keys in by_short.items():
        for key in keys:
            out[key] = short if len(keys) == 1 else "%s:%s" % (short, key.partition(":")[2][:6])
    return out


def shown_id(fingerprint: str, repo: str) -> str:
    """The id to show of one finding of ``repo``, waiting or decided."""
    with _lock:
        return _shown_ids(_load()).get(_key(fingerprint, repo), fingerprint[:8])


def pending() -> list:
    """What waits, the oldest first; ``key`` names each one exactly, for ``grant`` and ``deny``."""
    with _lock:
        data = _load()
        _prune(data, time.time())
    shown = _shown_ids(data)
    items = [dict(v, id=shown[k], key=k) for k, v in data["pending"].items()]
    return sorted(items, key=lambda v: v.get("created", 0))


def pending_ids(repo: str) -> dict:
    """fingerprint -> the id to show, of what waits in ``repo``."""
    with _lock:
        data = _load()
        _prune(data, time.time())
    tag = repo_tag(repo)
    shown = _shown_ids(data)
    return {k.partition(":")[0]: shown[k] for k in data["pending"] if k.partition(":")[2] == tag}


def grant(short_id: str, repo: str = "") -> tuple:
    """(True, entry) when ``short_id`` names one finding that waits, or that the person had denied; else (False,
    reason). ``<id>:<tag>``, or ``repo``, picks the repository when the same finding waits in several."""
    now = time.time()
    return _decide(short_id, repo, ("pending", "denied"), "granted", {"granted_at": now, "expires": now + GRANT_TTL_SECONDS})


def deny(short_id: str, repo: str = "") -> tuple:
    """As ``grant``, for a no: of a finding that waits, or that the person had allowed."""
    return _decide(short_id, repo, ("pending", "granted"), "denied", {"denied_at": time.time()})


def _decide(short_id: str, repo: str, sources: tuple, to: str, stamp: dict) -> tuple:
    short_id = (short_id or "").strip().lower()
    want_fp, _, want_tag = short_id.partition(":")
    if len(want_fp) < 4:
        return False, "Give the id Foreman printed (at least 4 characters)."
    in_repo = repo_tag(repo)
    with _writing():
        data = _load()
        _prune(data, time.time())
        found = {k: v for name in sources for k, v in data[name].items()}
        matches = [k for k in found if k.partition(":")[0].startswith(want_fp)
                   and k.partition(":")[2].startswith(want_tag) and (not repo or k.partition(":")[2] == in_repo)]
        if not matches:
            return False, "No pending finding with id `%s`." % short_id
        if len(matches) > 1:
            if len({k.partition(":")[0] for k in matches}) == 1:
                shown = _shown_ids(data)
                return False, "Id `%s` waits in several repositories; give one of %s." % (
                    short_id, ", ".join("`%s` (%s)" % (shown[k], found[k].get("repo") or "?")
                                        for k in matches))
            return False, "Id `%s` is ambiguous; give more characters." % short_id
        key = matches[0]
        entry = {k: v for k, v in found[key].items() if k not in ("granted_at", "expires", "denied_at")}
        entry.update(stamp)
        for name in sources:
            data[name].pop(key, None)
        data[to][key] = entry
        _save(data)
    return True, entry
