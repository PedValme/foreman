"""One look at GitHub for the changes Foreman keeps: what state each pull request is in now, written on its card.

``look`` runs when a view of Foreman is opened, refreshed or on screen: never from a hook, never on a timer. It saves two
things and decides nothing (docs/decisions/0017.md):

- What GitHub said (a card's ``github``, and when each repository answered). Per repository it is one ``gh api graphql``
  request with the user's own login: its open pull requests, the ones the active cards are about, by number, and the ones
  of the active branches, by branch. An open one without a card gets one only if its branch is in the clone and it does not
  come from a fork.
- Evidence (a card's ``evidence``): for a pull request that looks ready and that no scan has read whole, the detector on the
  clone's own commits, when it has them. No fetch, no model, and no finding is noted as waiting.

All of a look is saved in one write, so no view sees half of it. What was not answered (no login, no network, a 404, a renamed repository, one node that came back empty) changes no card:
the last answer stays, with its age, and the repository says why. GitHub's words never approve, unblock or merge anything.
"""
from __future__ import annotations

import calendar
import contextvars
import copy
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable, Optional

from . import board, detector, grants, inbox, panel_api, pipeline
from .detector import GitError, Repo

logger = logging.getLogger(__name__)

EVERY_SECONDS = 60.0         # a repository is asked at most this often
MOST_SECONDS = 30 * 60.0     # and after failure upon failure, at least this often
FORGET_SECONDS = 60 * 60.0   # twice that: a repository no look knows any more, whose last request failed, is not told
MAX_REPOS = 10               # requests of one look, all at once
MAX_ROOTS = 40               # folders whose remotes are read
MAX_NUMBERS = 60             # pull requests asked by number in one request
MAX_BRANCHES = 20            # and by branch
MAX_SCANS = 3                # changes the detector reads in one look
SCAN_SECONDS = 20.0          # and for how long, all together
MAX_FIRST_SCANS = 30         # the same for the look in which a repository answers for the first time: what was already
FIRST_SCAN_SECONDS = 40.0    # there appears at once, not a few at a time as if it were new
RESCAN_SECONDS = 10 * 60.0   # one that could not be read whole in that time is tried again after this
MAX_TITLE = 300
RECHECK_SECONDS = 20.0       # for how long one look reads again the branches with exceptions that wait
NO_SUCH = "GitHub shows no such repository to this login"

_lock = threading.Lock()
_busy: set = set()    # (data directory, host, repository) a look is asking about right now
_reread: dict = {}    # (data directory, folder) -> when a look last read it for its exceptions
_unread: dict = {}    # (data directory, card, head) -> when a scan of it did not end


def look(roots: Iterable = (), fresh: bool = False) -> None:
    """Bring the cards up to date with GitHub: the active ones', and the repositories at ``roots`` and the recently used
    ones. ``fresh``: the person asked for it, so earlier failures do not make it wait longer. Never raises."""
    if pipeline.in_hook():  # a hook has seconds, and the agent's work must not wait for the network
        logger.warning("foreman: a hook does not ask GitHub")
        return
    try:
        _look([r for r in roots if isinstance(r, str) and r], fresh)
    except Exception:
        logger.warning("foreman: cannot bring the changes up to date", exc_info=True)


def _look(roots: list, fresh: bool, again: bool = True) -> None:
    data, problem = pipeline.state()
    if problem:
        return  # nothing could be saved: the views say that the state cannot be read
    now = pipeline.CLOCK()
    places = _Places(roots, [i for i in data["items"] if inbox.place(i, now)[0] != inbox.HISTORY], data["items"])
    with pipeline._lock:
        known = pipeline._load_meta()["repos"]
    seen = {i["id"]: (i.get("root"), i.get("head")) for i in data["items"]}
    asked, mine, waiting, answers = [], [], [], []
    for group in sorted(places.groups.values(), key=lambda g: (not g.cards, _last(known, g)["tried"])):
        if inbox.followed_as(data["follow"], group.name) == inbox.LEFT:
            continue
        if len(asked) >= MAX_REPOS:
            waiting += [] if _last(known, group)["tried"] else [group.name]
        elif _due(_last(known, group), now, fresh):
            key = (grants.store_dir(), group.host, group.key)
            with _lock:
                if key in _busy:
                    continue
                _busy.add(key)
            mine.append(key)
            asked.append(group)
    try:
        answers = _ask_all(asked, places, now, known)
        without = _without_github(places, known, now, waiting)
        scans = _inspect(places, answers, without)
        if answers or without or scans:
            pipeline._mutate(lambda data, meta: _save(data, meta, answers, without, scans, seen))
    finally:
        with _lock:
            _busy.difference_update(mine)
    if again and any(a.moved_to for a in answers):
        return _look(roots, fresh, again=False)  # their cards have the new name now: it is asked by that one
    _end_exceptions(places)


def _end_exceptions(places: "_Places") -> None:
    """The marked findings that wait and are not there to decide any more: their pull request ended, or a whole read of their
    branch, where it is checked out, does not find them. One that cannot be read now goes on waiting."""
    waiting = [e for e in grants.pending() if e.get("branch") and all(isinstance(e.get(k), str) for k in ("branch", "repo"))]
    if not waiting:
        return
    there = board._probe_all(sorted({e["repo"] for e in waiting if os.path.isabs(e["repo"])}))
    now = {r: Repo(r, budget=5).try_git("symbolic-ref", "--short", "-q", "HEAD") for r in there if there[r][0]}
    data, over = pipeline.snapshot(), []
    for e in waiting:
        if now.get(e["repo"]) == e["branch"]:
            continue  # checked out: what is there decides, whatever became of a pull request
        prs = pipeline._prs_of(data, str(e.get("slug") or ""), e["branch"])
        own = pipeline._branch_card(data, str(e.get("slug") or ""), e["branch"])
        ends = [_epoch(inbox.ended(i)) for i in prs if pipeline._over(i)]
        if prs and len(ends) == len(prs) and (own is None or pipeline._over(own)) and max(ends) > e["created"]:
            over.append(e["key"])
    if over:
        grants.end(over)
    from . import commands
    store, began = grants.store_dir(), time.monotonic()
    here = {e["repo"] for e in waiting if now.get(e["repo"]) == e["branch"]}
    for root in sorted(here, key=lambda r: _reread.get((store, r), 0.0)):  # the one read longest ago first
        left = began + RECHECK_SECONDS - time.monotonic()
        if left <= 0 or time.monotonic() - _reread.get((store, root), -EVERY_SECONDS) < EVERY_SECONDS:
            break
        if len(_reread) > 500:
            _reread.clear()
        _reread[(store, root)] = time.monotonic()
        commands.verdict(root, record=False, settle=True, budget=left)


def _epoch(iso: str) -> float:
    try:
        return float(calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return 0.0


def _last(known: dict, group: "_Group") -> dict:
    found = [v for k, v in known.items() if k.lower() == group.key]
    return max(found, key=lambda v: v["tried"]) if found else {"at": None, "why": None, "tried": 0, "fails": 0}


def _due(last: dict, now: float, fresh: bool) -> bool:
    wait = EVERY_SECONDS if fresh else min(MOST_SECONDS, EVERY_SECONDS * 2 ** min(last["fails"], 10))
    return not 0 <= now - last["tried"] < wait  # a clock that went back does not stop the looks


# ─── Which repositories, and where they are here ─────────────────────────────

_NAME = r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?"
_URL = re.compile(r"(https?|ssh|git)://(?:[^@/\s]+@)?([A-Za-z0-9.-]+)(?::\d+)?/" + _NAME)
_SCP = re.compile(r"(?:[^@/\s:]+@)?([A-Za-z0-9.-]{2,}):/?" + _NAME)  # one letter is a Windows drive
_PULL = re.compile(r"https://([A-Za-z0-9.:-]+)/([^/\s]+/[^/\s]+)/pull/\d+")
_NOT_A_BRANCH = ("", "HEAD", "(no commits)")
_MOUNTS = ("/Volumes", "/mnt", "/media", "/run/media")  # the last two with a folder per user


def identity(url: str) -> Optional[tuple]:
    """(host, ``owner/name``) of a remote's address, or None for one that cannot be on GitHub (a folder, a group within a
    group). A name that is only in the user's SSH configuration (``git@work:acme/app``) stands for github.com."""
    m = _URL.fullmatch(url)
    scheme, host, name = m.groups() if m else ("ssh", *_SCP.fullmatch(url).groups()) if _SCP.fullmatch(url) else ("", "", "")
    host = host.lower()
    if not host:
        return None
    if host in ("www.github.com", "ssh.github.com") or (scheme == "ssh" and "." not in host):
        host = "github.com"
    return host, name


def _remotes(root: str) -> tuple:
    """(what ``origin`` is, or None; {``owner/name`` in lower case: (host, ``owner/name``)} of every remote)."""
    origin, found = None, {}
    for line in (Repo(root, budget=5).try_git("remote", "-v") or "").splitlines():
        parts = line.split()
        who = identity(parts[1]) if len(parts) >= 2 else None
        if who:
            found.setdefault(who[1].lower(), who)
            origin = origin or (who if parts[0] == "origin" else None)
    return origin, found


class _Group:
    """One repository on GitHub, with its active cards and its folders here."""

    def __init__(self, host: str, name: str):
        self.host, self.name, self.key = host, name, name.lower()
        self.cards, self.roots, self.own = [], [], []  # own: the folders whose ``origin`` it is
        self.guessed = False  # no folder and no pull request's address say that it is this one: only its name does

    @property
    def called(self) -> str:
        """What GitHub called it last, when its name there is another one than here: the old one may be somebody else's by now."""
        said = [c["github"]["repo"] for c in self.cards if isinstance(c.get("github"), dict) and isinstance(c["github"].get("repo"), str)]
        return next((n for n in said if re.fullmatch(_NAME, n)), self.name)

    def names(self) -> list:
        """How its cards write it: what is known of a repository is looked up by that."""
        return list(dict.fromkeys([c["repo"] for c in self.cards])) or [self.name]


class _Places:
    def __init__(self, roots: list, active: list, cards: Iterable):
        self.groups: dict = {}   # (host, owner/name in lower case) -> _Group
        self.elsewhere = []      # the active cards that are of no repository on GitHub
        self._refs: dict = {}
        self.hosts: dict = {}    # owner/name in lower case -> the host that the address of any of its cards names
        for card in cards:
            if _host_of(card):
                self.hosts.setdefault(str(card["repo"]).lower(), _host_of(card))
        wanted = roots + [str(i.get("root") or "") for i in active] + board.recent()
        wanted = [r for r in dict.fromkeys(wanted) if os.path.isabs(r)]
        self.probed = board._probe_all(wanted)
        here = {}
        for root in wanted:
            if self.probed[root][0] and len(here) < MAX_ROOTS:
                here.setdefault(board._same_place(root, self.probed), root)
        # Whether these are all the ones there are: a disk that did not answer in time may have others.
        self.complete = len(here) < MAX_ROOTS and not any(self.probed[r] == (False, None) for r in wanted)
        self.remotes = {root: _remotes(root) for root in here.values()}
        for root, (origin, _all) in self.remotes.items():
            if origin:
                group = self._group(origin)
                group.roots.append(root)
                group.own.append(root)
        for item in active:
            who = self._of(item)
            if who is None:
                self.elsewhere.append(item)
                continue
            group, root = self._group(who), self.root_of(item)
            group.guessed = len(who) > 2
            group.cards.append(item)
            if root and root not in group.roots:
                group.roots.append(root)

    def _group(self, who: tuple) -> _Group:
        return self.groups.setdefault((who[0], who[1].lower()), _Group(*who[:2]))

    def root_of(self, item: dict) -> Optional[str]:
        """The card's folder as it is known here, or None when it is not there."""
        root = str(item.get("root") or "")
        if root not in self.probed or not self.probed[root][0]:
            return None
        at = board._same_place(root, self.probed)
        return next((r for r in self.remotes if board._same_place(r, self.probed) == at), None)

    def missing(self, item: dict) -> bool:
        """The card's folder was deleted or moved, and its disk is there: the folder that had it can be read, has other
        things in it (a mount point with nothing mounted is empty) and is not where the system mounts its disks."""
        root = str(item.get("root") or "")
        if self.probed.get(root, (True, None))[0] or self.probed[root][1] is None:  # there, or it did not answer in time
            return False
        parent = os.path.dirname(os.path.normpath(root))
        if parent in _MOUNTS or os.path.dirname(parent) in _MOUNTS[2:] or not board._probe_all([parent])[parent][0]:
            return False
        try:
            return not os.path.lexists(root) and bool(os.listdir(parent))
        except OSError:
            return False

    def _of(self, item: dict) -> Optional[tuple]:
        """(host, ``owner/name``) of the card's repository, or None. Of one that has no folder here any more the name is known
        and the host is its other cards', else github.com: a wrong guess is answered with "no such repository"."""
        repo = item.get("repo") if isinstance(item.get("repo"), str) else ""
        if repo.count("/") != 1 or repo.startswith("local/"):
            return None
        host = _host_of(item)
        if host:
            return host, repo
        root = self.root_of(item)
        for place in ([root] if root else []) + list(self.remotes):
            who = self.remotes[place][1].get(repo.lower())
            if who:
                return who[0], repo
        if root and self.refs(root) is not None:
            return None  # its folder is here, and says that it is of no repository with that name
        known = self.hosts.get(repo.lower())
        return (known, repo) if known else ("github.com", repo, "guessed")

    def refs(self, root: str) -> Optional[tuple]:
        """({local branch: its commit}, the branches its remotes had) of a folder, or None when git did not say."""
        if root not in self._refs:
            out = Repo(root, budget=10).try_git("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes")
            heads, there = {}, set()
            for line in (out or "").splitlines():
                sha, _, ref = line.partition(" ")
                if ref.startswith("refs/heads/"):
                    heads[ref[len("refs/heads/"):]] = sha
                else:
                    there.add(ref[len("refs/remotes/"):].partition("/")[2])
            self._refs[root] = None if out is None else (heads, there)
        return self._refs[root]


def _host_of(item: dict) -> Optional[str]:
    """The host a pull request's own address names."""
    m = _PULL.fullmatch(str(item["target"].get("url") or ""))
    names = (item.get("repo"), item["github"].get("repo") if isinstance(item.get("github"), dict) else None)
    return m.group(1).lower() if m and m.group(2).lower() in [str(n or "").lower() for n in names] else None


# ─── One request ─────────────────────────────────────────────────────────────

_FRAGMENT = """
fragment change on PullRequest {
  number title url state isDraft mergeable updatedAt closedAt isCrossRepository headRefName headRefOid baseRefName baseRefOid
  commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) { nodes {
    __typename ... on CheckRun { status conclusion } ... on StatusContext { state } } } } } } }
}"""


def _request(group: _Group) -> tuple:
    """(gh's arguments, the numbers asked, the branches asked, when each card that is left out was last answered). Everything that is not the
    query goes as a variable: ``-f`` for text, which gh sends as it is."""
    number, branch, unsure = {}, {}, 0
    for card in sorted(group.cards, key=_at, reverse=True):  # of two with one name, the one that was asked longest ago
        target = card["target"]
        if target.get("kind") == "branch":
            if str(target.get("branch") or "") not in _NOT_A_BRANCH:
                branch[str(target["branch"])] = _at(card)
        elif panel_api.count(target.get("number"), 1, 10 ** 9):
            if _is_of(card, group):
                number[target["number"]] = _at(card)
            else:
                unsure += 1
    numbers, branches = (sorted(asked, key=asked.get) for asked in (number, branch))  # what waits longest goes first
    left = [number[n] for n in numbers[MAX_NUMBERS:]] + [branch[b] for b in branches[MAX_BRANCHES:]] + [0] * unsure
    numbers, branches = numbers[:MAX_NUMBERS], branches[:MAX_BRANCHES]
    owner, _, name = group.called.partition("/")
    given = ["$owner: String!", "$name: String!"] + ["$n%d: Int!" % i for i in range(len(numbers))] \
        + ["$b%d: String!" % i for i in range(len(branches))]
    alone = branches if not group.roots else []  # with no folder here, only GitHub can say whether a branch is still there
    given += ["$r%d: String!" % i for i in range(len(alone))]
    parts = ["nameWithOwner", "open: pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) "
                              "{ nodes { ...change } }"]
    parts += ["n%d: pullRequest(number: $n%d) { ...change }" % (i, i) for i in range(len(numbers))]
    parts += ["b%d: pullRequests(headRefName: $b%d, first: 10, orderBy: {field: CREATED_AT, direction: DESC}) "
              "{ nodes { ...change } }" % (i, i) for i in range(len(branches))]
    parts += ["r%d: ref(qualifiedName: $r%d) { name }" % (i, i) for i in range(len(alone))]
    query = "query(%s) { repository(owner: $owner, name: $name) { %s } }%s" % (", ".join(given), " ".join(parts), _FRAGMENT)
    args = ["api", "graphql", "--hostname", group.host, "-f", "query=" + query, "-f", "owner=" + owner, "-f", "name=" + name]
    for i, n in enumerate(numbers):
        args += ["-F", "n%d=%d" % (i, n)]
    for i, b in enumerate(branches):
        args += ["-f", "b%d=%s" % (i, b)]
    for i, b in enumerate(alone):
        args += ["-f", "r%d=refs/heads/%s" % (i, b)]
    return args, numbers, branches, left


def _is_of(card: dict, group: _Group) -> bool:
    """Whether a pull request's card is of this repository: by its own address, or, without one, by a folder that says so."""
    host = _host_of(card)
    return host == group.host if host else bool(group.roots)


def _at(item: dict) -> float:
    """When GitHub last answered for a card."""
    at = item["github"].get("at") if isinstance(item.get("github"), dict) else None
    return at if isinstance(at, (int, float)) else 0


class _Answer:
    def __init__(self, group: _Group, at: float):
        self.group, self.at, self.why, self.answered = group, at, None, False
        self.since = at          # the oldest answer of all that is known of its cards
        self.prs: dict = {}      # number -> what GitHub said of it
        self.branches: dict = {}  # branch asked for -> the numbers of its pull requests, never a fork's
        self.heads: dict = {}    # open pull request without a fork -> the folder that has its branch
        self.joins: dict = {}    # branch card -> (the head it had, the pull request it is)
        self.deleted: set = set()  # the branches asked for that GitHub does not have
        self.gone: dict = {}     # branch card -> whether nothing of it is left
        self.missing = False     # GitHub shows no repository by this name
        self.renamed: Optional[str] = None   # what GitHub calls it, when that is another name
        self.moved_to: Optional[str] = None  # the same, when no folder here uses the old one: its cards take it


def _ask_all(groups: list, places: _Places, now: float, known: dict) -> list:
    if not groups:
        return []

    def one(group: _Group) -> _Answer:
        board.REPLIES.set(None)  # this thread's own copy: a look never takes what a pane's question kept
        answer = _Answer(group, now)
        try:
            _ask(answer)
            _settle(answer, places)
        except board.GhError as e:
            # Nobody ever saw a pull request on that host, and gh has no login there: it is some other forge.
            other = e.missing and _last(known, group)["at"] is None and not group.cards and group.host not in ("github.com", *places.hosts.values())
            answer.why, answer.missing = None if other else e.reason, not other and e.reason == NO_SUCH
        except Exception as e:  # one repository's trouble is not the others'
            logger.warning("foreman: cannot read what GitHub said of a repository", exc_info=True)
            answer.answered, answer.why = False, "Foreman failed: %s" % type(e).__name__
        return answer
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        return list(pool.map(lambda job: job[0].run(one, job[1]), [(contextvars.copy_context(), g) for g in groups]))


def _ask(answer: _Answer) -> None:
    group = answer.group
    args, numbers, branches, left = _request(group)
    try:
        out = board.gh(args, group.roots[0] if group.roots else grants.store_dir())
    except board.GhError as e:
        out = e.out  # with an error, gh prints the part GitHub did answer, and fails
        if _repository(out)[0] is None:
            raise board.GhError(_repository(out)[1] or e.reason, e.missing)
    repo, why, errors = _repository(out)
    if repo is None:
        raise board.GhError(why or "GitHub's answer could not be read")
    name = str(repo.get("nameWithOwner") or "")
    if name.lower() != group.key:  # GitHub answers for the old name of one that was renamed or moved
        if not re.fullmatch(_NAME, name):
            raise board.GhError("GitHub calls this repository %s now" % detector.one_line(name or "something else", 80))
        answer.renamed = name
    checks_read = not any("statusCheckRollup" in (e.get("path") or ()) for e in errors
                          if isinstance(e, dict) and isinstance(e.get("path"), list))
    listed, missed = _nodes(repo.get("open")), left.count(0)  # one left out that was answered before has its turn again
    answer.since = min([at for at in left if at] + [answer.at])
    for node in listed or []:
        _keep(answer, node, checks_read)
    for i, n in enumerate(numbers):
        _keep(answer, repo.get("n%d" % i), checks_read)
        missed += n not in answer.prs
    for i, branch in enumerate(branches):
        found = _nodes(repo.get("b%d" % i))
        if found is None or None in found:
            missed += 1
            continue
        read = [_keep(answer, node, checks_read) for node in found]
        if None in read:
            missed += 1
            continue
        answer.branches[branch] = [pr["number"] for pr in read if pr["own"] and pr["branch"] == branch]
        if not errors and repo.get("r%d" % i, True) is None:  # with an error, nothing says that it is not there
            answer.deleted.add(branch)
    answer.answered = True
    if listed is None or None in listed:
        answer.why = "GitHub did not give all its open pull requests"
    elif missed:
        answer.why = "GitHub did not answer for %d of its changes" % missed


def _repository(out: str) -> tuple:
    """(the ``repository`` of a GraphQL answer or None, why there is none, its errors)."""
    try:
        said = json.loads(out or "null")
    except (ValueError, RecursionError):
        said = None
    said = said if isinstance(said, dict) else {}
    data, errors = said.get("data"), said.get("errors") if isinstance(said.get("errors"), list) else []
    repo = data.get("repository") if isinstance(data, dict) else None
    if isinstance(repo, dict):
        return repo, None, errors
    first = next((e for e in errors if isinstance(e, dict)), {})
    if first.get("type") == "NOT_FOUND":
        return None, NO_SUCH, errors
    return None, detector.one_line(first.get("message"), 160) if isinstance(first.get("message"), str) else None, errors


def _nodes(value: Any) -> Optional[list]:
    nodes = value.get("nodes") if isinstance(value, dict) else None
    return nodes if isinstance(nodes, list) else None


def _keep(answer: _Answer, node: Any, checks_read: bool) -> Optional[dict]:
    """One pull request as GitHub gave it, when it says at least which one, its state and its commit."""
    if not isinstance(node, dict) or node.get("state") not in ("OPEN", "CLOSED", "MERGED") \
            or not panel_api.count(node.get("number"), 1, 10 ** 9) \
            or not isinstance(node.get("headRefOid"), str) or not board._OID.fullmatch(node["headRefOid"]):
        return None

    def word(key: str) -> str:
        return node[key] if isinstance(node.get(key), str) else ""
    mergeable = word("mergeable") if word("mergeable") in ("MERGEABLE", "CONFLICTING") else "UNKNOWN"
    pr = {"number": node["number"], "title": detector.one_line(word("title"), MAX_TITLE),
          "url": panel_api.https_url(node.get("url")), "branch": word("headRefName"), "updated": word("updatedAt"),
          "own": node.get("isCrossRepository") is False, "fork": node.get("isCrossRepository") is True,
          "github": {"state": node["state"], "head": node["headRefOid"], "base": word("baseRefName"),
                     "base_oid": word("baseRefOid"), "draft": node.get("isDraft") is True, "mergeable": mergeable,
                     "ci": _ci(node.get("commits"), checks_read, mergeable == "CONFLICTING"), "at": answer.at}}
    if node["state"] != "OPEN" and _ISO.fullmatch(word("closedAt")):
        pr["github"]["ended"] = word("closedAt")
    if answer.renamed:
        pr["github"]["repo"] = answer.renamed
    answer.prs[pr["number"]] = pr
    return pr


def _ci(commits: Any, checks_read: bool, conflicting: bool) -> str:
    try:
        rollup = commits["nodes"][0]["commit"]["statusCheckRollup"]
        contexts = rollup["contexts"]["nodes"] if rollup is not None else [] if checks_read else None
    except (KeyError, IndexError, TypeError):
        return board.ci_summary(None)
    said = board.ci_summary(contexts, conflicting=conflicting)
    failing = rollup is not None and rollup.get("state") in ("FAILURE", "ERROR")  # one past the first hundred
    return "CI failing" if failing and not said.startswith("CI failing") else said


# ─── What it means for the cards, read from the clones ───────────────────────

def _settle(answer: _Answer, places: _Places) -> None:
    """Which open pull requests have their branch here, which pull request each branch card is, and which branch card has
    nothing left. Git's part, before the store is locked."""
    group = answer.group
    if group.guessed:  # a namesake on github.com, for all that is known: it closes and joins nothing
        names = {str(c["target"].get("branch")) for c in group.cards if c["target"].get("kind") == "branch"}
        if any(p["own"] and p["branch"] in names and p["github"]["state"] == "OPEN" for p in answer.prs.values()):
            answer.why = answer.why or "it has an open pull request that may be this change, and no folder here to tell"
        answer.prs.clear()
        return
    if answer.renamed and not any(group.key in there for _origin, there in places.remotes.values()):
        answer.moved_to = answer.renamed
    for pr in answer.prs.values():
        if pr["own"] and pr["github"]["state"] == "OPEN":
            root = next((r for r in group.own if pr["branch"] in (places.refs(r) or ({},))[0]), None)
            if root:
                answer.heads[pr["number"]] = root
    for card in group.cards:
        branch = str(card["target"].get("branch") or "")
        if card["target"].get("kind") != "branch" or branch not in answer.branches:
            continue
        found = [answer.prs[n] for n in answer.branches[branch]]
        found += [p for p in answer.prs.values() if p["own"] and p["branch"] == branch and p["github"]["state"] == "OPEN"]
        found.sort(key=lambda p: (p["github"]["state"] == "OPEN", p["number"]), reverse=True)
        pr = next((p for p in found if p["github"]["state"] == "OPEN" or _within(card, branch, p, group, places)), None)
        gone = pr is None and (_gone(card, branch, group.roots, places) if group.roots else
                               branch in answer.deleted and places.missing(card))
        if pr is None and gone and found:
            pr = found[0]  # what is left of the branch is its last pull request
        if pr is not None:
            answer.joins[card["id"]] = (card.get("head"), pr["number"])
        else:
            answer.gone[card["id"]] = gone


def _within(card: dict, branch: str, pr: dict, group: _Group, places: _Places) -> bool:
    """Whether a pull request that ended had all there is of the branch: one with later commits is new work."""
    tips = {card.get("head")} | {(places.refs(r) or ({},))[0].get(branch) for r in group.roots}
    head = pr["github"]["head"]
    return all(tip == head or any(Repo(r, budget=5).try_git("merge-base", "--is-ancestor", tip, head) is not None
                                  for r in group.roots) for tip in tips if tip)


def _gone(card: dict, branch: str, roots: list, places: _Places) -> bool:
    """No folder that can be read has the branch, and one of them would: the card's own, or, when that one is not there (a
    worktree that was removed), another that has the card's commit. A folder that is not there proves nothing by itself: its
    disk may only be unmounted."""
    if branch in _NOT_A_BRANCH:
        return False
    own = places.root_of(card)
    refs = {r: places.refs(r) for r in dict.fromkeys(([own] if own else []) + roots)}
    if any(seen is not None and (branch in seen[0] or branch in seen[1]) for seen in refs.values()):
        return False
    if own:
        return refs[own] is not None
    head = card.get("head")
    return bool(head) and any(seen is not None and Repo(r, budget=5).try_git("cat-file", "-e", "%s^{commit}" % head) is not None
                              for r, seen in refs.items())


def _without_github(places: _Places, known: dict, now: float, waiting: list) -> dict:
    """What changes without an answer, or {}: ``gone`` (card: whether it is) and ``repos`` (name: why nobody asked) for the
    active cards that are of no repository on GitHub, ``waiting`` for the repositories whose first turn did not come, and
    ``forget`` for the ones that nothing here is of any more: a failure of theirs would be told for ever."""
    gone, why = {}, "no folder of it here has it as a remote on GitHub"
    for card in places.elsewhere:
        if card["target"].get("kind") == "branch":
            root = places.root_of(card)
            left = _gone(card, str(card["target"].get("branch") or ""), [root] if root else [], places)
            if left != (card.get("gone") is True):
                gone[card["id"]] = left
    names = {str(c.get("repo") or "") for c in places.elsewhere}
    repos = {n: why for n in names if "/" in n and not n.startswith("local/")
             and (known.get(n, {}).get("why") != why or not known[n].get("missing"))}
    waiting = [n for n in waiting if n not in known]
    here = {key for _host, key in places.groups} | {n.lower() for n in names}
    forget = [n for n, last in known.items() if last["why"] and n.lower() not in here
              and now - last["tried"] > FORGET_SECONDS] if places.complete else []
    return {"gone": gone, "repos": repos, "waiting": waiting, "forget": forget, "at": now} if gone or repos or waiting or forget else {}


# ─── Writing it down ─────────────────────────────────────────────────────────

def _save(data: dict, meta: dict, answers: list, without: dict, scans: Iterable = (), seen: Optional[dict] = None) -> None:
    """``seen``: the folder and the commit each card had when the look began. One recorded again since is not given up."""
    moved = {c["id"] for c in data["items"] if seen is not None and seen.get(c["id"]) != (c.get("root"), c.get("head"))}
    for answer in answers:
        _save_answer(data, meta, answer, moved)
    for card in data["items"]:
        if card["id"] in without.get("gone", {}) and card["id"] not in moved:
            _set_gone(card, without["gone"][card["id"]])
    moved_names = {a.group.key for a in answers if a.moved_to}
    for name, why in without.get("repos", {}).items():
        if name.lower() in moved_names:
            continue  # its cards have another name now
        meta["repos"][name] = {"at": None, "why": why, "tried": without["at"], "fails": 0, "missing": True}
    for name in without.get("waiting", ()):
        meta["repos"].setdefault(name, {"at": None, "why": "not asked yet", "tried": 0, "fails": 0})
    for name in without.get("forget", ()):
        meta["repos"].pop(name, None)
    cards = {c["id"]: c for c in data["items"]}
    for card_id, found, holds in scans:
        if card_id in cards and inbox.head_of(cards[card_id]) == found["head"] and holds():
            cards[card_id]["evidence"] = pipeline.scan_result(**found)


def _set_gone(card: dict, gone: bool) -> None:
    if gone:
        card["gone"] = True
    else:
        card.pop("gone", None)


def _save_answer(data: dict, meta: dict, answer: _Answer, moved: Iterable = ()) -> None:
    group, last = answer.group, _last(meta["repos"], answer.group)
    if last["tried"] > answer.at or (last["at"] or 0) > answer.at:
        return  # a later look answered first
    if answer.moved_to:
        return _rename(data, meta, group.name, answer.moved_to)
    for name in [n for n in meta["repos"] if n.lower() == group.key]:
        del meta["repos"][name]  # also as a card that is gone wrote it
    for name in group.names():
        meta["repos"][name] = {"at": answer.since if answer.answered else last["at"], "why": answer.why, "tried": answer.at,
                               "fails": 0 if answer.answered else last["fails"] + 1}
        if answer.missing:
            meta["repos"][name]["missing"] = True
    if not answer.answered:
        return
    here = {}
    for card in data["items"]:
        if str(card.get("repo") or "").lower() == group.key and card["target"].get("kind") == "pr" and _is_of(card, group):
            here.setdefault(card["target"].get("number"), card)
    branch_cards = {c["id"]: c for c in data["items"] if c["target"].get("kind") == "branch"}
    for card in group.cards:
        if card["id"] in branch_cards and str(card["target"].get("branch") or "") in answer.branches:
            branch_cards[card["id"]]["github"] = {"at": answer.at}  # all there is to say of a branch: when it was answered
    for card_id, (head, number) in answer.joins.items():
        card = branch_cards.get(card_id)
        if card is not None and card.get("head") == head:  # nothing was recorded on it meanwhile
            pr = answer.prs[number]
            ended = pr["github"]["head"] if pr["github"]["state"] != "OPEN" else None
            if ended and head != ended:
                card["head"] = None  # an earlier commit of what the pull request had (``_settle``): not new work
            joined = pipeline.join(data, card["repo"], card["target"].get("branch"), number, meta, finished_head=ended)
            if joined is not None:
                here[number] = joined
    for card_id, gone in answer.gone.items():
        if card_id in branch_cards and card_id not in moved:
            _set_gone(branch_cards[card_id], gone)
    for number, pr in answer.prs.items():
        card = here.get(number)
        if card is None and number in answer.heads:
            card = here[number] = pipeline._new_item(pipeline.Ref(group.names()[0], answer.heads[number], "pr", number, pr["branch"],
                                                                  pr["title"], pr["url"]), _iso(pr["updated"]))
            data["items"].append(card)
        if card is not None:
            _set_facts(card, pr, first=last["at"] is None)
            if card["github"]["state"] == "MERGED" and card.get("stage") != "merged":
                pipeline.agent_merged(card, meta, card["github"]["head"], pipeline.now_iso())


def _rename(data: dict, meta: dict, old: str, new: str) -> None:
    """The cards of a repository that GitHub calls otherwise now, and that no folder here knows by the old name."""
    for card in [c for c in data["items"] if pipeline._same_repo(c.get("repo"), old)]:
        target, was = card["target"], card["id"]
        ref = target.get("number") if target.get("kind") == "pr" else target.get("branch")
        card["repo"], card["id"] = new, pipeline.item_id(new, str(target.get("kind")), ref)
        there = next((c for c in data["items"] if c is not card and c["id"].lower() == card["id"].lower()), None)
        if there is not None:  # one was made under the new name already
            pipeline._absorb(there, card, max(int(c.get("bounces") or 0) for c in (there, card)))
            data["items"][:] = [c for c in data["items"] if c is not card]
        pipeline._rekey(meta, was, (there or card)["id"])
    for name in [n for n in meta["repos"] if n.lower() == old.lower()]:
        del meta["repos"][name]
    said = data["follow"].pop(inbox.repo_key(old), None)
    if said is not None:
        data["follow"].setdefault(inbox.repo_key(new), dict(inbox._dict(said), repo=new))


_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _iso(value: str) -> str:
    return value if _ISO.fullmatch(value) else pipeline.now_iso()


def _set_facts(card: dict, pr: dict, first: bool) -> None:
    """``first``: GitHub had never answered for this repository, so what is there is what there already was."""
    if _at(card) > pr["github"]["at"]:
        return
    was = card["github"] if isinstance(card.get("github"), dict) else {}
    card["github"] = dict(pr["github"])
    card.pop("left", None)
    if (first and not pr["github"]["draft"]) or (was.get("baseline") is True and was.get("head") == pr["github"]["head"]):
        card["github"]["baseline"] = True
    target = card["target"]
    target["title"] = pr["title"] or target.get("title") or ""
    target["branch"], target["url"] = target.get("branch") or pr["branch"], target.get("url") or pr["url"]
    if pr["fork"]:
        card["fork"] = True


# ─── Evidence, from the clone's own commits ──────────────────────────────────

def _wants_a_scan(card: dict, now: float) -> bool:
    """An answer of the person's about an exception drops what a scan made of it (``pipeline.event_in_repo``), so its card
    is here again."""
    return card["target"].get("kind") == "pr" and not card.get("fork") and bool(board._OID.fullmatch(inbox.head_of(card))) \
        and isinstance(card.get("github"), dict) and card["github"].get("state") == "OPEN" \
        and inbox.place(card, now)[1] == "not_inspected"


def _inspect(places: _Places, answers: list, without: dict) -> list:
    """[(card, what was found, whether it still holds)] of the ones that look ready and no scan has read whole, as the cards will be once
    ``answers`` are saved."""
    with pipeline._lock:
        meta = pipeline._load_meta()
    data = copy.deepcopy(pipeline.state()[0])
    first = any(a.answered and _last(meta["repos"], a.group)["at"] is None for a in answers)
    _save(data, meta, answers, without)
    now, store, found, tries = pipeline.CLOCK(), grants.store_dir(), [], 0
    cards = sorted((c for c in data["items"] if _wants_a_scan(c, now)), key=lambda c: str(c.get("updated") or ""), reverse=True)
    deadline = time.monotonic() + (FIRST_SCAN_SECONDS if first else SCAN_SECONDS)
    for card in cards:
        key = (store, card["id"], inbox.head_of(card))
        if time.monotonic() - _unread.get(key, -RESCAN_SECONDS) < RESCAN_SECONDS:
            continue
        if tries >= (MAX_FIRST_SCANS if first else MAX_SCANS) or time.monotonic() >= deadline:
            break
        group = next((g for (host, name), g in places.groups.items() if name == str(card.get("repo") or "").lower()
                      and _host_of(card) in (None, host)), None)
        own = places.root_of(card)
        for root in dict.fromkeys(([own] if own else []) + (group.roots if group else [])):
            v = _scan(root, card, deadline)
            if v is None:
                continue  # this folder does not have the commits
            tries += 1
            if v.get("unread"):
                if len(_unread) > 500:
                    _unread.clear()
                _unread[key] = time.monotonic()
            else:
                seen = board._evidence(root, v, v["head_oid"], v["base"], pipeline.gate_from_verdict(v))
                if seen:  # None: the person took back an exception it leaned on while it was read
                    found.append((card["id"], seen, _still(v, root)))
            break
    return found


def _still(v: dict, root: str) -> Callable[[], bool]:
    """Whether the person's answers are the ones the scan read: asked as it is written, under the lock that an answer's own
    ``pipeline.event_in_repo`` takes after saving it, so one of the two always sees the other."""
    leaned, marked = ([d.get("fingerprint") for d in v[k]] for k in ("allowed_by_user", "marked"))
    return lambda: grants.first_end(leaned, root)[0] and not any(grants.is_granted(f, root) for f in marked)


def _scan(root: str, card: dict, deadline: float) -> Optional[dict]:
    """The full check of the card's pull request on the commits of ``root``, as a verdict does it (``board.inspect_here``)
    but noting nothing; None when they are not there; with ``unread`` when what came out says nothing for sure."""
    github, repo = card["github"], Repo(root, deadline=deadline)
    v = {"kind": "pr", "number": card["target"]["number"], "repo": root, "head_oid": github["head"], "base": github.get("base") or "",
         "notes": [], "blockers": [], "marked": [], "allowed_by_user": [], "errors": [], "unread": True}
    base_oid = str(github.get("base_oid") or "")
    try:
        base_rev, label = board.pr_base(repo, v, base_oid)
        if not board.inspect_here(repo, v, base_rev, label, record=False):
            return v if repo.timed_out else None
    except GitError as e:
        logger.info("foreman: cannot inspect %s: %s", card["id"], e)
        return v
    # Read against an older base than GitHub's, what the base published since may look like the change's own: only a pass
    # counts then, since it read more than the change and found nothing.
    v["unread"] = bool(repo.timed_out) or time.monotonic() >= deadline or (base_rev != base_oid and v["verdict"] != "CLEAN")
    return v
