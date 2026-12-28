"""The board: ``/foreman`` with no arguments, and the ``use``, ``prs``, ``issues``, ``verdict``, ``merge`` and
``reject`` subcommands.

Pull requests and issues come from the GitHub CLI (``gh``), run as a subprocess with its own login: Foreman never
reads its token or its files. Without ``gh``, a login or a GitHub remote, the board shows the local branches and
``verdict <branch>`` still works. A merge or a comment is written only when the user types ``/foreman merge`` or
``/foreman reject``, and it runs through Hermes's own terminal tool (``ctx.dispatch_tool``), never from a bare
subprocess. Everything here is plain text that reads the same in a terminal, the Desktop app and messaging.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional
from urllib.parse import quote

from . import detector, gate, grants
from .detector import MARKER, GitError, GitTimeout, Repo
from .verdicts import BLOCKED, CLEAN, INCOMPLETE, NEEDS_OK, verdict_of

logger = logging.getLogger(__name__)

GH_TIMEOUT = 20.0           # one read-only gh call
GH_DIFF_TIMEOUT = 40.0      # gh pr diff of a large pull request
MERGE_TIMEOUT = 180         # the terminal tool's timeout for gh pr merge / comment / close
BOARD_BUDGET_SECONDS = 60.0
MAX_PRS = 8
MAX_ISSUES = 8
MAX_BRANCHES = 8
MAX_LISTED_REASONS = 15
WIDTH = 78                  # a line of the board never goes past this
STORE_FILE = "foreman-board.json"
PIN_TTL_SECONDS = 30 * 24 * 3600
MAX_RECENT = 10
PINNED = "pinned"

gate.HOW.setdefault(PINNED, "the repository pinned with /foreman use")

USE_HINT = "Pick a repository with `/foreman use` (or `/foreman use <path>`)."
PR_FIELDS = "number,title,headRefName,isDraft,author,url,closingIssuesReferences,statusCheckRollup,mergeable,updatedAt,headRefOid"
ISSUE_FIELDS = "number,title,url,labels,updatedAt"
VIEW_FIELDS = ("number,title,url,state,isDraft,headRefName,headRefOid,baseRefName,baseRefOid,closingIssuesReferences,"
               "statusCheckRollup,mergeable,commits,files,isCrossRepository")

# ─── Hermes context (bound in register) ──────────────────────────────────────

_CTX = None
# (root, how, folder) of the chat an action of the interface belongs to (``act``), None for what it does not have. Unset
# for a command, which runs inside its chat and finds it out itself.
CHAT: contextvars.ContextVar = contextvars.ContextVar("foreman_chat", default=None)
# Set to a list for one command: what ``resolve`` answers it is noted there, for its reply to say (``where.run``).
ACTED: contextvars.ContextVar = contextvars.ContextVar("foreman_acted", default=None)


def bind(ctx) -> None:
    """Keep the plugin context: ``ask_choice`` for ``/foreman use`` and ``dispatch_tool`` for merge and reject."""
    global _CTX
    _CTX = ctx


HERMES = "Hermes Agent"


def _host(name: str):
    """What a host other than Hermes tells the board through the context it bound (``foreman_<name>``), or None.
    Hermes's context has no such names, so in Hermes the board speaks its own words."""
    return getattr(_CTX, "foreman_" + name, None)


def host_label() -> str:
    """The name of the program Foreman runs in, for the lines that sign what it posts."""
    label = _host("host_label")
    return label if isinstance(label, str) and label.strip() else HERMES


# ─── gh, as a subprocess with its own login ──────────────────────────────────

# Tests replace this with a fake: fn(args: list, cwd: str, timeout: float) -> (returncode, stdout, stderr).
GH_RUNNER: Optional[Callable] = None
# What gh said for one question of the pane (``read``): a dict it fills, so its answer can be worked out again without
# asking GitHub again. Unset for a command, which always asks.
REPLIES: contextvars.ContextVar = contextvars.ContextVar("foreman_gh_replies", default=None)


class GhError(Exception):
    """``gh`` could not answer. ``missing`` is True when GitHub is not usable here at all (no gh, no login, no
    GitHub remote), False for a failure of one call (a timeout, an unknown pull request). ``out`` is what gh printed
    before it failed: a GraphQL answer with errors still has the part that GitHub could give (``reconcile``)."""

    def __init__(self, reason: str, missing: bool = False, out: str = ""):
        reason = detector.one_line(reason)  # gh's own words, quoted in Foreman's lines
        super().__init__(reason)
        self.reason, self.missing, self.out = reason, missing, out


def _default_runner(args: list, cwd: str, timeout: float) -> tuple:
    exe = detector.program("gh") if os.name == "nt" else shutil.which("gh")  # never the current directory's
    if not exe:
        raise FileNotFoundError("gh")
    env = detector.child_env("gh", {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
                                    "GH_SPINNER_DISABLED": "1", "NO_COLOR": "1", "CLICOLOR": "0"})
    r = detector.run([exe, *args], cwd=cwd, timeout=timeout, env=env)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def _classify(message: str, args: list) -> GhError:
    low = (message or "").lower()
    if "auth login" in low or "not logged" in low or "authentication" in low:
        return GhError("gh is not logged in to GitHub (run `gh auth login` in a terminal)", missing=True)
    if any(s in low for s in ("no git remote", "none of the git remotes", "not a git repository",
                              "could not determine base repo", "unable to determine", "no default remote")):
        return GhError("this repository has no GitHub remote", missing=True)
    last = next((l.strip() for l in reversed((message or "").splitlines()) if l.strip()), "no output")
    return GhError("`gh %s` failed: %s" % (" ".join(args[:2]), last[:200]))


def gh(args: list, cwd: str, timeout: float = GH_TIMEOUT) -> str:
    replies, key = REPLIES.get(), tuple(args)
    if replies is None:
        return _ask_gh(args, cwd, timeout)
    if key not in replies:
        try:
            replies[key] = _ask_gh(args, cwd, timeout)
        except GhError as e:
            replies[key] = e
    said = replies[key]
    if isinstance(said, GhError):
        raise GhError(said.reason, said.missing)
    return said


def _ask_gh(args: list, cwd: str, timeout: float) -> str:
    runner = GH_RUNNER or _default_runner
    limit, step = detector.WITHIN.get(), "gh %s" % " ".join(args[:2])
    if limit is not None:  # what is left of the time the whole command has
        timeout = min(timeout, limit.left())
        if timeout <= 0:
            limit.ran_out(step)
            raise GhError("there was no time left for `%s`" % step)
    try:
        rc, out, err = runner(list(args), cwd, timeout)
    except FileNotFoundError:
        raise GhError("gh (the GitHub CLI) is not installed", missing=True)
    except subprocess.TimeoutExpired:
        if limit is not None:
            limit.ran_out(step)
        raise GhError("`%s` did not answer within %d s" % (step, timeout))
    except OSError as e:
        raise GhError("cannot run gh: %s" % e, missing=True)
    if rc != 0:
        failed = _classify(err or out, list(args))
        failed.out = out
        raise failed
    if limit is not None and list(args[:2]) == ["pr", "diff"]:  # the rest is JSON, some of it as large as the repository is busy
        limit.took(len(out), max(map(len, out.split("\n"))))
    return out


def gh_json(args: list, cwd: str, timeout: float = GH_TIMEOUT):
    out = gh(args, cwd, timeout)
    try:
        return json.loads(out or "null")
    except ValueError:
        raise GhError("`gh %s` did not return JSON" % " ".join(args[:2]))


# ─── Text helpers ────────────────────────────────────────────────────────────

def trim(text, width: int) -> str:
    return detector.one_line(text or "", width)


def trim_path(path: str, width: int) -> str:
    """A path that fits ``width``, keeping its end (the repository's own name)."""
    path = detector.one_line(path)
    return path if len(path) <= width else "..." + path[-(width - 3):]


def _repo_of_url(url: str) -> str:
    m = re.match(r"https?://[^/]+/([^/]+/[^/]+)/(?:pull|issues)/\d+", url or "")
    return m.group(1) if m else ""


def closing_refs(pr: dict, name_with_owner: str = "") -> list:
    """The issues a pull request closes, as ``#4`` (same repository) or ``owner/repo#4``."""
    out = []
    for ref in pr.get("closingIssuesReferences") or []:
        if not isinstance(ref, dict) or not isinstance(ref.get("number"), int):
            continue
        where = _repo_of_url(ref.get("url", ""))
        if where and name_with_owner and where.lower() != name_with_owner.lower():
            out.append("%s#%d" % (where, ref["number"]))
        else:
            out.append("#%d" % ref["number"])
    return out


def _closed_numbers(prs: list, name_with_owner: str) -> dict:
    """Issue number (this repository) -> the open pull requests that close it."""
    out = {}
    for pr in prs:
        for ref in pr.get("closingIssuesReferences") or []:
            if not isinstance(ref, dict) or not isinstance(ref.get("number"), int):
                continue
            where = _repo_of_url(ref.get("url", ""))
            if not where or not name_with_owner or where.lower() == name_with_owner.lower():
                out.setdefault(ref["number"], []).append(pr.get("number"))
    return out


_PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def ci_summary(rollup, conflicting: bool = False) -> str:
    """One phrase for a ``statusCheckRollup``: CI passing, failing (n of m), running, no checks, or unknown when
    GitHub's answer had no rollup at all. A pull request that conflicts gets no ``pull_request`` checks from GitHub
    (there is no merge commit to test), which is said."""
    if not isinstance(rollup, list):
        return "CI unknown (checks not read)"
    passed = failed = pending = 0
    for c in rollup:
        if not isinstance(c, dict):
            continue
        if c.get("__typename") == "StatusContext" or ("state" in c and "conclusion" not in c):
            state = str(c.get("state") or "").upper()
            if state == "SUCCESS":
                passed += 1
            elif state in ("PENDING", "EXPECTED", ""):
                pending += 1
            else:
                failed += 1
        elif str(c.get("status") or "").upper() != "COMPLETED":
            pending += 1
        elif str(c.get("conclusion") or "").upper() in _PASSED:
            passed += 1
        else:
            failed += 1
    total = passed + failed + pending
    if not total:
        return "no CI checks (none run while it conflicts)" if conflicting else "no CI checks"
    if failed:
        return "CI failing (%d of %d)" % (failed, total)
    if pending:
        return "CI running (%d of %d done)" % (passed, total)
    return "CI passing"


def _pr_lines(pr: dict, name_with_owner: str) -> list:
    head = "  #%-5s%s" % (pr.get("number", "?"), trim(pr.get("title"), WIDTH - 9))
    facts = [trim(pr.get("headRefName") or "?", 30)]
    if pr.get("isDraft"):
        facts.append("draft")
    conflicting = str(pr.get("mergeable") or "").upper() == "CONFLICTING"
    if conflicting:
        facts.append("conflicts")
    ci = ci_summary(pr.get("statusCheckRollup"))
    facts.append("no CI checks" if conflicting and ci.startswith("no CI") else ci)
    closes = closing_refs(pr, name_with_owner)
    facts.append("closes " + ", ".join(closes) if closes else "closes no issue")
    return [head, "       " + trim(" · ".join(facts), WIDTH - 7)]


def _issue_line(issue: dict, extra: str = "") -> str:
    labels = [trim(l.get("name"), 30) for l in issue.get("labels") or [] if isinstance(l, dict) and l.get("name")]
    tail = ("  [%s]" % ", ".join(labels[:2]) if labels else "") + ("  " + trim(extra, 60) if extra.strip() else "")
    room = max(20, WIDTH - 9 - len(tail))
    return "  #%-5s%s%s" % (issue.get("number", "?"), trim(issue.get("title"), room), tail)


def _by_update(items: list) -> list:
    return sorted((i for i in items or [] if isinstance(i, dict)), key=lambda i: str(i.get("updatedAt") or ""),
                  reverse=True)


# ─── Which repository: pinned per session, then Foreman's usual resolution ───

_lock = threading.Lock()


def _store_path() -> str:
    return os.path.join(grants.store_dir(), STORE_FILE)


def _load_store() -> dict:
    try:
        with open(_store_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    pins = data.get("pins") if isinstance(data.get("pins"), dict) else {}
    recent = data.get("recent") if isinstance(data.get("recent"), list) else []
    return {"pins": {k: v for k, v in pins.items() if isinstance(k, str) and isinstance(v, dict)
                     and isinstance(v.get("path"), str)},
            "recent": [r for r in recent if isinstance(r, str)]}


def _save_store(data: dict) -> None:
    path = _store_path()
    fd, tmp = tempfile.mkstemp(prefix=".board-", dir=os.path.dirname(path))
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


def _session(keys: tuple) -> str:
    return next((k for k in keys if isinstance(k, str) and k), "_")


def pinned(keys: tuple = ()) -> Optional[str]:
    with _lock:
        entry = _load_store()["pins"].get(_session(keys))
    if not entry or (entry.get("at") or 0) + PIN_TTL_SECONDS < time.time():
        return None
    return entry["path"]


def pinned_keys(sid: str) -> list:
    """The session keys with a pin that belong to the chat its window knows as ``sid``: as Hermes builds a local chat's,
    or a detached one's. A messaging chat's ends in the platform's own ids, which are not the window's to name."""
    own = re.compile(r"agent:[^:]+:(?:local:dm|detached):" + re.escape(sid))
    with _lock:
        return [k for k in _load_store()["pins"] if k == sid or own.fullmatch(k)]


PROBE_SECONDS = 1.5          # how long one command waits for the filesystem of its remembered paths, at most
_SLOW_FOR_SECONDS = 60.0     # a path that did not answer is not asked again for this long
_slow: dict = {}             # path -> monotonic time it failed to answer
_live: dict = {}             # path -> (the probe thread last started for it, the list its answer goes into)


def _probe_all(paths: list) -> dict:
    """{path: (is a directory, its real path or None)}, every path probed at once and the whole lot waited for at
    most ``PROBE_SECONDS``. A path whose filesystem does not answer in time (a network share that went away) is
    (False, None): without this, every pin, list and ``--repo`` waited on it as long as the system did, and
    ``os.path`` calls cannot be interrupted (found in a review). Its daemon thread is left behind, and no second one
    is started for that path while it still waits: another command waits for that same thread, and a late answer (a
    disk that was waking up) counts from the moment it arrives."""
    out, workers, now = {}, [], time.monotonic()
    for path in dict.fromkeys(paths):
        failed, (worker, box) = _slow.get(path), _live.get(path) or (None, [])
        lately = failed is not None and now - failed < _SLOW_FOR_SECONDS
        if lately and not box:
            out[path] = (False, None)
            continue
        if worker is None or not (worker.is_alive() or (lately and box)):  # an old late answer is asked again
            box = []

            def run(path=path, box=box):
                try:
                    box.append((os.path.isdir(path), os.path.normcase(os.path.realpath(path))))
                except (OSError, ValueError):
                    box.append((False, None))
            worker = threading.Thread(target=run, name="foreman-probe", daemon=True)
            worker.start()
            _live[path] = (worker, box)
        workers.append((path, worker, box))
    end = time.monotonic() + PROBE_SECONDS
    for path, worker, box in workers:
        worker.join(max(0.0, end - time.monotonic()))
        if box:
            out[path] = box[0]
            _slow.pop(path, None)
        else:
            out[path] = (False, None)
            _slow[path] = time.monotonic()
    return out


def _same_place(path: str, probed: Optional[dict] = None) -> str:
    """Equal for two spellings of one directory: through a link, or on Windows under a folder's short name
    (``RUNNER~1``). Only for telling Foreman's own entries apart; a path a command names is matched as text. A path
    whose filesystem does not answer is compared as text. ``probed`` is a ``_probe_all`` result to read from."""
    if probed is None or path not in probed:
        probed = _probe_all([path])
    real = probed[path][1]
    return real if real else os.path.normcase(os.path.normpath(path))


def _add_recent(root: str, pin_keys: Optional[tuple]) -> None:
    probed = _probe_all([root] + recent())  # outside the lock: a slow filesystem never holds other commands
    with _lock:
        data, now = _load_store(), time.time()
        if pin_keys is not None:
            data["pins"] = {k: v for k, v in data["pins"].items() if (v.get("at") or 0) + PIN_TTL_SECONDS > now}
            data["pins"][_session(pin_keys)] = {"path": root, "at": now}
        here = _same_place(root, probed)
        data["recent"] = [root] + [r for r in data["recent"] if _same_place(r, probed) != here]
        data["recent"] = data["recent"][:MAX_RECENT]
        _save_store(data)


def pin(root: str, keys: tuple = ()) -> None:
    _add_recent(root, keys)
    from . import panel_api
    panel_api.notify_changed()  # the strip and the pane say which repository Foreman acts on


def recent() -> list:
    with _lock:
        return list(_load_store()["recent"])


def remember(root: str) -> None:
    """Add ``root`` to the recently used repositories without pinning it for any session."""
    _add_recent(root, None)


# ─── --repo: a repository named in the command, only one Foreman already knows ───

_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REMOTE_NAME = re.compile(r"[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def remote_names(root: str) -> set:
    """``owner/name`` (lower case) of every remote of ``root``, read from the local git config: no network."""
    out = Repo(root, budget=5).try_git("remote", "-v") or ""
    names = set()
    for line in out.splitlines():
        parts = line.split()
        m = _REMOTE_NAME.search(parts[1]) if len(parts) >= 2 else None
        if m:
            names.add(m.group(1).lower())
    return names


REPO_USAGE = "Usage: --repo <owner/name or path of a repository you used with /foreman use>"
UNCLOSED = "Foreman: a quote in the command is not closed; put the whole path in one pair of quotes."


def read_word(text: str, i: int = 0) -> tuple:
    """(one word of a command typed in a chat, where it ends, whether it was quoted or escaped, a problem or None),
    read from ``text[i:]`` as a POSIX shell reads a word, for a path: whitespace ends it outside quotes; '…' is
    literal; in "…" a backslash escapes only ``"`` and ``\\``; outside quotes a backslash escapes only whitespace,
    a quote or a backslash, so a Windows path keeps its backslashes. Spaces inside quotes are kept as typed. A quote
    that is never closed is a problem, never read as text that swallows what follows."""
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    out, quoted = [], False
    while i < n and not text[i].isspace():
        c = text[i]
        if c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                return "", n, True, UNCLOSED
            out.append(text[i + 1:end])
            quoted, i = True, end + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\':
                    i += 1
                out.append(text[i])
                i += 1
            if i >= n:
                return "", n, True, UNCLOSED
            quoted, i = True, i + 1
        elif c == "\\" and i + 1 < n and (text[i + 1].isspace() or text[i + 1] in "\"'\\"):
            out.append(text[i + 1])
            quoted, i = True, i + 2
        else:
            out.append(c)
            i += 1
    return "".join(out), i, quoted, None


def read_words(text: str) -> tuple:
    """(the words of ``text`` as ``read_word`` reads them, whether any was quoted or escaped, a problem or None)."""
    words, quoted, i, text = [], False, 0, text or ""
    while text[i:].strip():
        word, i, q, problem = read_word(text, i)
        if problem:
            return words, quoted, problem
        words.append(word)
        quoted = quoted or q
    return words, quoted, None


def take_repo_option(args) -> tuple:
    """(the words without ``--repo X``, X or None, a usage problem or None), from the command as typed. X is read
    with quotes (``--repo "/a  path/x"`` keeps its spaces as typed); the other words are split at whitespace as
    before, so an apostrophe in a note is still text. A list of words is read without quotes."""
    if not isinstance(args, str):
        out, value, i = [], None, 0
        while i < len(args):
            w = args[i]
            if w == "--repo":
                if i + 1 >= len(args):
                    return list(args), None, REPO_USAGE
                value, i = args[i + 1], i + 2
                continue
            if w.startswith("--repo="):
                value, i = w[len("--repo="):], i + 1
                continue
            out.append(w)
            i += 1
        return out, value, None
    text, out, value, i = args, [], None, 0
    while text[i:].strip():
        while text[i].isspace():
            i += 1
        j = i
        while j < len(text) and not text[j].isspace():
            j += 1
        w = text[i:j]
        if w == "--repo" or w.startswith("--repo="):
            start = i + len("--repo=") if w.startswith("--repo=") else j
            if (w == "--repo" and not text[start:].strip()) or w == "--repo=":
                return out, None, REPO_USAGE  # `--repo=` with nothing after `=` never takes the next word
            value, i, _quoted, problem = read_word(text, start)
            if problem:
                return out, None, problem
            if not value.strip():
                return out, None, REPO_USAGE
            continue
        out.append(w)
        i = j
    return out, value, None


def _on_the_line(path: str) -> Optional[str]:
    """``path`` when a change on the pipeline is in that very folder and it still is a repository, else None: the pane
    draws a card for each of those, and opening one names its folder. Compared as text before anything is opened.
    Never by ``owner/name``: a card is there because the agent ran git in that folder, and a clone's remote says
    whatever its config says, so it must not decide which clone a name means."""
    from . import pipeline
    wanted = os.path.normcase(os.path.normpath(path))
    for item in pipeline.snapshot()["items"]:
        root = item.get("root")
        if not isinstance(root, str) or not os.path.isabs(root) or os.path.normcase(os.path.normpath(root)) != wanted:
            continue
        found = detector.find_repo(root) if _probe_all([root])[root][0] else None
        return os.path.normpath(found) if found and _same_place(found) == _same_place(root) else None
    return None


def known_repository(value: str, here: Optional[str] = None) -> tuple:
    """(root, None) for ``--repo <value>``, else (None, the reason). Only a repository Foreman already knows counts:
    one of the recently used ones (``/foreman use`` adds it), matched by its path or by its remote's
    ``owner/name``; or ``here``, the repository the same command would act on without ``--repo``; or, by its whole path
    only, one with a change on Foreman's own line (``_on_the_line``). A command that arrives from a chat can never
    point Foreman at any other directory."""
    here = here or (CHAT.get() or (None,))[0]
    value = (value or "").strip().strip('"').strip("'")
    known, spellings = [], {}  # a root as git gives it, and also as it was pinned (8.3 names, symlinked temp dirs)
    remembered = recent()
    probed = _probe_all(remembered)
    for r in remembered:
        if probed[r][0]:
            root = detector.find_repo(r)
            if root:
                known.append(os.path.normpath(root))
                for spelt in (r, root):
                    spellings[os.path.normcase(os.path.normpath(spelt))] = os.path.normpath(root)
    refuse = ("Foreman: `--repo %s` is not a repository Foreman knows on this machine. Pin it once with "
              "`/foreman use <path>` where it lives; then `--repo` can name it." % trim(value, 60))
    silent = sum(1 for r in remembered if r in _slow)
    if silent:
        refuse += (" %d remembered repositor%s did not answer in time (a disk waking up, a network share): if it is "
                   "one of them, try again in a moment." % (silent, "y" if silent == 1 else "ies"))
    if not value:
        return None, refuse
    path = os.path.expanduser(value)
    if os.path.isabs(path):  # compared as text first: a typed path is never opened unless it is a known root
        match = spellings.get(os.path.normcase(os.path.normpath(path)))
        if not match and here and _same_place(path) == _same_place(here):
            match = here
        match = match or _on_the_line(path)
        return (match, None) if match else (None, refuse)
    if not _REPO_NAME.match(value):
        return None, refuse
    places: dict = {}  # one repository, however many ways it was remembered
    for k in known:
        places.setdefault(_same_place(k), k)
    matches = [k for k in places.values() if value.lower() in remote_names(k)]
    if here and value.lower() in remote_names(here):
        return here, None  # the chat's own clone or worktree, before another one of the same remote
    if len(matches) > 1:
        return None, ("Foreman: several known repositories have the remote %s; use `--repo <path>` instead: %s"
                      % (detector.one_line(value), detector.one_line(", ".join(matches))))
    return (matches[0], None) if matches else (None, refuse)


def root_for(args: str, keys: tuple = (), platform: Optional[str] = None) -> tuple:
    """(the words without ``--repo X``, the repository root or None, the problem text or None): ``--repo`` through
    the validated resolver (only a repository Foreman already knows), else the session's repository."""
    words, repo_arg, problem = take_repo_option(args or "")
    if problem:
        return words, None, problem
    if repo_arg is not None:
        root, problem = known_repository(repo_arg)
        return words, root, problem
    root, _how_ = resolve(keys, platform)
    return words, root, None if root else _no_repository()


def _repo_suffix(args: str) -> str:
    """`` --repo X`` when the command named one, so a hint Foreman prints can be run as it is: X exactly as it was
    read, quoted so ``read_word`` reads it back the same. Nothing when it cannot be shown that way (a control or
    invisible character, or both kinds of quote with a backslash): the hint is then the command without it."""
    _words, value, _problem = take_repo_option(args or "")
    if not value or detector.printable(value) != value:
        return ""
    if not re.search(r"[\s\"'\\]", value):
        return " --repo %s" % value
    if '"' not in value and "\\" not in value:
        return ' --repo "%s"' % value
    if "'" not in value:
        return " --repo '%s'" % value
    return ""


def resolve(keys: tuple = (), platform: Optional[str] = None) -> tuple:
    """(repository root, how it was chosen): the repository pinned for this session, else the first of Foreman's
    usual candidates (gate.locate) inside a repository; (None, None) when nothing qualifies."""
    found, noted = _resolve(keys, platform), ACTED.get()
    if noted is not None and found[0]:
        noted.append(found)
    return found


def _resolve(keys: tuple, platform: Optional[str]) -> tuple:
    chat = CHAT.get()
    if chat is not None:  # never guessed again from outside the chat
        return chat[:2]
    p = pinned(keys)
    if p and os.path.isdir(p):
        root = detector.find_repo(p)
        if root:
            return root, PINNED
    where, how = gate.locate(*keys, platform=platform)
    if where:
        root = detector.find_repo(where)
        if root:
            return root, how
    return None, None


def _no_repository() -> str:
    return gate.no_repository_message()


def _how(how: Optional[str]) -> str:
    return gate.HOW.get(how or "", how or "?")


# ─── /foreman use ────────────────────────────────────────────────────────────

def candidates(keys: tuple = (), platform: Optional[str] = None) -> list:
    """(root, why) of repositories worth offering: recently used ones, the repository around each of Foreman's
    candidate directories, and git repositories directly inside them. Never Hermes's own data."""
    homes, seen, out = gate.hermes_homes(), set(), []

    def add(root: Optional[str], why: str):
        if not root:
            return
        key = _same_place(root)
        if key in seen or gate._hermes_data(root, root, homes):
            return
        seen.add(key)
        out.append((os.path.normpath(root), why))

    deadline, remembered = time.monotonic() + 15, recent()
    probed = _probe_all(remembered)
    for r in remembered:
        if probed[r][0]:
            try:
                add(detector.find_repo(r, deadline=deadline), "recent")
            except GitError:
                break
    chat = CHAT.get()  # outside the chat Hermes answers with the profile's folder: the chat's is the one that counts
    around = gate.cwd_candidates(*keys, platform=platform) if chat is None else [(chat[2], gate.SESSION)] if chat[2] else []
    for path, how in around:
        try:
            add(detector.find_repo(path, deadline=deadline), "around " + _how(how))
        except GitError:
            break
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name.lower())[:300]
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir() and not e.name.startswith(".") and os.path.exists(os.path.join(e.path, ".git")):
                    add(e.path, "inside " + path)
            except OSError:
                continue
            if len(out) >= 15:
                return out
    return out[:15]


def _asker():
    """Hermes's documented ``ctx.ask_choice``, or None where nobody could answer it: an older Hermes, or a command
    that a Desktop window is waiting for (``running.may_ask``)."""
    from . import running
    ask = getattr(_CTX, "ask_choice", None)
    return running.asker(ask) if callable(ask) and running.may_ask() else None


MAX_OFFERED = 9


def ask_repository(typed: str, plain: str, again: Callable[[], str], keys: tuple, platform: Optional[str]) -> str:
    """A command that could not tell its repository asks which one and goes on, instead of stopping: with Hermes's own
    question where it can be answered, else with a ``running.Choice`` (Desktop draws it as buttons; anywhere,
    ``/foreman use <number>`` answers it). ``plain``, the message without a question, when there is none to offer."""
    from . import running
    options = candidates(keys, platform)[:MAX_OFFERED]
    if not options:
        return plain
    # A messaging chat may be a group: there a repository is its folder and the one around it, never the whole path.
    names = _short_names([root for root, _why in options]) \
        if platform not in (None, "", "local", "cli", "tui", "desktop") else {}

    def said(root: str) -> str:
        return names.get(root) or detector.one_line(root)
    shown = detector.one_line("/foreman " + typed, 120).strip()
    question = "Which repository is `%s` for?" % shown
    ask = _asker()
    if ask is not None:
        picked = _pick(ask, question, options, None, names)
        if picked:
            pin(picked, keys)
            return "%s\n\n%s" % (_using(picked, said), again())
    lines = [question + " This chat is not in one."]
    for i, (root, why) in enumerate(options, 1):
        lines.append("  %d. %s" % (i, said(root)))
        if not names:  # why may name a path
            lines.append("     %s" % trim(why, WIDTH - 20))
    lines.append(wrap("%sype `/foreman use <number>`, or `/foreman use <path>` for another one: Foreman goes on with "
                      "`%s` and remembers the repository for this chat."
                      % ("T" if running.may_ask() else "Pick it in Foreman's pane, or t", shown)))
    return running.Choice("\n".join(lines), typed, [root for root, _why in options], names)


def _short_names(roots: list) -> dict:
    """Each repository by its folder and the one around it, with as many more as it takes for no two to read alike."""
    parts = {root: [p for p in re.split(r"[\\/]", root) if p] for root in roots}
    names, depth = {}, 2
    while True:
        names = {root: detector.one_line("/".join(p[-depth:])) for root, p in parts.items()}
        if len(set(names.values())) == len(names) or depth >= max(len(p) for p in parts.values()):
            return names
        depth += 1


def _using(root: str, said: Callable[[str], str] = detector.one_line) -> str:
    return "Foreman: using %s for this chat." % said(root)


def _pick(ask, question: str, options: list, pinned_at: Optional[str],
          short: Optional[dict] = None) -> Optional[str]:
    """The repository the person picked among ``options``, or None. Two with one name are told apart by their path:
    Hermes takes a typed label as the first choice that has it."""
    short = short or {}
    names = [os.path.basename(root) or root for root, _why in options]
    choices = [{"value": root, "label": detector.one_line(name) if names.count(name) == 1
                else short.get(root) or detector.one_line(root),
                "description": short.get(root) or
                "%s (%s%s)" % (detector.one_line(root), detector.one_line(why), ", pinned now" if pinned_at is not None and
                               pinned_at == _same_place(root) else "")}
               for name, (root, why) in zip(names, options)]
    try:
        picked = ask(question, choices)
    except Exception:
        logger.warning("foreman: ask_choice failed", exc_info=True)
        return None
    return picked if any(picked == root for root, _ in options) else None


def cmd_use(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    arg = args.strip().strip('"').strip("'")
    if arg and not (arg.isdigit() and not os.path.exists(arg)):
        path = os.path.expanduser(arg)
        if not os.path.isabs(path):
            where, _how_ = gate.locate(*keys, platform=platform)
            if not where:
                return "Foreman: give an absolute path: `/foreman use <path>`."
            path = os.path.join(where, path)
        root = detector.find_repo(path) if os.path.exists(path) else None
        if not root:
            return "Foreman: %s is not inside a git repository." % detector.one_line(os.path.normpath(path))
        pin(root, keys)
        return _pinned_message(root)
    options = candidates(keys, platform)
    if not options:
        return "Foreman found no repository to offer here. Pin one with `/foreman use <path>`."
    current = pinned(keys)
    if arg:  # /foreman use 2: the second entry of the list Foreman printed
        n = int(arg)
        if not 1 <= n <= len(options):
            return "Foreman: there is no repository number %d. Run `/foreman use` to list them." % n
        pin(options[n - 1][0], keys)
        return _pinned_message(options[n - 1][0])
    ask = _asker()
    picked = None
    pinned_at = _same_place(current) if current else None
    if callable(ask):
        picked = _pick(ask, "Which repository should Foreman use in this session?", options, pinned_at)
    if picked:
        pin(picked, keys)
        return _pinned_message(picked)
    lines = ["Foreman: repositories you can pin for this session:"]
    for i, (root, why) in enumerate(options, 1):
        mark = "  <- pinned now" if pinned_at is not None and pinned_at == _same_place(root) else ""
        lines.append("  %d. %s" % (i, detector.one_line(root)))
        lines.append("     %s%s" % (trim(why, WIDTH - 20), mark))
    lines.append("Type `/foreman use <number>` or `/foreman use <path>`.")
    from . import running
    if ask is None and keys and not running.may_ask():  # a Desktop window: the list is buttons there
        return running.Choice("\n".join(lines), None, [root for root, _why in options[:MAX_OFFERED]])
    return "\n".join(lines)


def _pinned_message(root: str) -> str:
    return ("Foreman: pinned %s for this session. `/foreman` shows its board; `/foreman use` picks another."
            % detector.one_line(root))


# ─── GitHub snapshot ─────────────────────────────────────────────────────────

def snapshot(root: str) -> dict:
    """The repository's name, open pull requests and open issues, from three read-only gh calls in parallel."""
    calls = {
        "repo": ["repo", "view", "--json", "nameWithOwner,defaultBranchRef"],
        "prs": ["pr", "list", "--state", "open", "--limit", "50", "--json", PR_FIELDS],
        "issues": ["issue", "list", "--state", "open", "--limit", "100", "--json", ISSUE_FIELDS],
    }
    results, errors = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(contextvars.copy_context().run, gh_json, args, root) for name, args in calls.items()}
        for name, fut in futures.items():
            try:
                results[name] = fut.result()
            except GhError as e:
                errors.append(e)
    if errors:
        raise next((e for e in errors if e.missing), errors[0])
    repo = results["repo"] if isinstance(results["repo"], dict) else {}
    return {"name": repo.get("nameWithOwner") or "",
            "default_branch": (repo.get("defaultBranchRef") or {}).get("name") or "",
            "prs": _by_update(results["prs"] if isinstance(results["prs"], list) else []),
            "issues": _by_update(results["issues"] if isinstance(results["issues"], list) else [])}


def _local_has_github(root: str) -> Optional[str]:
    """A reason GitHub cannot be used, found without the network: no remote at all."""
    repo = Repo(root, budget=5)
    remotes = repo.try_git("remote")
    return None if remotes else repo.timed_out or "this repository has no remote"


# ─── Verdicts ────────────────────────────────────────────────────────────────

def _split(findings: list, repo_root: str, record: bool = True, branch: str = "") -> tuple:
    """(blockers, marked and waiting for a person, allowed by the person) as dicts; waiting ones are recorded, unless
    ``record`` is False (what the pane reads writes nothing)."""
    findings = grants.with_denials(gate._dedupe(findings), repo_root)
    blockers = [f for f in findings if not f.allowed]
    marked = [f for f in findings if f.allowed and not grants.is_granted(f.fingerprint, repo_root)]
    granted = [f for f in findings if f.allowed and grants.is_granted(f.fingerprint, repo_root)]
    if marked and record:
        try:
            grants.record_pending(marked, repo_root, branch)
        except Exception:
            logger.warning("foreman: cannot record pending findings", exc_info=True)
    return ([f.to_dict() for f in blockers], [f.to_dict() for f in marked], [f.to_dict() for f in granted])


_OID = re.compile(r"[0-9a-f]{40}")


def _base_rev(repo: Repo, base_name: str) -> tuple:
    """(revision, label) of a pull request's base branch in the local clone, or (None, None)."""
    for ref in ("refs/remotes/origin/%s" % base_name, "refs/heads/%s" % base_name):
        if base_name and repo.try_git("rev-parse", "--verify", "-q", ref + "^{commit}"):
            return ref, ref.replace("refs/remotes/", "").replace("refs/heads/", "")
    return None, None


def pr_base(repo: Repo, v: dict, base_oid: str) -> tuple:
    """(revision, label) of the base of the pull request in ``v``: GitHub's own commit when the clone has it, else the
    clone's branch of that name, noted in ``v``. (None, None) without either."""
    if _OID.fullmatch(base_oid) and repo.try_git("cat-file", "-e", base_oid + "^{commit}") is not None:
        return base_oid, v["base"]  # GitHub's base, exactly
    base_rev, base_label = _base_rev(repo, v["base"])
    if base_rev:
        v["notes"].append("GitHub's latest `%s` is not in the local clone; the check command was read from "
                          "the local `%s`, which may be older." % (v["base"], base_label))
    return base_rev, base_label


def inspect_here(repo: Repo, v: dict, base_rev: str, base_label: str, record: bool = True) -> bool:
    """The full check of the pull request in ``v`` on the clone's own commits, history included; False, and nothing in
    ``v``, when the clone does not have them."""
    oid, root = v["head_oid"], v["repo"]
    if not base_rev or repo.try_git("cat-file", "-e", oid + "^{commit}") is None:
        return False
    merge_base = repo.try_git("merge-base", oid, base_rev)
    if not merge_base:
        return False
    report = detector.scan_range(repo, merge_base, oid, scope="pull request", base_label=base_label, sarif_at_head=True)
    v["how"], v["merge_base"] = "local", merge_base
    v["blockers"], v["marked"], v["allowed_by_user"] = _split(report.findings, root, record)
    v["check"] = report.check
    v["errors"] = list(dict.fromkeys(report.errors))
    v["sarif_notes"] = [n.to_dict() for n in report.notes]
    v["verdict"] = verdict_of(v["blockers"], v["errors"], v["marked"])
    return True


def pr_verdict(root: str, number: int, record: bool = True) -> dict:
    """Foreman's verdict for pull request ``number``: from the local commits when the clone has its head (the full
    check, history included), else from GitHub's diff without touching the working tree."""
    v = {"kind": "pr", "number": number, "verdict": "UNKNOWN", "notes": [], "blockers": [], "marked": [],
         "allowed_by_user": [], "repo": root}
    try:
        view = gh_json(["pr", "view", str(number), "--json", VIEW_FIELDS], root)
    except GhError as e:
        v["error"], v["missing"] = e.reason, e.missing
        return v
    if not isinstance(view, dict):
        v["error"] = "gh returned no pull request"
        return v
    name = _repo_of_url(view.get("url", ""))
    v.update(title=view.get("title") or "", url=view.get("url") or "", name=name, state=view.get("state") or "",
             draft=bool(view.get("isDraft")), head=view.get("headRefName") or "", base=view.get("baseRefName") or "",
             head_oid=view.get("headRefOid") or "", closes=closing_refs(view, name), fork=bool(view.get("isCrossRepository")),
             mergeable=str(view.get("mergeable") or "UNKNOWN").upper(),
             conflicts=str(view.get("mergeable") or "").upper() == "CONFLICTING")
    v["ci"] = ci_summary(view.get("statusCheckRollup"), conflicting=v["conflicts"])
    repo = Repo(root, budget=BOARD_BUDGET_SECONDS)
    oid = v["head_oid"]
    if not _OID.fullmatch(oid):
        v["error"] = "GitHub did not give the pull request's head commit"
        return v
    base_oid = v["base_oid"] = view.get("baseRefOid") or ""
    try:
        base_rev, base_label = pr_base(repo, v, base_oid)
        if inspect_here(repo, v, base_rev, base_label, record):
            return v
        try:
            diff = gh(["pr", "diff", str(number), "--color", "never"], root, timeout=GH_DIFF_TIMEOUT)
        except GhError as e:
            v["error"] = "cannot read the pull request's diff: %s" % e.reason
            return v
        try:  # the diff must belong to the commit that a merge would pin
            again = gh_json(["pr", "view", str(number), "--json", "headRefOid"], root)
        except GhError as e:
            v["error"] = "cannot confirm the pull request's head: %s" % e.reason
            return v
        if not isinstance(again, dict) or again.get("headRefOid") != oid:
            v["error"] = "the pull request changed while Foreman read it; run the command again"
            return v
        name_status = detector.name_status_from_diff(diff)
        listed = {p for row in name_status.splitlines() for p in row.split("\t")[1:]}
        # Every file GitHub lists counts, even if the diff text did not show it.
        extra = ["%s\t%s" % ("D" if f.get("changeType") == "DELETED" else "M", f["path"])
                 for f in view.get("files") or []
                 if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"] not in listed]
        name_status = "\n".join([name_status] + extra) if extra else name_status
        messages = "\n".join("%s\n%s" % (c.get("messageHeadline") or "", c.get("messageBody") or "")
                             for c in view.get("commits") or [] if isinstance(c, dict))
        reports = detector._config_sarif_paths(detector.config_at(repo, base_rev)) if base_rev else []
        v["errors"] = ["could not read the SARIF report %s named in %s: the pull request's head is not in the local "
                       "clone (fetch it)" % (p, detector.CONFIG_FILE) for p in reports]
        if base_rev:
            check = detector.check_command_at(repo, base_rev)
            # GitHub's diff is against the merge-base: a file is rebuilt from that base's blob (its `index` line)
            # when the clone has it, or from the base's tip only when the tip holds that same blob; else an error.
            findings = detector.findings_from_diff(diff, name_status, check=check, base_is_file=repo.is_file_at(base_rev),
                                                   base_text=lambda p: repo.show(base_rev, p), messages=messages,
                                                   deadline=repo.deadline, blob_text=repo.blob, errors=v["errors"],
                                                   base_blob=lambda p: repo.try_git("rev-parse", "--verify", "-q",
                                                                                    "%s:%s" % (base_rev, p)))
            v["check"] = check
        else:
            findings = detector.findings_from_diff(diff, name_status, messages=messages, deadline=repo.deadline,
                                                   blob_text=repo.blob, errors=v["errors"])
            v["errors"].append("the base branch `%s` is not in the local clone, so the check it configures could "
                               "not be read (fetch it and run `/foreman verdict %d` again)" % (v["base"], number))
        # GitHub answers "Binary files differ" for a file whose attributes say it has no diff, and a pull request
        # can set those itself: nothing was read of such a file, so the verdict says so instead of passing it.
        unread = detector.unread_in_diff(diff, [p for row in name_status.splitlines() for p in row.split("\t")[1:]])
        if unread:
            v["errors"].append("could not read %s: GitHub's diff shows no text for %s (fetch the pull request and "
                               "run `/foreman verdict %d` again)" % (", ".join(unread[:5]) + (
                                   " and %d more" % (len(unread) - 5) if len(unread) > 5 else ""),
                                   "it" if len(unread) == 1 else "them", number))
        v["notes"].append("Inspected from GitHub's diff (the head is not in the local clone): a secret added and "
                          "removed again in an earlier commit is not seen. Fetch the branch and run `/foreman "
                          "verdict %d` again for the full check." % number)
        v["how"], v["diff"] = "remote", diff
    except GitError as e:
        v["error"] = str(e)
        return v
    v["blockers"], v["marked"], v["allowed_by_user"] = _split(findings, root, record)
    v["verdict"] = verdict_of(v["blockers"], v.get("errors"), v["marked"])
    return v


def pr_diff(root: str, v: dict) -> str:
    """The unified diff of the pull request ``pr_verdict`` inspected, for exactly the same head: from the local
    commits when it was inspected locally, else the diff GitHub gave (whose head was re-checked)."""
    if v.get("how") == "local" and v.get("merge_base"):
        return Repo(root, budget=BOARD_BUDGET_SECONDS).git("diff", "-M", *detector._DIFF_OPTS, v["merge_base"],
                                                           v["head_oid"])
    if isinstance(v.get("diff"), str):
        return v["diff"]
    raise GhError("the pull request's diff was not read")


def _branch_rev(repo: Repo, branch: str) -> Optional[str]:
    # A branch fetched but never checked out exists only as origin/<name>, as `/foreman review <branch>` accepts.
    return next((r for r in ("refs/heads/" + branch, "refs/remotes/origin/" + branch, "refs/remotes/" + branch, branch)
                 if repo.try_git("rev-parse", "--verify", "-q", r + "^{commit}")), None)


def branch_verdict(root: str, branch: str, keys: tuple = (), record: bool = True) -> dict:
    """Foreman's verdict for a local branch (the current one includes the uncommitted changes)."""
    from . import commands
    repo = Repo(root, budget=BOARD_BUDGET_SECONDS)
    current = repo.branch()
    if not branch or branch == current:
        v = commands.verdict(root, *keys, record=record)
        v.update(kind="branch", name_branch=current, current=True,
                 head_oid=repo.try_git("rev-parse", "--verify", "-q", "HEAD^{commit}") or "")
        return v
    v = {"kind": "branch", "name_branch": branch, "repo": root, "current": False, "notes": [], "blockers": [],
         "marked": [], "allowed_by_user": [], "verdict": "UNKNOWN"}
    if branch.startswith("-"):
        v["error"] = "`%s` is not a branch name" % branch
        return v
    rev = _branch_rev(repo, branch)
    if not rev:
        v["error"] = "no branch or commit named `%s` in %s" % (branch, root)
        return v
    try:
        base, label = repo.base_ref(rev)
        if not base:
            v["error"] = "`%s` has no base branch (no main or master to compare with)" % branch
            return v
        report = detector.scan_range(repo, base, rev, scope="branch", base_label=label, sarif_at_head=True)
    except GitError as e:
        v["error"] = str(e)
        return v
    count = repo.try_git("rev-list", "--count", "%s..%s" % (base, rev))
    v.update(base=label, commits_ahead=int(count) if count and count.isdigit() else None, check=report.check,
             head_oid=repo.try_git("rev-parse", "--verify", "-q", rev + "^{commit}") or "")
    v["blockers"], v["marked"], v["allowed_by_user"] = _split(report.findings, root, record, branch)
    v["errors"] = list(dict.fromkeys(report.errors))
    v["sarif_notes"] = [n.to_dict() for n in report.notes]
    v["verdict"] = verdict_of(v["blockers"], v["errors"], v["marked"])
    return v


def wrap(text: str, indent: str = "", first: str = "") -> str:
    """``text`` folded at the board's width: ``first`` starts the first line, ``indent`` the others."""
    return textwrap.fill(" ".join(detector.printable(str(text)).split()), width=WIDTH, initial_indent=first, subsequent_indent=indent,
                         break_long_words=False, break_on_hyphens=False)


def _reason(d: dict) -> str:
    return "%s\n%s" % (wrap("%s — %s" % (d["location"], d["message"]), "      ",
                            "  [%s] " % detector.one_line(d["rule"], 60)),
                       wrap(d["fix"], "      ", "      fix: "))


def _reasons(v: dict) -> list:
    lines = []
    if v.get("blockers"):
        lines.append("Reasons:")
        lines += [_reason(d) for d in v["blockers"][:MAX_LISTED_REASONS]]
        if len(v["blockers"]) > MAX_LISTED_REASONS:
            lines.append("  ... and %d more" % (len(v["blockers"]) - MAX_LISTED_REASONS))
    if v.get("marked"):
        lines.append(wrap("Marked `%s` by the agent, waiting for you (`/foreman allow <id>` if you agree):" % MARKER))
        lines += [wrap("%s — %s (id %s)" % (d["location"], d["message"], d["id"]), "      ",
                       "  [%s] " % detector.one_line(d["rule"], 60)) for d in v["marked"]]
    if v.get("allowed_by_user"):
        lines.append("Allowed by you:")
        lines += [wrap("%s — %s (id %s)" % (d["location"], d["message"], d["id"]), "      ",
                       "  [%s] " % detector.one_line(d["rule"], 60)) for d in v["allowed_by_user"]]
    if v.get("errors"):
        lines.append("Could not inspect (INCOMPLETE is not a pass):")
        lines += [wrap(e, "    ", "  - ") for e in v["errors"]]
    notes = sarif_notes(v)
    if notes:
        lines.append(wrap(notes))
    return lines


def sarif_notes(v: dict) -> str:
    """One compact line for the non-blocking SARIF notes of a verdict, or ""."""
    notes = v.get("sarif_notes")
    if notes is None:  # the current branch's verdict (commands.verdict) keeps them under "notes"
        notes = [n for n in v.get("notes") or [] if isinstance(n, dict)]
    if not notes:
        return ""
    shown = "; ".join("%s: %s" % (n.get("location"), n.get("message")) for n in notes[:2])
    return "SARIF: %d note(s), not blocking: %s%s" % (len(notes), shown,
                                                       " (+%d more)" % (len(notes) - 2) if len(notes) > 2 else "")


def format_pr_verdict(v: dict) -> str:
    n = v["number"]
    if v.get("error"):
        lines = ["Foreman cannot give a verdict for PR #%d: %s." % (n, detector.one_line(v["error"]).rstrip("."))]
        if v.get("missing"):
            lines.append("`/foreman verdict <branch>` still works on local branches.")
        return "\n".join(lines)
    open_pr = not v.get("state") or v["state"] == "OPEN"
    hold = not_ready(v) if open_pr else []
    head = "Foreman verdict for PR #%d: %s" % (n, v["verdict"])
    if v["verdict"] == "CLEAN" and open_pr:
        head += " — but not mergeable yet" if hold else " — ready to merge"
    lines = [head, "  " + trim(v.get("title"), WIDTH - 2)]
    facts = ["%s -> %s" % (v.get("head") or "?", v.get("base") or "?")]
    if v.get("draft"):
        facts.append("draft")
    if v.get("conflicts"):
        facts.append("conflicts")
    if v.get("state") and v["state"] != "OPEN":
        facts.append(trim(v["state"], 20).lower())
    lines.append("  " + trim(" · ".join(facts), WIDTH - 2))
    ci = str(v.get("ci") or "CI unknown")
    lines.append("  CI: %s" % (ci[3:] if ci.startswith("CI ") else ci))
    lines.append("  Closes: %s" % (trim(", ".join(v.get("closes") or []), WIDTH - 11) or "no issue"))
    lines += _reasons(v)
    if v["verdict"] == "CLEAN":
        lines.append("No skipped, deleted or moved tests, no change to the check, no secrets.")
    if hold and v["verdict"] == "CLEAN":
        lines.append("Not mergeable yet:")
        lines += [wrap(h, "    ", "  - ") for h in hold]
    lines += [wrap(note, "  ", "Note: ") for note in v.get("notes") or []]
    if not open_pr:
        pass
    elif v["verdict"] == "CLEAN" and not hold:
        caution = "" if v.get("ci") == "CI passing" else " Look at the CI first (%s)." % v.get("ci")
        lines.append(wrap("`/foreman merge %d` (squash; add --merge or --rebase to change), or `/foreman reject %d "
                          "<note>`.%s" % (n, n, caution), "  ", "Next: "))
    elif v["verdict"] == CLEAN:
        lines.append(wrap("fix what is listed above, then `/foreman verdict %d` again." % n, "  ", "Next: "))
    elif v["verdict"] == NEEDS_OK:
        lines.append(wrap("`/foreman allow <id>` for each marked finding you agree with, then `/foreman verdict %d` "
                          "again; or `/foreman reject %d [note]`." % (n, n), "  ", "Next: "))
    elif v["verdict"] == INCOMPLETE:
        lines.append(wrap("fix what could not be inspected, then `/foreman verdict %d` again." % n, "  ", "Next: "))
    else:
        lines.append(wrap("`/foreman reject %d [note]` posts these reasons on the pull request." % n, "  ", "Next: "))
    return "\n".join(lines)


def not_ready(v: dict) -> list:
    """Why GitHub cannot merge the pull request now, with what to do; [] when it can. Foreman's own CLEAN or
    BLOCKED is separate: this is the pull request's state on GitHub."""
    return [text for _kind, text in holds(v)]


def holds(v: dict) -> list:
    """``not_ready`` as (draft, conflicts or github; its text)."""
    out = []
    base = v.get("base") or "the base branch"
    if v.get("draft"):
        out.append(("draft", "it is a draft: mark it ready for review (`gh pr ready %d`)." % v["number"]))
    if v.get("mergeable") == "CONFLICTING":
        out.append(("conflicts", "it conflicts with %s: update the branch (merge or rebase %s into it, resolve, push)."
                    % (base, base)))
    elif v.get("mergeable") not in ("MERGEABLE",):
        out.append(("github", "GitHub is still working out whether it can be merged: try again in a moment."))
    return out


def format_branch_verdict(v: dict, pr: Optional[dict] = None, gh_note: str = "") -> str:
    branch = detector.one_line(v.get("name_branch") or v.get("branch") or "?")
    if v.get("verdict") in ("NO_REPOSITORY", "ERROR") or v.get("error"):
        return "Foreman cannot give a verdict for `%s`: %s" % (branch, detector.one_line(v.get("error") or
                                                                                         v.get("message", "")))
    lines = ["Foreman verdict for branch %s: %s" % (branch, v["verdict"])]
    if v.get("base"):
        ahead = v.get("commits_ahead")
        lines.append("  vs %s%s%s" % (detector.one_line(v["base"]), "" if ahead is None else ", %d commit(s) ahead" % ahead,
                                      ", with the uncommitted changes" if v.get("current") else ""))
    else:
        lines.append("  no base branch found; only uncommitted changes are checked")
    if pr:
        lines.append("  PR #%s · %s · closes %s" % (pr.get("number"), ci_summary(pr.get("statusCheckRollup")),
                                                     trim(", ".join(closing_refs(pr)), WIDTH - 30) or "no issue"))
    elif gh_note:
        lines.append("  " + detector.one_line(gh_note))
    lines += _reasons(v)
    if v["verdict"] == "CLEAN":
        lines.append("No skipped, deleted or moved tests, no change to the check, no secrets.")
    return "\n".join(lines)


# ─── The board ───────────────────────────────────────────────────────────────

def _verdict_word(v: dict) -> str:
    """The verdict with its count: BLOCKED 2, NEEDS YOUR OK 1, INCOMPLETE, CLEAN."""
    word = v.get("verdict") or "?"
    if word == BLOCKED:
        return "BLOCKED %d" % len(v.get("blockers") or [])
    if word == NEEDS_OK:
        return "NEEDS YOUR OK %d" % len(v.get("marked") or [])
    return word


def _branch_line(v: dict) -> str:
    if v.get("verdict") in ("ERROR", "NO_REPOSITORY"):
        return "Branch: could not be checked (%s)" % trim(v.get("message", ""), 50)
    facts = []
    base_tail = str(v.get("base") or "").rsplit("/", 1)[-1]
    if v.get("base") and base_tail == v.get("branch") and not v.get("commits_ahead"):
        facts.append("the base branch")
    elif v.get("base"):
        facts.append("vs %s" % trim(v["base"], 40))
        if v.get("commits_ahead") is not None:
            facts.append("%d ahead" % v["commits_ahead"])
    else:
        facts.append("no base branch")
    facts.append("%d uncommitted" % v.get("uncommitted_files", 0))
    facts.append(_verdict_word(v))
    return "Branch: %s  %s" % (trim(v.get("branch"), 30), " · ".join(facts))


def local_branches(root: str, deadline: float) -> list:
    """One line per local branch (most recent first): commits ahead of its base and its verdict."""
    repo = Repo(root, deadline=deadline)
    raw = repo.try_git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads")
    names = [n for n in (raw or "").splitlines() if n.strip()]
    lines, shown, skipped, base_label = [], 0, 0, None
    for name in names:
        if shown >= MAX_BRANCHES:
            break
        try:
            base, label = repo.base_ref("refs/heads/" + name)
            if label and (label == name or label.endswith("/" + name)):
                skipped += 1
                continue  # the base branch itself
            shown += 1
            if not base:
                lines.append("  %-28s no base branch" % trim(name, 28))
                continue
            base_label = base_label or label
            count = repo.try_git("rev-list", "--count", "%s..refs/heads/%s" % (base, name))
            report = detector.scan_range(repo, base, "refs/heads/" + name, scope="branch", base_label=label,
                                         sarif_at_head=True)
            findings = grants.with_denials(report.findings, repo.root)
            blockers = [f for f in findings if not f.allowed]
            marked = [f for f in findings if f.allowed and not grants.is_granted(f.fingerprint, repo.root)]
            verdict = _verdict_word({"verdict": verdict_of(blockers, report.errors, marked),
                                     "blockers": blockers, "marked": marked})
            lines.append("  %-28s %4s ahead  %s" % (trim(name, 28), count or "?", verdict))
        except GitTimeout:
            lines.append("  %-28s not checked (out of time)" % trim(name, 28))
            break
        except GitError as e:
            lines.append("  %-28s error: %s" % (trim(name, 28), trim(str(e), 40)))
    if not lines:
        return ["Local branches: none besides the base branch."]
    more = len(names) - shown - skipped
    head = "Local branches (vs %s):" % trim(base_label, 40) if base_label else "Local branches:"
    return [head] + lines + (["  ... and %d more" % more] if more > 0 else [])


def cmd_board(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    from . import commands
    root, how = resolve(keys, platform)
    if not root:
        return _no_repository()
    deadline = time.monotonic() + BOARD_BUDGET_SECONDS
    tip = _tip(root)
    v = commands.verdict(root, *keys)
    reason = _local_has_github(root)
    snap = None
    if reason is None:
        try:
            snap = snapshot(root)
        except GhError as e:
            reason = e.reason
    title = snap["name"] if snap and snap.get("name") else os.path.basename(root)
    lines = ["Foreman board: %s" % trim(title, WIDTH - 15),
             "Repository: %s" % trim_path(root, WIDTH - 12),
             "  (%s)" % trim(_how(how), WIDTH - 4),
             _branch_line(v), ""]
    next_cmds = []
    if snap is None:
        lines.append("GitHub: %s; showing local branches only." % detector.one_line(reason))
        lines += local_branches(root, deadline)
        if v.get("verdict") == "BLOCKED":
            next_cmds.append(("/foreman status", "why the current branch is blocked"))
        next_cmds.append(("/foreman verdict <branch>", "reasons for one branch"))
    else:
        prs, issues, name = snap["prs"], snap["issues"], snap["name"]
        lines.append("Pull requests (%d open):" % len(prs) if prs else "Pull requests: none open.")
        for pr in prs[:MAX_PRS]:
            lines += _pr_lines(pr, name)
        if len(prs) > MAX_PRS:
            lines.append("  ... and %d more (`/foreman prs`)" % (len(prs) - MAX_PRS))
        closed = _closed_numbers(prs, name)
        free = [i for i in issues if i.get("number") not in closed]
        lines.append("")
        lines.append("Issues no open PR closes (%d):" % len(free) if free else "Issues no open PR closes: none.")
        lines += [_issue_line(i) for i in free[:MAX_ISSUES]]
        if len(free) > MAX_ISSUES:
            lines.append("  ... and %d more (`/foreman issues`)" % (len(free) - MAX_ISSUES))
        if prs:
            next_cmds.append(("/foreman verdict %s" % prs[0].get("number"), "clean or blocked, and why"))
        if v.get("verdict") == "BLOCKED":
            next_cmds.append(("/foreman status", "why the current branch is blocked"))
        if free:
            next_cmds.append(("/foreman issues", "every open issue and its PR"))
    try:
        from . import pipeline, reconcile, review
        if v.get("verdict") in (CLEAN, BLOCKED, INCOMPLETE, NEEDS_OK) and v.get("commits_ahead"):
            # the current branch's change, with the verdict just computed (the base branch itself is no change)
            status, detail = pipeline.gate_from_verdict(v)
            pipeline.record_gate(pipeline.local_ref(root), status, detail, "Gate on the board: %s" % detail,
                                 evidence=_branch_evidence(root, v, tip))
        reconcile.look([root])
        first, flow = commands.inbox_lines(snap["name"] if snap and snap.get("name") else
                                           review.slug_of(Repo(root, budget=5)), root)
        lines.insert(0, first)
    except Exception:
        logger.warning("foreman: cannot read the pipeline", exc_info=True)
        flow = []
    if flow:
        lines += [""] + flow
    if v.get("no_tests"):
        lines += ["", wrap(commands.NO_TESTS)]
    if how != PINNED:
        next_cmds.append(("/foreman use", "work on another repository"))
    lines += ["", "Next:"] + ["  %-24s %s" % c for c in next_cmds[:3]]
    return "\n".join(lines)


def _snapshot_or_reason(keys: tuple, platform: Optional[str]) -> tuple:
    root, how = resolve(keys, platform)
    if not root:
        return None, None, _no_repository()
    reason = _local_has_github(root)
    if reason:
        return root, None, ("Foreman: GitHub is not available here: %s. `/foreman` shows the local branches."
                            % detector.one_line(reason))
    try:
        return root, snapshot(root), None
    except GhError as e:
        return root, None, "Foreman: GitHub is not available here: %s. `/foreman` shows the local branches." % e.reason


def cmd_prs(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    root, snap, problem = _snapshot_or_reason(keys, platform)
    if problem:
        return problem
    prs = snap["prs"]
    if not prs:
        return "Foreman: %s has no open pull requests." % detector.one_line(snap["name"] or root)
    lines = ["Open pull requests in %s (%d):" % (detector.one_line(snap["name"] or root), len(prs))]
    for pr in prs[:30]:
        lines += _pr_lines(pr, snap["name"])
    if len(prs) > 30:
        lines.append("  ... and %d more" % (len(prs) - 30))
    lines.append("Next: `/foreman verdict <number>` for one of them.")
    return "\n".join(lines)


def cmd_issues(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    root, snap, problem = _snapshot_or_reason(keys, platform)
    if problem:
        return problem
    issues = snap["issues"]
    if not issues:
        return "Foreman: %s has no open issues." % detector.one_line(snap["name"] or root)
    closed = _closed_numbers(snap["prs"], snap["name"])
    lines = ["Open issues in %s (%d):" % (detector.one_line(snap["name"] or root), len(issues))]
    for i in issues[:30]:
        by = closed.get(i.get("number"))
        lines.append(_issue_line(i, "  <- PR %s" % ", ".join("#%s" % n for n in by) if by else ""))
    if len(issues) > 30:
        lines.append("  ... and %d more" % (len(issues) - 30))
    return "\n".join(lines)


# ─── /foreman verdict ────────────────────────────────────────────────────────

_PR_ARG = re.compile(r"^#?(\d+)[.,;:!?]?$")  # a phone keyboard adds a stray full stop


def _pr_number(token: str) -> Optional[int]:
    m = _PR_ARG.match(token or "")
    if m:
        return int(m.group(1))
    m = re.match(r"^https?://[^/]+/[^/]+/[^/]+/pull/(\d+)/?$", token or "")
    return int(m.group(1)) if m else None


def open_pr_of(root: str, branch: str) -> tuple:
    """(the branch's open pull request or None, what to say when there is none)."""
    reason = _local_has_github(root)
    if reason:
        return None, "GitHub: %s." % reason
    try:
        found = gh_json(["pr", "list", "--head", branch, "--state", "open", "--json", PR_FIELDS + ",baseRefName,isCrossRepository"], root)
    except GhError as e:
        return None, "GitHub: %s." % e.reason
    pr = found[0] if isinstance(found, list) and found and isinstance(found[0], dict) else None
    return pr, "" if pr else "No open pull request for this branch."


def cmd_verdict(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    words, repo_arg, problem = take_repo_option(args)
    if problem:
        return problem
    if repo_arg is not None:
        root, problem = known_repository(repo_arg)
        if problem:
            return problem
    else:
        root, how = resolve(keys, platform)
    if not root:
        return _no_repository()
    target = words[0] if words else ""
    number = _pr_number(target)
    if number is not None:
        reason = _local_has_github(root)
        if reason:
            return ("Foreman cannot give a verdict for PR #%d: %s. `/foreman verdict <branch>` works on local "
                    "branches." % (number, reason))
        v = pr_verdict(root, number)
        _pipeline_pr(root, v)
        return format_pr_verdict(v)
    tip = _tip(root, target)
    v = branch_verdict(root, target, keys)
    _pipeline_branch(root, v, tip)
    pr, note = None, ""
    branch = v.get("name_branch")
    if branch and not v.get("error") and v.get("verdict") not in ("ERROR", "NO_REPOSITORY"):
        pr, note = open_pr_of(root, branch)
    return format_branch_verdict(v, pr, note)


# ─── Merge and reject, through Hermes's terminal tool ────────────────────────

def _terminal(command: str, root: str, timeout: int = MERGE_TIMEOUT) -> tuple:
    """Run ``command`` with Hermes's own terminal tool (``ctx.dispatch_tool``). (state, detail) where state is
    done, denied, waiting, timeout, failed or unavailable."""
    dispatch = getattr(_CTX, "dispatch_tool", None)
    if not callable(dispatch):
        return "unavailable", "Hermes's terminal tool is not reachable from here"
    try:
        raw = dispatch("terminal", {"command": command, "workdir": root, "timeout": timeout})
    except Exception as e:
        logger.warning("foreman: terminal dispatch failed", exc_info=True)
        return "failed", "%s: %s" % (type(e).__name__, e)
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"output": raw}
    if not isinstance(data, dict):
        data = {"output": str(raw)}
    status = str(data.get("status") or "").lower()
    error = str(data.get("error") or "")
    output = str(data.get("output") or "")
    tail = "\n".join(l for l in (output + "\n" + error).strip().splitlines()[-8:])
    exit_code = data.get("exit_code")
    if status in ("blocked", "denied") or "denied" in error.lower():
        return "denied", tail
    if status == "pending_approval" or data.get("approval_pending"):
        return "waiting", tail
    if status == "yielded_to_background":  # Hermes moved a long command to the background: no exit status yet
        return "background", tail
    if status in ("timeout", "timed_out") or "timed out" in error.lower() or exit_code == 124:
        return "timeout", tail
    if exit_code == 0 and not error:
        return "done", tail
    return "failed", ("exit %s: " % exit_code if exit_code not in (None, "") else "") + tail


def _outcome_text(state: str, detail: str, what: str, command: str, left: str = "") -> str:
    """How ``command`` ended. ``left``: what is true when it did nothing, where that is not "nothing was changed"."""
    # gh's and the terminal's words, each line behind "  | ": none of them can read as a line of Foreman's own
    detail = "\n".join(detector.shown_lines(detail)) if state != "unavailable" else detector.one_line(detail)
    if state == "done":
        return "Foreman: %s.%s" % (what, "\n" + detail if detail else "")
    if state == "denied":
        return "Foreman: Hermes's approval denied `%s`; %s.%s" % (command, left or "nothing was changed",
                                                                  "\n" + detail if detail else "")
    if state == "waiting":
        return "Foreman: Hermes is waiting for your approval of `%s`; approve or deny it there." % command
    if state == "background":
        m = re.match(r"gh pr \w+ (\d+)", command)
        check = ("`/foreman verdict %s` shows MERGED when it is done" % m.group(1) if m and " merge " in command
                 else "check the pull request on GitHub")
        return ("Foreman: `%s` is still running (Hermes moved it to the background), so its result is not known yet. "
                "Do not run it again: %s." % (command, check))
    if state == "timeout":
        return ("Foreman: `%s` timed out; check the pull request on GitHub before you try again.%s"
                % (command, "\n" + detail if detail else ""))
    if state == "unavailable":
        return "Foreman: %s, so `%s` was not run. You can run it yourself in a terminal." % (detail, command)
    return "Foreman: `%s` failed; %s.%s" % (command, left or "nothing was changed by Foreman",
                                            "\n" + detail if detail else "")


def _the_pull_request(root: str) -> tuple:
    """(number, None) of the pull request `/foreman merge` means without one: the current branch's, else the only open
    one; else (None, what to type)."""
    try:
        prs = gh_json(["pr", "list", "--state", "open", "--limit", "30", "--json", "number,title,headRefName,isCrossRepository"], root)
        branch = Repo(root, budget=5).branch()
    except (GhError, GitError) as e:
        return None, "Foreman: cannot list the open pull requests (%s). Name one: `/foreman merge <pr-number>`." % (
            detector.one_line(getattr(e, "reason", "") or e).rstrip("."))
    prs = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)] if isinstance(prs, list) else []
    # A fork's branch may have the same name (its own `main`): that is somebody else's.
    mine = [p for p in prs if p.get("headRefName") == branch and not p.get("isCrossRepository")] or prs
    if len(mine) == 1:
        return mine[0]["number"], None
    if not prs:
        return None, "Foreman: there is no open pull request in %s." % detector.one_line(os.path.basename(root))
    return None, "\n".join(["Foreman: several pull requests are open. Type one:"] + [
        "  /foreman merge %d   %s" % (p["number"], trim(p.get("title"), 50)) for p in mine[:MAX_PRS]])


def _prepare_pr(args: str, keys: tuple, platform: Optional[str], verb: str) -> tuple:
    """(root, number, words without the number, problem text)."""
    words, repo_arg, problem = take_repo_option(args)
    if problem:
        return None, None, words, problem
    numbers = [w for w in words if _pr_number(w) is not None]
    whole = verb == "merge" and not numbers and all(w in ("--squash", "--merge", "--rebase") for w in words)
    if not numbers and not whole:
        return None, None, words, "Usage: /foreman %s <pr-number>%s [--repo <owner/name>]" % (
            verb, " [--merge|--rebase] [--yes] [--head <commit>]" if verb == "merge" else " [--close [--yes]] [note]")
    if repo_arg is not None:
        root, problem = known_repository(repo_arg, resolve(keys, platform)[0])
        if problem:
            return None, None, words, problem
    else:
        root, how = resolve(keys, platform)
    if not root:
        return None, None, words, _no_repository()
    reason = _local_has_github(root)
    if reason:
        return root, None, words, ("Foreman: `/foreman %s` needs GitHub: the GitHub CLI (`gh`), logged in, and a "
                                   "GitHub remote. Here: %s." % (verb, reason))
    if whole:
        number, problem = _the_pull_request(root)
        return root, number, list(words), problem
    rest = list(words)
    rest.remove(numbers[0])
    return root, _pr_number(numbers[0]), rest, None


def _confirm(question: str, options: list, about: str = "") -> Optional[str]:
    """The value the person picked with Hermes's documented ``ctx.ask_choice``, or None when nothing can ask here
    (an older Hermes, a cron job, a chat that cannot ask) or nobody answered. ``about``: what the question is about, when its
    words may not tell; a harness that asks in one run and answers in another holds the answer to it (``standin.ask_choice``)."""
    ask = _asker()
    if ask is None:
        return None
    try:
        # No description: Telegram prints "<n>. <label> — <description>" above bare numbered buttons, so the
        # label says the action and the detail lives in the question.
        return ask(question, [dict({"value": v, "label": l}, **({"about": about} if about else {})) for v, l in options])
    except Exception:
        logger.warning("foreman: ask_choice failed", exc_info=True)
        return None


def _no_answer(what: str, rerun: str) -> str:
    return wrap("Foreman: %s. It needs your confirmation, and Hermes could not ask here or nobody answered (an "
                "unattended run, a chat without choices, or the question timed out). To confirm, type:" % what) \
        + "\n  " + rerun


MERGE_USAGE = ("Usage: /foreman merge [pr-number] [--merge|--rebase] [--yes] [--head <commit>] [--repo <owner/name>]   "
               "(default: squash; without a number: the branch's pull request, or the only open one)")
_ANSWERED = re.compile(r"#?(\d+)\s+--(confirm|anyway|cancel)\s+([0-9a-f]{12})")  # what the card's buttons send
_HEAD = re.compile(r"[0-9a-f]{7,40}")
_BLOCK = re.compile(r"r[0-9a-f]{11}")  # what ``_block_id`` gives: never read as a pull request's number
MERGE_SECONDS = 60.0  # everything git and GitHub are asked before a merge's question; and again once it is answered
MERGEABLE_WAITS = (2.0, 3.0, 5.0)  # GitHub works out whether a pull request can be merged for a while after a push
_sleep = time.sleep  # the tests do not wait
_merging: set = set()  # (repository, pull request) a merge is working on now; not while it waits for the person's answer
_doing: dict = {}  # of those, (what it is doing, since when)


class _TooLate(Exception):
    """Git or GitHub took the whole time a merge has; ``step`` did not answer."""

    def __init__(self, limit: "detector.Deadline"):
        super().__init__(limit.stuck)
        self.step, self.seconds = limit.stuck, limit.seconds


class _Changed(Exception):
    """What the person said yes to is not what there is any more: the verdict is worked out and the question asked again."""


class _ReviewFirst(Exception):
    """The person wants the review before they decide. ``fresh``: the last one could not run, and is tried again."""

    def __init__(self, held: dict, fresh: bool):
        super().__init__("review first")
        self.held, self.fresh = held, fresh


@contextlib.contextmanager
def _clock(limit: Optional["detector.Deadline"] = None):
    """One limit for every git and ``gh`` call made inside, and for the waits for Foreman's own state."""
    from . import pipeline
    limit = limit or detector.Deadline(MERGE_SECONDS)
    token = detector.WITHIN.set(limit)
    try:
        with pipeline.patience():
            yield limit
    finally:
        detector.WITHIN.reset(token)


def _on_time() -> None:
    limit = detector.WITHIN.get()
    if limit is not None and limit.left() <= 0:
        raise _TooLate(limit)


def _too_late(e: Exception, number: Optional[int], where: str) -> str:
    """Rule 14: what did not answer, that nothing was merged, and what to do. ``e``: ``_TooLate``, or a git call's own time-out."""
    what = "%s did not end in the %d s that git and GitHub have before a merge" % (
        "`%s`" % e.step if e.step else "reading the change", e.seconds) if isinstance(e, _TooLate) else detector.one_line(e, 200)
    return wrap("Foreman merged nothing: %s%s. Type `/foreman merge%s%s` to try again." % (
        what, " (PR #%d)" % number if number else "", " %d" % number if number else "", where))


def cmd_merge(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    answered = _ANSWERED.fullmatch((args or "").strip())
    if answered:
        return _answer_card(int(answered.group(1)), answered.group(2), answered.group(3), keys, platform)
    with _clock() as limit:
        number = next((_pr_number(w) for w in (args or "").split() if _pr_number(w) is not None), None)
        try:
            root, number, rest, problem = _prepare_pr(args, keys, platform, "merge")
            _on_time()
        except (_TooLate, GitTimeout) as e:
            return _too_late(e, number, _repo_suffix(args))
    if problem:
        return problem
    head, over = "", ""
    for option, shape in (("--head", _HEAD), ("--over-review", _BLOCK)):
        if option not in rest:
            continue
        i = rest.index(option)
        value = rest[i + 1].lower() if i + 1 < len(rest) else ""
        if not shape.fullmatch(value):
            return MERGE_USAGE
        head, over = (value, over) if option == "--head" else (head, value)
        del rest[i:i + 2]
    unreviewed = "--without-review" in rest
    if (over or unreviewed) and not head:  # each is a decision about one commit
        return "Foreman merged nothing: `%s` goes with `--head <commit>`, the commit it is about. `/foreman merge %d` prints the whole command." % (
            "--over-review" if over else "--without-review", number)
    yes = "--yes" in rest or bool(over) or unreviewed
    rest = [w for w in rest if w not in ("--yes", "--without-review")]
    methods = [w for w in rest if w in ("--squash", "--merge", "--rebase")]
    unknown = [w for w in rest if w not in ("--squash", "--merge", "--rebase")]
    if unknown or len(methods) > 1:
        return MERGE_USAGE
    held = {"root": root, "number": number, "head": head, "method": methods[0][2:] if methods else "squash",
            "unreviewed": "typed" if unreviewed else "", "over": over, "where": _repo_suffix(args)}
    return _merge_or_review(held, yes, keys, platform, limit)


def _merge_or_review(held: dict, yes: bool, keys: tuple, platform: Optional[str], limit=None,
                     claim: Optional[Callable] = None, closed: str = "") -> str:
    """The merge, and where the person answers its question with "Review first", the review and then the question again.
    Only that answer reaches a model from here, and the merge is over by then: it is not under way, nor on its clock."""
    from . import review, running
    while True:
        try:
            return _merge_once(held, yes, keys, platform, limit, claim, closed)
        except _ReviewFirst as first:
            number = held["number"]
            most = review.minutes_now()
            running.say_working("Foreman: %s PR #%d, %s at most. The merge question comes back here with the result." % (
                "reviewing" if _host("review_before_merge") else "the second model is reviewing", number,
                "1 minute" if most == 1 else "%g minutes" % most), _CTX, platform)
            try:
                review.review_now(str(number), keys, platform, held["root"], fresh=first.fresh, then="awaiting_owner")
            except Exception:  # the question says that there is still none
                logger.warning("foreman: the review before a merge failed", exc_info=True)
            held, yes, limit, claim = first.held, False, None, None


def _busy(number: int) -> str:
    """What the merge of this pull request is doing now, or "" when none is under way."""
    with _lock:
        mark = next((m for m in _merging if m[1] == number), None)
        step, since = _doing.get(mark, ("", 0.0))
    if mark is None:
        return ""
    return ("Foreman is already working on the merge of PR #%d%s. You can leave it and go on: its result comes where it was "
            "asked for, and it is not sent twice." % (number, ": %s, for %d s so far" % (step, time.monotonic() - since) if step else ""))


def _step(held: dict, what: str) -> None:
    with _lock:
        _doing[held["mark"]] = (what, time.monotonic())


def _answer_card(number: int, answer: str, card_id: str, keys: tuple, platform: Optional[str]) -> str:
    from . import pipeline, running
    card = running.card(card_id, keys)
    closed = ("Foreman: that confirmation is no longer open, so this answer merged nothing. `/foreman verdict %d` shows "
              "the pull request as it is now." % number)
    if card is None:
        running.close_card(card_id, running.caller(keys))
        busy = _busy(number)
        return ("Foreman: this answer changed nothing: a merge of PR #%d is already under way. %s" % (number, busy)) if busy else closed
    if card.held["number"] != number:
        return "Foreman: that confirmation is for another pull request, so this answer merged nothing."
    if card.held["withheld"] and answer != "cancel":
        return ("Foreman merged nothing: its card could not show everything that blocks PR #%d. `/foreman review %d` prints it; to "
                "merge it anyway, type:\n  %s" % (number, number, card.held["withheld"]))
    if (answer == "anyway") != bool(card.held["over"]) and answer != "cancel":  # one word is never enough for both
        return ("Foreman merged nothing: the review blocks PR #%d, and that question is still open. To merge it anyway, type "
                "`/foreman merge %d --anyway %s`." % (number, number, card_id)) if card.held["over"] else (
            "Foreman merged nothing: nothing blocks PR #%d there. To confirm it, type `/foreman merge %d --confirm %s`."
            % (number, number, card_id))
    if answer != "cancel":
        def claim():
            taken = running.take_card(card_id, keys)
            if taken is not None:  # answered: from here on nobody is being asked
                _pipeline_call(pipeline.record_question_ended, card.held.get("ref"))
            return taken
        return _merge_or_review(card.held, True, keys, platform, None, claim, closed)
    if running.take_card(card_id, keys) is None:
        return closed
    _pipeline_call(pipeline.record_question_ended, card.held.get("ref"), "You cancelled the merge")
    return "Foreman: cancelled; PR #%d was not merged." % number


def _merge_once(held: dict, yes: bool, keys: tuple, platform: Optional[str], limit=None,
                claim: Optional[Callable] = None, closed: str = "") -> str:
    """One merge of a pull request at a time, whatever chat or button asks for it. ``claim`` takes the card that was
    confirmed, only once the merge can start: a card is not spent on "wait"."""
    # Its name is worked out once: a filesystem that stops answering meanwhile would leave the old one behind for good.
    held = dict(held, mark=(_same_place(held["root"]), held["number"]))
    if not _take_turn(held):
        return _busy(held["number"]) or "Foreman is already working on the merge of PR #%d." % held["number"]
    try:
        if claim is not None and claim() is None:
            return closed
        while True:
            try:
                with _clock(limit):
                    return _merge(held, yes, keys, platform)
            except _Changed:  # the same ``held``: its turn is the one that is left at the end
                held.update(over="", unreviewed="")
                limit, yes = None, False
    except (_TooLate, GitTimeout) as e:
        _pipeline_refused(held.get("ref"), "%s did not answer in time" % (getattr(e, "step", "") or "git"))
        return _too_late(e, held["number"], held["where"])
    finally:
        _leave_turn(held)


def _take_turn(held: dict) -> bool:
    with _lock:
        if held["mark"] in _merging:
            return False
        _merging.add(held["mark"])
        _doing[held["mark"]] = ("checking it with git and GitHub", time.monotonic())
        held["turn"] = True
        return True


def _leave_turn(held: dict) -> None:
    with _lock:
        if held.pop("turn", False):  # not another's, when this one had left it to ask
            _merging.discard(held["mark"])
            _doing.pop(held["mark"], None)


def _settle_mergeable(root: str, v: dict) -> None:
    """Ask GitHub again, a few times, while it does not know whether the pull request can be merged."""
    if v.get("draft") or v.get("mergeable") in ("MERGEABLE", "CONFLICTING"):
        return
    limit = detector.WITHIN.get()
    for wait in MERGEABLE_WAITS:
        if limit is not None and limit.left() <= wait:
            return
        _sleep(wait)
        try:
            now = gh_json(["pr", "view", str(v["number"]), "--json", "mergeable,headRefOid"], root)
        except GhError:
            return
        if not isinstance(now, dict) or now.get("headRefOid") != v.get("head_oid"):
            return  # another commit: the verdict is not about it
        v["mergeable"] = str(now.get("mergeable") or "UNKNOWN").upper()
        if v["mergeable"] in ("MERGEABLE", "CONFLICTING"):
            return


def _merge_queue(root: str, v: dict) -> Optional[bool]:
    """Whether the base branch merges through a queue: there `gh pr merge` only arms a merge for later. None when GitHub
    does not say: the person is told before they confirm."""
    if not _REPO_NAME.match(v.get("name") or "") or not v.get("base"):
        return None
    try:
        host = _on_repo(v)[8:].split("/")[0]  # gh asks its default host otherwise
        rules = gh_json(["api", "repos/%s/rules/branches/%s" % (v["name"], quote(v["base"], safe=""))]
                        + (["--hostname", host] if host else []), root)
    except GhError:
        return None
    if not isinstance(rules, list):
        return None
    return any(isinstance(r, dict) and r.get("type") == "merge_queue" for r in rules)


def _on_repo(v: dict) -> str:
    """`` --repo host/owner/name`` of the pull request the verdict is about, for the commands that write to GitHub:
    without it ``gh`` picks the repository again (a ``GH_REPO`` or a ``GH_HOST`` left in the terminal, a default changed
    meanwhile), and after a merge it also removes the local branch, its worktree and what was never pushed from it."""
    m = re.match(r"https?://([A-Za-z0-9.-]+(?::\d+)?)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+", v.get("url") or "")
    return " --repo %s/%s" % m.groups() if m else ""


def _not_the_named(root: str, v: dict, where: str) -> str:
    """Why nothing is written when ``--repo owner/name`` named a repository and the pull request is another's: a clone
    is found by any of its remotes, and ``gh`` picks one, or the parent of a fork. A repository renamed on GitHub is still
    the one that was named: GitHub is asked, only when the two names differ."""
    _words, named, _problem = take_repo_option(where or "")
    name = v.get("name") or ""
    if not named or not _REPO_NAME.match(named) or not name or named.lower() == name.lower():
        return ""
    host = _on_repo(v)[8:].split("/")[0]
    try:
        now = gh_json(["repo", "view", "%s/%s" % (host, named) if host else named, "--json", "nameWithOwner"], root)
    except GhError:
        now = None
    if isinstance(now, dict) and str(now.get("nameWithOwner") or "").lower() == name.lower():
        return ""
    return wrap("Foreman wrote nothing: PR #%d is in %s there, not in %s, the repository you named. Name the first with "
                "`--repo` if it is the one you mean." % (v["number"], detector.one_line(name), named))


def _now(root: str, number: int, on_repo: str, fields: str) -> dict:
    """``fields`` of the pull request as GitHub has them now, of the repository the write names; {} when unread."""
    try:
        now = gh_json(["pr", "view", str(number), "--json", fields] + on_repo.split(), root)
    except GhError:
        return {}
    return now if isinstance(now, dict) else {}


def _other_base(ref, held: dict,now: Optional[str], was: Optional[str]) -> str:
    _pipeline_refused(ref, "its base branch changed before the confirmation")
    return ("Foreman did not merge PR #%d: it now goes into %s, not into the %s you confirmed. Type "
            "`/foreman merge %d%s` to see it as it is now." % (held["number"], detector.one_line(now, 60) or "?",
                                                              detector.one_line(was, 60), held["number"], held["where"]))


# Why a verdict that is not CLEAN stops a merge; --yes never overrides it.
NOT_CLEAN = {BLOCKED: "it is BLOCKED.",
             INCOMPLETE: "its verdict is INCOMPLETE: Foreman could not inspect everything it was told to.",
             NEEDS_OK: "it NEEDS YOUR OK: the agent marked findings that wait for `/foreman allow <id>`."}
REVIEW_BLOCKS = "the review found blocking problems: a merge shows them, and asks whether you merge anyway"


def _merge(held: dict, yes: bool, keys: tuple, platform: Optional[str]) -> str:
    root, number, method = held["root"], held["number"], held["method"]
    v = pr_verdict(root, number)
    _on_time()
    ref = held["ref"] = _pipeline_pr(root, v, merging=True)
    if v.get("error"):
        _pipeline_refused(ref, "no verdict: %s" % v["error"])
        return ("Foreman will not merge PR #%d: it cannot compute a verdict (%s)."
                % (number, detector.one_line(v["error"]).rstrip(".")))
    if v.get("state") and v["state"] != "OPEN":
        return "Foreman: PR #%d is %s; there is nothing to merge." % (number, trim(v["state"], 20).lower())
    on_repo = _on_repo(v)
    if not on_repo:
        return "Foreman will not merge PR #%d: GitHub did not say which repository it is in." % number
    other = _not_the_named(root, v, held["where"])
    if other:
        return other
    if held.get("on", on_repo) != on_repo:
        _pipeline_refused(ref, "it is another repository's pull request")
        return ("Foreman did not merge PR #%d: here it is now%s's, not%s's as you confirmed. Type `/foreman merge %d%s` to see "
                "it." % (number, on_repo[7:], held["on"][7:], number, held["where"]))
    if v["verdict"] != CLEAN:  # --yes never overrides the verdict
        nxt = {BLOCKED: "Next: `/foreman reject %d [note]` posts these reasons on the pull request." % number,
               INCOMPLETE: "Next: fix what could not be inspected, then `/foreman merge %d` again." % number,
               NEEDS_OK: "Next: `/foreman allow <id>` for each one you agree with, then `/foreman merge %d` again."
                         % number}
        _pipeline_refused(ref, "the verdict is %s" % v["verdict"])
        return "\n".join([wrap("Foreman will not merge PR #%d: %s" % (number, NOT_CLEAN.get(v["verdict"], v["verdict"])))]
                         + _reasons(v) + [wrap(nxt.get(v["verdict"], ""))])
    if held["head"] and not (v.get("head_oid") or "").startswith(held["head"]):
        _pipeline_refused(ref, "another commit was pushed before the confirmation")
        return ("Foreman did not merge PR #%d: its head is now %s, not the %s you confirmed. Type `/foreman merge %d%s` to "
                "see it as it is now." % (number, (v.get("head_oid") or "?")[:7], held["head"][:7], number, held["where"]))
    if held.get("base") and v.get("base") != held["base"]:
        return _other_base(ref, held, v.get("base"), held["base"])
    if held.get("ci") and str(v.get("ci") or "").startswith("CI failing") and not held["ci"].startswith("CI failing"):
        yes = False  # it was not failing when it was confirmed: the person sees what changed and decides again
    _settle_mergeable(root, v)
    _on_time()
    hold = not_ready(v)
    if hold:  # --yes never overrides this: GitHub's own state
        return "\n".join(["Foreman will not merge PR #%d: Foreman finds it CLEAN, but it is not mergeable yet:"
                          % number] + [wrap(h, "    ", "  - ") for h in hold]
                         + ["Next: fix that, then `/foreman merge %d` again." % number])
    if not _OID.fullmatch(v.get("head_oid") or ""):
        return "Foreman will not merge PR #%d: GitHub did not give its head commit." % number
    queue = _merge_queue(root, v)
    if queue:
        _pipeline_refused(ref, "the base branch has a merge queue")
        return wrap("Foreman will not merge PR #%d: %s merges through a queue, so GitHub would merge it later, on its "
                    "own. Add it to the queue on GitHub if you want that." % (number, detector.one_line(v["base"])))
    from . import pipeline
    level = pipeline.level()
    # The review stored of this exact diff, at any level. It informs: no model is called from here, nor waited for.
    file = _review_for_merge(root, number, v, keys, platform)
    _on_time()
    state, pre, notes, unreviewed = file["state"], file["pre"], file["notes"], file["unreviewed"]
    # --match-head-commit: GitHub merges exactly the commit Foreman inspected, or nothing.
    command = "gh pr merge %d%s --%s --delete-branch --match-head-commit %s" % (number, on_repo, method, v["head_oid"])
    asked = not yes or not _covers(held, file, level)
    told = {"over": held.get("over"), "unreviewed": held.get("unreviewed")}  # what the person knows when they say yes
    late = "" if queue is False else ("Foreman could not check whether %s has a merge queue. If it does, GitHub may merge "
                                      "this later, on its own." % (trim(v.get("base"), 60) or "its base"))
    if late and not asked and not held.get("late"):  # nobody is asked, and no card said it
        pre = pre + [wrap(late)]
    if asked:
        apart = state == "unread" or bool(unreviewed and level != "off")  # merging without a review is what is decided
        typed = " --over-review %s" % file["id"] if state == BLOCKED_BY_REVIEW else " --without-review" if apart else " --yes"
        rerun = "/foreman merge %d%s%s%s --head %s" % (number, "" if method == "squash" else " --" + method,
                                                       held["where"], typed, v["head_oid"][:12])
        ci = v.get("ci") or "CI unknown"
        warn = "" if ci == "CI passing" else "WARNING: %s.\n" % ci
        # What is there to decide goes first; what only informs goes with the rest.
        decides = apart or state in (BLOCKED_BY_REVIEW, "failed")
        first = "\n".join([file["line"]] + file["blocks"]) + "\n" if decides else ""
        if state == BLOCKED_BY_REVIEW:
            first += "To send it back, `/foreman reject %d [note]` posts these reasons on the pull request.\n" % number
        noted = ("Review notes:\n%s\n" % "\n".join("- " + detector.one_line(n) for n in notes)) if notes else ""
        label = "Merge PR #%d anyway" % number if state == BLOCKED_BY_REVIEW else \
            "Merge without review" if apart else "Merge PR #%d" % number
        # The repository is named: Foreman may have located it for you (the agent's last git command, the pinned one).
        question = "%s%s%s%sMerge PR #%d of %s (%s, %s) into %s?\n%s%s\nCloses: %s" % (
            first, noted, warn, late and late + "\n", number, detector.one_line(v.get("name") or root), v["head_oid"][:7], method,
            trim(v.get("base"), 60) or "its base", trim(v.get("title"), WIDTH), "" if decides else "\n" + file["line"],
            trim(", ".join(v.get("closes") or []), WIDTH - 30) or "no issue")
        from . import running
        if not (running.may_ask() and running._on_phone(_CTX, platform)):  # a small screen: only what decides
            question += (" · %s\nWill run: gh pr merge %d%s --%s --delete-branch (pinned to %s)\n"
                         "Choose %s to merge, or Cancel." % (trim(ci, 60), number, on_repo, method, v["head_oid"][:7], label))
        else:
            question += "\nIts branch on GitHub is deleted (a fork's stays)."
        card = _asker() is None and not running.may_ask()  # a Desktop window: a card, held to this very commit
        shows_all = len(file["findings"]) <= MOST_ON_A_CARD if card else _fits(question, platform)
        if state == BLOCKED_BY_REVIEW and not card and not shows_all and _asker() is not None:
            # A question that cut what blocks would ask for a yes to something nobody read.
            return "\n".join(pre + [file["line"]] + file["blocks"] + [wrap(
                "Foreman: PR #%d was not merged. That is more than a question can show here, so it was not asked. "
                "`/foreman review %d%s` prints the review, and `/foreman reject %d [note]` sends the change back. To merge it "
                "anyway, type:" % (number, number, held["where"], number)), "  " + rerun])
        _pipeline_call(pipeline.record_waiting, ref, "merge question asked")
        if card:
            shown = {"number": number, "repo": v.get("name") or os.path.basename(root), "title": v.get("title") or "",
                     "head": v["head_oid"], "base": v.get("base") or "", "method": method, "ci": ci,
                     "closes": list(v.get("closes") or []),
                     # A Desktop half from before ``review`` draws these two: it must say as much.
                     "notes": [detector.one_line(n) for n in ([] if state in ("passed", "failed") else [file["line"]])
                               + [_review_line(f) for f in file["findings"]] + notes],
                     "unreviewed": detector.one_line(unreviewed, 200) if state == "failed" else "", "late": late,
                     "review": {"state": state, "line": file["line"], "notes": [detector.one_line(n) for n in notes],
                                "findings": file["findings"][:MOST_ON_A_CARD], "all": shows_all,
                                "can": file["can"], "first": file["can"] and level != "off"}}
            text = "\n".join(pre + [question.rsplit("\n", 1)[0], "Answer it on its card, above the chat box or "
                                    "in Foreman's pane. Or type:\n  %s%s"
                                    # the card's own id, so what is typed is held to all it shows, as its button is
                                    % (rerun if not shows_all else "/foreman merge %d --%s %s" % (
                                        number, "anyway" if state == BLOCKED_BY_REVIEW else "confirm", running.CARD_ID),
                                       "\nTo review it first:\n  /foreman review %d%s" % (number, held["where"])
                                       if file["can"] and level != "off" else "")])
            keep = {k: held[k] for k in ("root", "number", "method", "where")}
            return running.MergeCard(text, shown, dict(keep, head=v["head_oid"], base=v.get("base") or "", ci=ci, on=on_repo,
                                                      unreviewed=state if unreviewed else "", over=file["id"], late=late, ref=ref,
                                                      withheld="" if shows_all else rerun, fresh=state == "failed"))
        options = [("merge", label), ("cancel", "Cancel")]
        if state == BLOCKED_BY_REVIEW:  # the one a stray Enter picks changes nothing
            options = [("cancel", "Cancel"), ("anyway", label)]
        elif file["can"] and level != "off":
            options.insert(0, ("review", "Review first"))
        elif file["can"] and _host("review_before_merge"):  # it has no such setting: its dialog is where it is offered
            options.insert(1, ("review", "Review first"))
        _leave_turn(held)  # nothing is being merged while the person decides
        try:
            answer = _confirm(question, options, file["id"])
        except KeyboardInterrupt:
            _pipeline_call(pipeline.record_question_ended, ref, "Merge question not answered; nothing merged")
            raise
        except BaseException:  # not an error: a harness that asks with its own dialog ends this run here
            _pipeline_call(pipeline.record_asked_elsewhere, ref)
            raise
        _new_clock()  # the person's time was not git's nor GitHub's
        _pipeline_call(pipeline.record_question_ended, ref, "You cancelled the merge" if answer == "cancel" else
                       "You asked for a review first" if answer == "review" else
                       "" if answer in ("merge", "anyway") else "Merge question not answered; nothing merged")
        if answer == "cancel":
            return "\n".join(pre + ["Foreman: cancelled; PR #%d was not merged." % number])
        if answer == "review":
            asking = {k: held[k] for k in ("root", "number", "method", "where", "head")}
            raise _ReviewFirst(dict(asking, unreviewed="", over=""), fresh=state == "failed")
        if answer not in ("merge", "anyway"):
            first = file["blocks"] if state == BLOCKED_BY_REVIEW else []
            advice = [wrap("Foreman: %s `--yes` does not cover that. `/foreman review %d%s` reviews it first."
                           % (file["line"], number, " --fresh" if state != "none" else ""))] if apart else []
            return "\n".join(pre + first + ([wrap(late)] if late else []) + advice
                             + [_no_answer("PR #%d was not merged" % number, rerun)])
        if not _take_turn(held):
            return "Foreman: this answer merged nothing. %s" % _busy(number)
        told = {"over": file["id"], "unreviewed": state if unreviewed else ""}
    # The question may have taken minutes: gh holds the commit, only this holds the base, CI and what Foreman itself has.
    now = _now(root, number, on_repo, "baseRefName,statusCheckRollup")
    if not now.get("baseRefName"):
        _pipeline_refused(ref, "its base branch could not be checked")
        return "\n".join(pre + ["Foreman did not merge PR #%d: GitHub did not answer whether it still goes into %s. Type "
                                "`/foreman merge %d%s` to try again." % (number, detector.one_line(v.get("base"), 60)
                                                                         or "its base", number, held["where"])])
    if now["baseRefName"] != v.get("base"):
        return "\n".join(pre + [_other_base(ref, held, now["baseRefName"], v.get("base"))])
    ci_now = str(ci_summary(now.get("statusCheckRollup")) or "")
    if (asked or held.get("ci")) and ci_now.startswith("CI failing") and not str(v.get("ci") or "").startswith("CI failing"):
        _pipeline_refused(ref, "CI failed before the confirmation")
        return "\n".join(pre + ["Foreman did not merge PR #%d: %s now, and it was not when you were asked. Type `/foreman merge "
                                "%d%s` to decide again." % (number, detector.one_line(ci_now, 60), number, held["where"])])
    if not all(grants.is_granted(d.get("fingerprint") or "", root) for d in v.get("allowed_by_user") or []):
        raise _Changed()  # an exception this verdict leaned on was withdrawn, or it ended
    # Last of all: a review that ended meanwhile. A block nobody has seen is shown, never merged over.
    file = _review_for_merge(root, number, v, keys, platform, file["asked"])
    _on_time()
    if not _covers(told, file, level):
        raise _Changed()
    over = file["findings"]
    if over:
        pre = pre + ["You chose to merge over the reviewer's block:"] + file["blocks"]
    _step(held, "sending it to GitHub")
    _new_clock(limited=False)  # `gh pr merge` has its own limit, and what it did is asked whatever time it took
    state, detail = _terminal(command, root)
    where = (" over the reviewer's block" if over else "") + (" in %s" % detector.one_line(v["name"]) if v.get("name") else "")
    # gh's exit status is not the answer: it fails after a merge whose branch it could not delete, and it succeeds when
    # the base has a merge queue and the merge is only armed.
    if state in ("done", "failed", "timeout"):
        after = str(_now(root, number, on_repo, "state").get("state") or "").upper()
        if after == "MERGED":
            if state != "done":
                where += ", but `gh` did not finish what follows a merge (its branch may still be there)"
            state = "done"
        elif state == "done" or not after:
            _pipeline_call(pipeline.record_event, ref, "The merge was sent; GitHub does not show it as merged yet")
            why = ("GitHub accepted it and has not done it yet: its base may have a merge queue, or GitHub is still working"
                   if after == "OPEN" else "GitHub shows it as %s" % trim(after, 20).lower() if after
                   else "GitHub did not answer whether it is merged")
            shown = "\n".join(detector.shown_lines(detail)) if detail else ""
            return "\n".join(pre + [wrap("Foreman sent the merge of PR #%d%s, and %s. Do not send it again: `/foreman verdict "
                                         "%d%s` shows MERGED when it is done." % (number, where, why, number, held["where"]))]
                             + ([shown] if shown else []))
    if state == "done":
        _pipeline_call(pipeline.record_merged, ref, method, "; ".join(_review_line(f).strip() for f in over))
        from . import running
        running.close_cards(root, number)  # typed or answered elsewhere: nothing is left to confirm
    else:
        _pipeline_refused(ref, "`gh pr merge` %s" % state)
    lines = pre + (["Review notes (you merged with them):"] + notes if notes and yes else []) + [
        "Foreman verdict for PR #%d: CLEAN (%s)." % (number, trim(v.get("ci") or "CI unknown", 60)),
        _outcome_text(state, detail, "merged PR #%d (%s)%s" % (number, method, where), command)]
    return "\n".join(lines)


def _review_line(f: dict, width: int = 50) -> str:
    from .review import _one_line  # a file's name is its author's words too
    return "  %s %s%s — %s" % (_one_line(f.get("severity")), _one_line(f.get("file")), ":%d" % f["line"] if f.get("line") else "",
                               trim(f.get("title"), width))


def _said_by_the_host(number: int, head: str, rec: dict) -> Optional[list]:
    """The lines that say who reviewed this pull request before its merge, from a host other than Hermes
    (``foreman_review_before_merge`` on its context); None in Hermes. A host that fails to say it gets one line
    that names no reviewer: Hermes's words about its second model would be false there."""
    say = _host("review_before_merge")
    if not callable(say):
        return None
    try:
        lines = say(number, head, rec)
    except Exception:
        logger.warning("foreman: the host could not say who reviewed", exc_info=True)
        lines = None
    if isinstance(lines, list) and lines:
        return [str(line) for line in lines]
    return [wrap("Foreman reviewed PR #%d at %s before the merge: %s." % (number, head, rec.get("verdict")))]


BLOCKED_BY_REVIEW = "blocked"


def _new_clock(limited: bool = True) -> None:
    """Another ``MERGE_SECONDS`` from now, inside ``_clock``; not ``limited``: only each call's own limit."""
    from . import pipeline
    detector.WITHIN.set(detector.Deadline(MERGE_SECONDS) if limited else None)
    pipeline._WAIT_LEFT.set([grants.LOCK_SECONDS])


def _block_id(repository: str, head: str, held: list) -> str:
    """Names what blocks one commit of one repository: another commit or another review is another block, whatever it says."""
    from .review import identity
    said = json.dumps([repository, head, [identity(rec) for rec in held]])
    return "r" + hashlib.sha256(said.encode("utf-8", "replace")).hexdigest()[:11]


def _shown_finding(f: dict) -> dict:
    """A blocking finding, as the card and the question show it: where it is, what it quotes, why, and what fixes it."""
    one = detector.one_line
    return {"severity": one(f.get("severity"), 20), "file": one(f.get("file"), 300), "line": f["line"] if type(f.get("line")) is int else 0,
            "title": one(f.get("title"), 200), "why": one(f.get("why"), 1000), "quote": one(f.get("evidence"), 300), "fix": one(f.get("fix"), 1000)}


MOST_ON_A_CARD = 100  # findings the pane is given of a card (``panel_api.MAX_ITEMS``)
QUESTION_LINES = 40  # what a terminal or a harness's dialog shows of a question without cutting it
QUESTION_CHARS = 1400  # and a message with buttons: Discord's holds 2000, with its options


def _fits(question: str, platform: Optional[str]) -> bool:
    from . import running
    if (platform or "").lower() in gate.LOCAL_PLATFORMS and not running._on_phone(_CTX, platform):
        return question.count("\n") < QUESTION_LINES
    return len(question) <= QUESTION_CHARS


def _covers(held: dict, file: dict, level: str) -> bool:
    """Whether the person's yes is about what the store says now: a block only by its own id, and a review that is not there, or
    could not be read, only if it was said so."""
    said = held.get("unreviewed") or ""
    if file["state"] == BLOCKED_BY_REVIEW:
        return held.get("over") == file["id"]
    if file["state"] == "unread":
        return said in ("unread", "typed")
    return not file["unreviewed"] or level == "off" or bool(said)


def _review_for_merge(root: str, number: int, v: dict, keys: tuple, platform: Optional[str], asked=None) -> dict:
    """The stored review of the pull request's exact diff (``review.on_file``): it only reads, never a model's call.
    {"state": "passed" | "none" | "failed" (it could not run) | "blocked" (by any reviewer) | "unread" (the store or the diff could
    not be read), "line": the one line that says it, "pre": lines for the reply, "notes": lines for the question, "unreviewed":
    why there is no review, or "", "findings": the ones that block, "blocks": them as lines, "id": their name (``_block_id``),
    "can": whether a review could say more, "asked": what to give back to read it again without git}."""
    from . import pipeline, review
    out = {"state": "failed", "line": "", "pre": [], "notes": [], "unreviewed": "", "findings": [], "blocks": [], "id": "",
           "can": True, "asked": asked}
    host = _host("review_before_merge")
    try:
        if asked is None:
            asked = out["asked"] = review.ask_about(root, review.pr_target(root, str(number), v))
        rec = review.on_file(asked, None, lambda: stored_review(v.get("name") or "", number, v.get("head_oid") or "", v.get("head") or "",
                                                                root, strict=True))
    except Exception as e:  # noqa: BLE001 — not known is not none
        if not isinstance(e, GitError):
            logger.warning("foreman: the stored review could not be read", exc_info=True)
        rec = {"unread": str(e) or type(e).__name__, "held": []}
    held = rec["held"] if "held" in rec else [rec] if review.blocking(rec) else []
    if rec.get("unread") and not held:
        out.update(state="unread", can=False, unreviewed=detector.one_line(rec["unread"], 160))
        out["line"] = "Foreman could not read whether %s (%s)." % (
            "this change was reviewed" if host else "a second model reviewed this change", out["unreviewed"].rstrip("."))
        out["pre"] = [wrap(out["line"])]
        return out
    today, same_text = rec, True
    if held and not review.blocking(rec):  # another reviewer's, or of another commit with this same diff
        same_text = held[-1].get("diff_sha") == today.get("diff_sha")
        rec = dict(held[-1], verdict="BLOCKED", head=v.get("head_oid"), **{k: today[k] for k in ("repo", "slug", "target", "deterministic") if k in today})
        other = today.get("by_another") if today.get("error") else review._said_by(today)
        if other:
            out["notes"].append("  another reviewer, of this same change: %s" % other)
    verdict = rec.get("verdict")
    if verdict == review.NOT_REVIEWED:
        out["state"], out["unreviewed"] = "none", "none is stored of this exact diff"
        out["line"] = "No review of this change is stored." if host else "No second model has reviewed this change."
        if rec.get("by_another"):
            out["line"] = "The reviewer you have now has not reviewed this change; an earlier one did (%s)." % trim(rec["by_another"], 100)
        out["pre"] = [out["line"]]
        return out
    if rec.get("target") and (not rec.get("error") or verdict == "NOTHING TO REVIEW"):  # a failed one was recorded when it failed
        review.record_in_pipeline(rec, then="awaiting_owner")
    said = _said_by_the_host(number, v["head_oid"][:7], rec)
    if said is not None:  # another host names its own reviewer, in the words every review there uses
        out["pre"] += said
    else:
        m = rec.get("model") or {}
        out["pre"].append(wrap("Second-model review of %s: %s (stored review of this %s, %s; the model "
                               "was not called again)." % (v["head_oid"][:7], verdict, "exact diff" if same_text else "commit", rec.get("time") or "earlier")))
        if m and m.get("same_as_author") is True and not rec.get("error"):
            out["notes"].append("  " + (review.TASK_SAME_MODEL if m.get("source") == "task" else review.SAME_MODEL))
        elif m and m.get("same_as_author") is None and m.get("ran") and not rec.get("error"):
            out["notes"].append("  " + (review.TASK_UNSURE if m.get("source") == "task" else review.ROUTED_MODEL))
    if verdict == "COULD NOT RUN":
        out["unreviewed"] = review._one_line(rec.get("error") or "unknown reason")
        out["line"] = "The second-model review could not run (%s)." % trim(out["unreviewed"], 160)
        out["can"] = asked is not None and bool(asked.b.files)  # nothing a reviewer reads: only binaries, for one
        return out
    out["can"] = False  # there is one: `/foreman review --fresh` is another
    failed = review.last_failure(rec)
    if held:
        out["state"] = BLOCKED_BY_REVIEW
        out["findings"] = [_shown_finding(f) for h in held for f in review.blocking(h)]
        out["id"] = _block_id(v.get("name") or root, v.get("head_oid") or "", held)
        out["line"] = "The second-model review blocks this change (each quote checked against the diff%s):" % ("; " + failed if failed else "")
        for f in out["findings"]:
            out["blocks"] += [wrap(_review_line(f, 200).strip(), "    ", "  ")] + [
                wrap(f[key], "      ", "      %s: " % key) for key in ("quote", "why", "fix") if f[key]]
        if today.get("unread"):
            out["notes"].append("  another stored review could not be read (%s)" % detector.one_line(today["unread"], 120))
        return out
    out["state"], out["line"] = "passed", "Second-model review of this commit: %s%s." % (verdict, " (%s)" % failed if failed else "")
    notes = [_review_line(f) for f in (rec.get("findings") or [])[:4]]
    if len(rec.get("findings") or []) > 4:
        notes.append("  ... and %d more (`/foreman review %d`)" % (len(rec["findings"]) - 4, number))
    if rec.get("dropped_unverified"):
        notes.append("  %d finding(s) dropped: their quote is not in the diff" % rec["dropped_unverified"])
    if pipeline.unquoted_concerns(rec):
        notes.append("  %s (`/foreman review %d`)" % (pipeline.unquoted_concerns(rec), number))
    cov = rec.get("coverage") or {}
    if cov and not cov.get("complete", True):
        notes.append("  partly reviewed: %s" % trim(cov.get("note"), WIDTH - 20))
    if verdict == "NOTHING TO REVIEW":
        notes.append("  the pull request's diff is empty")
    out["notes"] += notes
    return out


def _tip(root: str, branch: str = "") -> str:
    """The commit of ``branch``, or of the current one, read before a verdict: one that the agent commits meanwhile was
    not read by it."""
    repo = Repo(root, budget=5)
    rev = _branch_rev(repo, branch) if branch and not branch.startswith("-") and branch != repo.branch() else "HEAD"
    return (repo.try_git("rev-parse", "--verify", "-q", rev + "^{commit}") if rev else None) or ""


def _branch_evidence(root: str, v: dict, tip: str) -> Optional[dict]:
    """What ``pipeline.record_evidence`` takes, of a branch's verdict; None when it is not of the branch's commits:
    there are none, one came meanwhile, no remote has its base, or what was found may be in uncommitted changes."""
    from . import pipeline
    if not tip or v.get("error") or v.get("verdict") not in (CLEAN, BLOCKED, INCOMPLETE, NEEDS_OK) or not v.get("commits_ahead") \
            or (v["verdict"] != CLEAN and v.get("uncommitted_files")) or _tip(root, v.get("name_branch") or "") != tip:
        return None
    repo = Repo(root, budget=5)
    base, label = repo.base_ref(tip, remote_only=True)
    # The current branch's verdict reads a SARIF report from the working tree, which may not be the commit's.
    if not base or (v.get("current", True) and detector._config_sarif_paths(detector.config_at(repo, base))):
        return None
    return _evidence(root, v, tip, gate.base_name(repo, label), pipeline.gate_from_verdict(v))


def _evidence(root: str, v: dict, head: str, base: str, said: tuple) -> Optional[dict]:
    known, until = grants.first_end((d.get("fingerprint") for d in v.get("allowed_by_user") or []), root)
    if not known and said[0] != "fail":
        return None  # the person withdrew an exception it leaned on, or it ended, since it was read
    return {"head": head, "base": base, "status": said[0], "detail": said[1], "until": until}


def _pipeline_branch(root: str, v: dict, tip: str) -> None:
    """A branch's verdict on the card it has, or its pull request's: it makes none."""
    try:
        from . import pipeline, review
        found = _branch_evidence(root, v, tip) if v.get("name_branch") else None
        if found:
            slug = review.slug_of(Repo(root, budget=5))
            pipeline.record_evidence(pipeline.Ref(slug, root, "branch", branch=v["name_branch"]), **found)
    except Exception:
        logger.warning("foreman: cannot record the branch's verdict on the pipeline", exc_info=True)


def _pipeline_pr(root: str, v: dict, merging: bool = False):
    """The pipeline Ref of a pull request verdict, recording its gate stage; None when it cannot, or when there is no
    change to follow: a finished pull request, or a fork's that nobody is merging, with no card of its own."""
    try:
        from . import pipeline
        if not isinstance(v.get("number"), int):
            return None
        if v.get("error") and not (v.get("title") or v.get("head_oid")):
            return None  # a pull request Foreman could not even read (no gh, no login) gets no card
        ref = pipeline.pr_ref(root, v)
        if (ref.over or (ref.fork and not merging)) and pipeline.find(ref) is None:
            return None
        if not ref.over:  # what a finished one would change is nobody's to decide any more
            status, detail = pipeline.gate_from_verdict(v)
            pipeline.record_gate(ref, status, detail, "Gate on PR #%d: %s" % (v["number"], detail),
                                 evidence=None if v.get("error") or not ref.head else
                                 _evidence(root, v, ref.head, v.get("base") or "", (status, detail)))
        if v.get("state") == "MERGED":  # in a queue, slow to show, or merged on GitHub: it waits for nobody any more
            pipeline.record_seen_merged(ref)
        return ref
    except Exception:
        logger.warning("foreman: cannot record the pull request on the pipeline", exc_info=True)
        return None


def _pipeline_call(fn, ref, *args) -> None:
    if ref is None:
        return
    try:
        fn(ref, *args)
    except Exception:
        logger.warning("foreman: cannot update the pipeline", exc_info=True)


def _pipeline_refused(ref, detail: str) -> None:
    from . import pipeline
    _pipeline_call(pipeline.record_merge_refused, ref, detail)


# ─── Saved model review (written by Foreman's reviewer, if any) ──────────────

MAX_REVIEW_FINDINGS = 20


def stored_review(name_with_owner: str, number: int, head_oid: str = "", head_branch: str = "",
                  root: str = "", strict: bool = False) -> Optional[dict]:
    """The last ``/foreman review`` of this pull request, or of its head branch (``review.load``), of exactly the commit
    ``head_oid``. A review of another commit (or one that does not say which commit it read) is stale: None."""
    from . import review
    if "/" not in (name_with_owner or "") or not _OID.fullmatch(head_oid or ""):
        return None
    wanted = [("pr", str(number), "")] + ([("branch", head_branch, root)] if head_branch else [])
    for kind, ref, where in wanted:
        found = review.load(name_with_owner, kind, ref, where, head=head_oid, strict=strict)
        if isinstance(found, dict) and found.get("head") == head_oid:
            return found
    return None


def saved_review(name_with_owner: str, number: int, head_oid: str = "", head_branch: str = "",
                 root: str = "") -> list:
    """The findings of ``stored_review`` as Markdown bullet texts; [] when there is none."""
    try:
        data = stored_review(name_with_owner, number, head_oid, head_branch, root)
    except Exception:
        logger.warning("foreman: cannot read the saved review", exc_info=True)
        return []
    return _as_bullets(data.get("findings") if isinstance(data, dict) else None)


def _as_bullets(findings) -> list:
    out = []
    for f in findings if isinstance(findings, list) else []:
        if isinstance(f, str):
            text = f
        elif isinstance(f, dict):
            where = f.get("location") or f.get("file") or f.get("path") or ""
            if where and f.get("line") and ":" not in str(where):
                where = "%s:%s" % (where, f["line"])
            sev = f.get("severity") or f.get("level") or ""
            msg = f.get("message") or f.get("title") or f.get("description") or ""
            if f.get("why"):
                msg = "%s: %s" % (msg, f["why"]) if msg else f["why"]
            fix = f.get("fix") or f.get("suggestion") or ""
            text = "".join(("**%s** " % sev if sev else "", "`%s` " % where if where else "", str(msg),
                            " Fix: %s" % fix if fix else ""))
        else:
            continue
        text = _no_mentions(" ".join(str(text).split()))[:500]
        if text:
            out.append(text)
        if len(out) >= MAX_REVIEW_FINDINGS:
            break
    return out


_ZWSP = "\u200b"  # zero-width space, written as an escape: never a literal invisible character in the source
_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")
# No lookbehind anywhere: GitHub's own rules differ from Python's \w (Unicode letters, "_", owner/repo#12), so
# every "@", every "#" and every scheme or "www." gets the zero-width space.
_MENTION = re.compile(r"@")
_ISSUE_REF = re.compile(r"#|(?i:gh)-(?=\d)")
_URL = re.compile(r"(?i)(://|www\.)")


def _no_mentions(text: str, code: bool = False) -> str:
    """Third-party words (file names from the pull request, a model's findings, gh's errors) put into a comment the
    user's account posts: on one line, and unable to notify anyone or link anything. Every control character and
    line break becomes a space (a blank line would end a code span and start a new paragraph); ``@name``,
    ``#123``, ``GH-123`` and URLs get a zero-width space after ``@``, ``#``, ``GH`` or the scheme, which GitHub
    does not autolink or notify. Inserting, never wrapping in backticks: a backtick added next to the author's own
    would break an existing code span open."""
    # a run of line breaks is one space; then no C1 control, bidirectional override or zero-width space either
    text = detector.printable(_CONTROL.sub(" ", str(text or "")))
    text = _MENTION.sub("@" + _ZWSP, text)
    text = _ISSUE_REF.sub(lambda m: m.group(0)[:-1] + _ZWSP + "-" if m.group(0).endswith("-")
                          else m.group(0) + _ZWSP, text)
    text = _URL.sub(lambda m: ":" + _ZWSP + "//" if m.group(1) == "://" else m.group(1)[:-1] + _ZWSP + ".", text)
    if code:
        return text  # inside a code span GitHub decodes no entity and renders no link
    # Outside one: no HTML (an entity like &#64; becomes "@" after the filters above), no link syntax.
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\[\]\\])", r"\\\1", text)


def reject_comment(v: dict, note: str = "", review: Optional[list] = None) -> str:
    """The Markdown comment ``/foreman reject`` posts: the verdict's reasons, the saved review, the note."""
    before, heading, after = reject_parts(v, review)
    return before + (heading + note.strip() if note.strip() else "") + after


def reject_parts(v: dict, review: Optional[list] = None) -> tuple:
    """(the comment up to where a note goes, what introduces the note, the rest of the comment)."""
    head = (v.get("head_oid") or "")[:7]
    lines = ["### Foreman: changes requested", ""]
    findings = (v.get("blockers") or []) + (v.get("marked") or [])
    if v.get("error"):
        lines.append("Foreman could not compute a verdict for this pull request (%s)."
                     % _no_mentions(v["error"]).rstrip("."))
    elif findings:
        lines.append("Foreman's deterministic check found %d blocker(s)%s:" % (
            len(findings), " at `%s`" % head if head else ""))
        lines.append("")
        for d in findings:
            marked = " (marked `%s` by the author, not allowed by the reviewer)" % MARKER if d.get("allowed") else ""
            lines.append("- **%s** `%s`: %s%s." % (_no_mentions(d["rule"]).replace("`", "'"),
                                                    _no_mentions(d["location"], code=True).replace("`", "'"),
                                                    _no_mentions(d["message"]).rstrip("."), marked))
            lines.append("  Fix: %s" % _no_mentions(d["fix"]))
    else:
        lines.append("Foreman's deterministic check found no blockers%s; the reviewer rejects it for the reason "
                     "below." % (" at `%s`" % head if head else ""))
    if v.get("how") == "remote" and not v.get("error"):
        lines += ["", "_Checked from GitHub's diff; secrets in earlier commits of the branch were not checked._"]
    if review:
        lines += ["", "#### Model review", ""] + ["- %s" % r for r in review]
    return ("\n".join(lines), "\n\n#### Note from the reviewer\n\n",
            "\n\n<sub>Posted with `/foreman reject` from %s.</sub>" % host_label())


def digest_of(parts: tuple, v: dict) -> str:
    """What a form sends back to say which comment it showed (``reject_parts``), and on which repository's pull request."""
    return hashlib.sha256("\0".join(parts + (_on_repo(v),)).encode("utf-8", "replace")).hexdigest()


def _quote_path(path: str) -> Optional[str]:
    """The path in double quotes for any shell the terminal uses, or None when it holds a character a shell would
    expand or end the quotes on."""
    path = path.replace("\\", "/")
    return None if re.search(r'["$`!%\n\r]', path) else '"%s"' % path


def cmd_reject(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    root, number, rest, problem = _prepare_pr(args, keys, platform, "reject")
    if problem:
        return problem
    close, yes = "--close" in rest, "--yes" in rest
    note = " ".join(w for w in rest if w not in ("--close", "--yes")).strip()
    return reject(root, number, note, close, yes, _repo_suffix(args))


def needs_note(v: dict) -> str:
    """Why this pull request can only be rejected with a note, or "" when the verdict has reasons to post."""
    number = v["number"]
    if v.get("error"):
        return ("Foreman cannot compute a verdict for PR #%d (%s). To reject it anyway, say why: `/foreman reject "
                "%d <note>`." % (number, detector.one_line(v["error"]).rstrip("."), number))
    if v.get("verdict") == "CLEAN":
        return ("Foreman found no blockers in PR #%d. To reject it, say why: `/foreman reject %d <note>`."
                % (number, number))
    return ""


def review_to_post(v: dict, root: str) -> list:
    """The findings of the reviews that block this change, whoever made them; else those of the last review."""
    from . import review
    try:
        held = [] if v.get("error") else review.held_by_pr(root, v)
    except Exception:  # the last review is what is left
        logger.warning("foreman: cannot read the reviews that block", exc_info=True)
        held = []
    if held:
        return _as_bullets([f for h in held for f in h.get("findings") or []])
    return saved_review(v.get("name") or "", v["number"], v.get("head_oid") or "", v.get("head") or "", root)


def _head_now(root: str, number: int, on_repo: str) -> str:
    return str(_now(root, number, on_repo, "headRefOid").get("headRefOid") or "")


def reject(root: str, number: int, note: str, close: bool, yes: bool, where: str = "", head: str = "", digest: str = "") -> str:
    """Post the reasons on the pull request, and close it when asked. ``yes``: closing is already confirmed. ``where``:
    the command's own ``--repo``, for what to type next. ``head`` and ``digest``: the commit and the comment a form
    showed; another one posts nothing."""
    v = pr_verdict(root, number)
    if head:  # asked again after the verdict, which may take a while: nothing else holds a comment to a commit
        now = v.get("head_oid") if v.get("head_oid") != head else _head_now(root, number, _on_repo(v))
        if now != head:
            return ("Foreman posted nothing on PR #%d: its head is now %s, not the %s you saw. Look at it as it is now, "
                    "then reject it again." % (number, now[:7], head[:7])) if now else (
                "Foreman posted nothing on PR #%d: it could not check that its head is still %s%s." % (
                    number, head[:7], " (%s)" % detector.one_line(v["error"]).rstrip(".") if v.get("error") else ""))
    if not note and needs_note(v):
        return needs_note(v)
    name = v.get("name") or ""
    review = review_to_post(v, root)
    if digest and digest_of(reject_parts(v, review), v) != digest:
        return ("Foreman posted nothing on PR #%d: its reasons are not the ones you saw (a new review, for example, or "
                "GitHub did not answer%s). Look at the comment as it is now, then reject it again."
                % (number, ": " + detector.one_line(v["error"]).rstrip(".") if v.get("error") else ""))
    on_repo = _on_repo(v)
    if not on_repo:
        return "Foreman posted nothing on PR #%d: GitHub did not say which repository it is in%s." % (
            number, " (%s)" % detector.one_line(v["error"]).rstrip(".") if v.get("error") else "")
    other = _not_the_named(root, v, where)
    if other:
        return other
    body = reject_comment(v, note, review)
    if close and not yes:  # closing is the part that needs a confirmation; it is asked before anything is posted
        rerun = "/foreman reject %d%s --close --yes%s" % (number, where, " " + note if note else "")
        label = "Post and close PR #%d" % number
        answer = _confirm("Post the comment and close PR #%d?\n%s\n"
                          "Will run: gh pr comment %d%s, then gh pr close %d%s\n"
                          "Choose %s, Post only (leave it open), or Cancel."
                          % (number, trim(v.get("title"), WIDTH), number, on_repo, number, on_repo, label),
                          [("close", label), ("post", "Post only"), ("cancel", "Cancel")])
        if answer == "cancel":
            return "Foreman: cancelled; nothing was posted on PR #%d." % number
        if answer == "post":
            close = False
        elif answer != "close":
            return _no_answer("nothing was posted on PR #%d and it was not closed" % number, rerun)
    outbox = os.path.join(grants.store_dir(), "outbox")
    os.makedirs(outbox, exist_ok=True)
    fd, body_path = tempfile.mkstemp(prefix="reject-%d-" % number, suffix=".md", dir=outbox)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        quoted = _quote_path(body_path)
        command = "gh pr comment %d%s --body-file %s" % (number, on_repo, quoted)
        if quoted is None:
            state, detail = "failed", "Foreman's data directory has a character a shell would expand: %s" % outbox
        else:
            state, detail = _terminal(command, root)
    finally:
        try:
            os.unlink(body_path)
        except OSError:
            pass
    rule = "-" * 40
    in_repo = " (%s)" % detector.one_line(name) if name else ""
    if state == "background":
        return "\n".join([_outcome_text(state, detail, "", command),
                          "The comment may still be posted on PR #%d%s. Its text:" % (number, in_repo), rule, body, rule])
    if state != "done":
        said = "It is not known whether the comment was posted on" if state == "timeout" else "The comment was NOT posted on"
        return "\n".join([_outcome_text(state, detail, "", command),
                          "%s PR #%d%s. Its text:" % (said, number, in_repo), rule, body, rule])
    lines = ["Foreman: posted this comment on PR #%d%s:" % (number, in_repo), rule, body, rule]
    from . import running
    running.close_cards(root, number)  # sent back: its merge is not waiting for an answer any more
    closed = False
    if close:
        close_cmd = "gh pr close %d%s" % (number, on_repo)
        now = _head_now(root, number, on_repo)
        moved = not now or now != v.get("head_oid")
        state, detail = ("moved", "") if moved else _terminal(close_cmd, root)
        closed = state == "done"
        left = ""
        if not closed:  # the first line may be all that is read: it says what was done and what was not
            unknown = state in ("waiting", "background", "timeout")
            lines[0] = "Foreman: posted this comment on PR #%d%s, but %s:" % (
                number, in_repo, "it is not known whether it was closed" if unknown else "did not close it")
            left = "the comment above was posted and the pull request was not closed"
        lines.append("Foreman: %s, so the pull request stays open. Look at it as it is now." % (
            "a new commit was pushed meanwhile" if now and v.get("head_oid") else "GitHub did not answer whether a new commit was pushed meanwhile")
                     if moved else _outcome_text(state, detail, "closed PR #%d" % number, close_cmd, left))
    try:
        from . import pipeline
        if isinstance(v.get("number"), int) and not v.get("error"):
            pipeline.record_rejected(pipeline.pr_ref(root, v), note or "reasons posted", closed)
        else:
            from . import review
            pipeline.record_rejected(pipeline.Ref(name or review.slug_of(Repo(root, budget=5)), root, "pr", number),
                                     note or "reasons posted", closed)
    except Exception:
        logger.warning("foreman: cannot record the rejection on the pipeline", exc_info=True)
    return "\n".join(lines)


# ─── /foreman status, with the pinned repository first ───────────────────────

def cmd_status(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    from . import commands
    if not args.strip():
        p = pinned(keys)
        root = detector.find_repo(p) if p and os.path.isdir(p) else None
        if root:
            v = commands.verdict(root, *keys, platform=platform)
            if v.get("chosen_from") == "given":
                v["chosen_from"] = PINNED
            return commands.format_verdict(v)
    return commands.cmd_status(args, keys, platform)


def _nothing_there(slug: str) -> str:
    return wrap("Foreman: nothing on the pipeline for %s yet. It fills as the gate checks commits and pushes, "
                "and as `/foreman verdict`, `review`, `merge` and `reject` run." % detector.one_line(slug))


def cmd_pipeline(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    """``/foreman pipeline [<pr>|<branch>|all|<view>]``: one change's stages and its last events; without an argument, what
    waits for the person, the current branch's change and the others under way; ``all`` lists the finished ones too, and a view (``commands.LISTS``) is
    listed whole, of every repository."""
    from . import commands, pipeline, reconcile, review
    if args.strip().lower() in commands.LISTS:
        root, _how_ = resolve(keys, platform)
        reconcile.look([root] if root else [])
        return commands.listed(args.strip().lower())
    words, root, problem = root_for(args, keys, platform)
    if problem:
        return problem
    repo = Repo(root, budget=10)
    slug = review.slug_of(repo)
    arg = words[0] if words else ""
    if arg in ("", "all"):
        reconcile.look([root])
        current = next((i for i in pipeline.items_for(slug, root) if not arg and i["target"].get("branch") == repo.branch()), None)
        first, flow = commands.inbox_lines(slug, root, limit=20, finished=bool(arg), without=current and current["id"], waiting=bool(arg))
        return "\n".join([first] + (commands.decision_lines() if not arg else []) + ([pipeline.format_item(current, WIDTH)] if current else [])
                         + (flow or ([] if current else [_nothing_there(slug)])))
    items = pipeline.items_for(slug, root)
    number = _pr_number(arg) if arg else None
    found = [i for i in items if (number is not None and i["target"].get("number") == number)
             or (number is None and arg and i["target"].get("branch") == arg)]
    if found:
        return pipeline.format_item(found[0], WIDTH)
    if not items:
        return _nothing_there(slug)
    return "\n".join(["Foreman: `%s` is not on the pipeline of %s." % (trim(arg, 60), detector.one_line(slug))]
                     + commands.inbox_lines(slug, root, limit=20)[1])


SUBCOMMANDS: dict = {
    "board": (cmd_board, "branch, open PRs, issues they close (the default)"),
    "pipeline": (cmd_pipeline, "[pr|branch|all|blocked|moving|history|trials] [--repo r]  the changes under way, a list, or one's stages: gate, review, owner, merge"),
    "use": (cmd_use, "[path|n]  pin the repository for this session"),
    "prs": (cmd_prs, "open PRs: head, CI, the issues each one closes"),
    "issues": (cmd_issues, "open issues and the PR that closes each"),
    "verdict": (cmd_verdict, "[pr|branch] [--repo r]  the verdict, with reasons"),
    "merge": (cmd_merge, "[pr] [--merge|--rebase] [--yes] [--repo r]  if CLEAN and ready, after you confirm; "
                         "it shows the stored review and never waits for one"),
    "reject": (cmd_reject, "<pr> [--close [--yes]] [--repo r] [note]  post the reasons on the PR at once, with no preview "
                           "(--close asks first)"),
    "status": (cmd_status, "[path]  this repository's verdict (CLEAN, BLOCKED, INCOMPLETE, NEEDS YOUR OK)"),
}
