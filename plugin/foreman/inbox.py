"""Whose turn is it? The one place that answers it, for every surface: the pane, the chip, the panels, the notices.

A change's card keeps apart what Foreman did (its stages and ``evidence``), what GitHub last said (``github``) and what the
person put off (``later``). ``inbox`` reads the three and says in which view the change is and how many things wait for the
person. It decides nothing else: it approves, unblocks and merges nothing, and a merge checks everything again.

- A pull request is ready only by a scan of the whole change at its present head (``evidence``). Without one it is "not
  inspected", and that is said: a zero that hides something not looked at is not a zero.
- GitHub's failing checks are shown and never decide (rule 13).
- What could not be asked changes no view: the last answer stays, with its age.

Standard library only, no import from the package and no input or output: ``panel_api`` loads this file by path. It takes
cards as they are stored, so whatever does not have the documented shape counts as not known.

What a card may carry besides its documented shape (a version that does not know them leaves them as they are)::

    "github":   {"state": "OPEN|CLOSED|MERGED", "head": sha, "base": "main", "draft": bool,
                 "mergeable": "MERGEABLE|CONFLICTING|UNKNOWN", "ci": "CI passing", "at": <epoch>}
    "evidence": {"head": sha, "base": "main", "status": "pass|fail|pending", "detail": "...", "until": <epoch> | null, "at": <epoch>}
                 # of the whole change, never of a part; ``until``: when an exception it relies on ends
    "later":    {"head": sha, "base": "main", "at": <epoch>}       # "Not now", until the change is another
    "stuck":    {"head": sha | null, "why": "...", "at": <epoch>}  # the agent could not get past the review
    "gone":     true                                               # no pull request, and neither its branch nor its folder is there
    "left":     true                                               # the person stopped following its repository

What the person said of a whole repository is beside the cards, by ``repo_key``: ``{"acme/shop": {"as": "trials" | "left", "at": <epoch>}}``.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

YOURS, BLOCKED, MOVING, HISTORY = VIEWS = ("yours", "blocked", "moving", "history")
TRIALS = "trials"    # what the person said of a repository: its changes are for trying things, and count nowhere
LEFT = "left"        # they stopped following it: nobody asks GitHub about it until something is recorded there again
SAME_LOOK = 3600.0   # answers this close to the newest one are of the same round of looks


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _word(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _stage(item: dict, name: str) -> dict:
    stages = item.get("stages")
    return next((s for s in stages if isinstance(s, dict) and s.get("name") == name), {}) if isinstance(stages, list) else {}


def _same_base(one: Any, other: Any) -> bool:
    """By name, and only when both are known: a merge into the base must not empty the list."""
    return not _word(one) or not _word(other) or one == other


def _number(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def head_of(item: dict) -> str:
    """The change's present head: GitHub's for a pull request it answered about, else the card's own."""
    return _word(_dict(item.get("github")).get("head")) or _word(item.get("head"))


def evidence_of(item: dict, now: float) -> dict:
    """The whole-change scan that speaks for the change as it is now, or {}: another head, another base or an exception
    that ended since, and it no longer does."""
    ev, github = _dict(item.get("evidence")), _dict(item.get("github"))
    until = _number(ev.get("until"))
    if not _word(ev.get("head")) or ev["head"] != head_of(item) or not _same_base(ev.get("base"), github.get("base")):
        return {}
    return {} if until is not None and until <= now else ev


def put_off(item: dict) -> bool:
    later = _dict(item.get("later"))
    return bool(_word(later.get("head"))) and later["head"] == head_of(item) \
        and _same_base(later.get("base"), _dict(item.get("github")).get("base"))


def _stuck(item: dict) -> bool:
    stuck = item.get("stuck")
    return isinstance(stuck, dict) and (not _word(stuck.get("head")) or stuck["head"] == head_of(item))


def _review_blocks(item: dict) -> bool:
    """The last review, when it is of the present head."""
    head = head_of(item)
    return (not _word(item.get("head")) or not head or item["head"] == head) and _stage(item, "review").get("status") == "fail"


def repo_key(repo: Any, root: Any = "") -> str:
    """A repository's one name: GitHub's in lower case, or, for one with no remote, its name and its whole folder."""
    repo = _word(repo)
    return "%s at %s" % (repo, _word(root)) if repo.startswith("local/") else repo.lower()


def followed_as(follow: Any, repo: Any, root: Any = "") -> str:
    """``TRIALS``, ``LEFT`` or "" for a repository like any other."""
    said = _dict(_dict(follow).get(repo_key(repo, root))).get("as")
    return said if said in (TRIALS, LEFT) else ""


def place(item: dict, now: float, asked: bool = False) -> tuple:
    """(view, why) of one card. ``asked``: a question about merging it is open right now."""
    github, stage = _dict(item.get("github")), item.get("stage")
    state, is_pr = github.get("state"), _dict(item.get("target")).get("kind") == "pr"
    if stage == "merged" or state == "MERGED":
        return HISTORY, "merged"
    if is_pr and state == "CLOSED":
        return HISTORY, "closed"
    if stage == "rejected" and state != "OPEN":
        return HISTORY, "rejected"
    if asked:
        return YOURS, "question"
    if item.get("left") is True:
        return HISTORY, "left"
    if not is_pr:
        if item.get("gone") is True:
            return HISTORY, "gone"
        if _stuck(item):
            return YOURS, "stuck"
        if _stage(item, "gate").get("status") == "fail":
            return BLOCKED, "gate"
        return (BLOCKED, "review") if _review_blocks(item) else (MOVING, "branch")
    if stage == "rejected" and (not _word(item.get("head")) or item["head"] == head_of(item)):
        return BLOCKED, "rejected"
    if _stuck(item):
        return YOURS, "stuck"
    if github.get("draft") is True:
        return MOVING, "draft"
    if github.get("mergeable") == "CONFLICTING":
        return BLOCKED, "conflicts"
    evidence = evidence_of(item, now)
    if evidence.get("status") == "fail":
        return BLOCKED, "gate"
    if _review_blocks(item):
        return BLOCKED, "review"
    if evidence.get("status") == "pending":
        return MOVING, "waits"  # an exception, which counts by itself, or something that could not be inspected
    if evidence.get("status") != "pass":
        return MOVING, "not_inspected"
    return (YOURS, "ready") if state == "OPEN" else (MOVING, "not_checked")


def ended(item: dict) -> str:
    """When a finished change ended, as GitHub or its card says it; else when it last moved. ISO, in UTC."""
    return _word(_dict(item.get("github")).get("ended")) or _word(item.get("updated"))


def _by_the_person(item: dict, start: str) -> bool:
    events = item.get("events")
    return isinstance(events, list) and any(isinstance(e, dict) and _word(e.get("text")).startswith(start) for e in events)


def say(item: dict, why: str) -> str:
    """Why a change is where it is, in one line. Of a finished one, who ended it and where: what Foreman did not see is told as
    GitHub's, never as the person's."""
    base = _word(_dict(item.get("github")).get("base"))
    if why == "gate":
        ev = _dict(item.get("evidence"))
        said = ev if ev.get("status") == "fail" and ev.get("head") == head_of(item) else _stage(item, "gate")
        rules = _word(said.get("detail")).partition(": ")[2].partition(";")[0]
        return "blocked by the gate" + (": " + rules if rules else "")
    if why == "conflicts":
        return "conflicts with " + (base or "its base")
    if why == "stuck":
        return "the agent is stuck" + (": " + _word(_dict(item.get("stuck")).get("why")) if _word(_dict(item.get("stuck")).get("why")) else "")
    if why == "merged":
        yours = item.get("stage") == "merged" and _stage(item, "owner").get("status") == "approved"
        if item.get("stage") == "merged" and _word(_dict(item.get("agent_merge")).get("under")):
            return "merged on GitHub, after Foreman let the agent merge it, under " + item["agent_merge"]["under"]
        return "merged by you, from Foreman" if yours else "merged on GitHub"
    if why == "closed":
        return "closed by you, from Foreman" if _by_the_person(item, "Rejected and closed") else "closed on GitHub, not merged"
    return WORDS.get(why, why)


WORDS = {"ready": "ready for your decision", "question": "its merge waits for your answer", "review": "blocked by the review",
         "rejected": "you rejected it", "draft": "a draft", "waits": "waits for an exception, or could not be inspected",
         "not_inspected": "its present commit was not inspected", "not_checked": "not checked on GitHub yet",
         "branch": "no pull request yet", "fork": "a fork's: it does not count as yours", "gone": "its branch is gone",
         "left": "you stopped following its repository"}


def _key(repo: Any, number: Any) -> tuple:
    return _word(repo).lower(), _number(number)


def inbox(items: Iterable, asks: int = 0, questions: Iterable = (), choices: int = 0, repos: Any = None,
          now: float = 0.0, problem: Optional[str] = None, follow: Any = None, trial_asks: int = 0) -> dict:
    """The person's inbox::

        {"total": 4,                          # the only number: what waits for the person now
         "rows": {card id: {"view", "why", "later", "trials"}},
         "counts": {"yours", "blocked", "moving", "history", "later", "trials"},  # each card in one of them
         "asks": n,                           # exceptions that wait for a yes or a no, in ``total`` too
         "not_inspected": n,                  # open pull requests whose present commit no gate has read
         "held": n,                           # open ones the gate has a question about, when no exception waits for an answer
         "checked": <epoch> | None,           # since when all of it holds: the oldest answer that counts
         "repos": n,                          # the repositories that answer speaks for
         "unchecked": [{"repo", "why", "missing"}],  # repositories that GitHub did not answer for: with changes under way, or known
                                              # and asked in vain, which may have some. ``missing``: GitHub shows none by that name
         "problem": None | "...",             # the state could not be read
         "certain": bool}                     # False: a zero must say what is not known

    ``questions``: (repository, number) of each merge asked right now. ``choices``: other questions open. ``repos``: what
    GitHub answered per repository, ``{"owner/name": {"at": <epoch>, "why": None | "..."}}``. ``follow``: what the person said
    of each repository. A change of one for trials has its place and is in no number but ``trials``, unless its merge is being
    asked right now; its ``trial_asks`` exceptions neither. Every other card counts, however many are shown."""
    asked = {_key(*q) for q in questions}
    rows, counts, active = {}, dict.fromkeys(VIEWS + ("later", TRIALS), 0), set()
    counts[TRIALS] = max(0, trial_asks)
    not_inspected = held = 0
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        target = _dict(item.get("target"))
        in_question = target.get("kind") == "pr" and _number(target.get("number")) is not None and _key(item.get("repo"), target.get("number")) in asked
        view, why = place(item, now, in_question)
        if why != "question" and followed_as(follow, item.get("repo"), item.get("root")) == TRIALS:
            rows[item["id"]] = {"view": view, "why": why, "later": False, "trials": True}
            counts[TRIALS] += 1
            continue
        later = view == YOURS and why == "ready" and put_off(item)
        rows[item["id"]] = {"view": view, "why": why, "later": later, "trials": False}
        counts["later" if later else view] += 1
        not_inspected += why == "not_inspected"
        held += why == "waits"
        if view != HISTORY and "/" in _word(item.get("repo")) and not item["repo"].startswith("local/"):
            active.add(item["repo"])
    held = 0 if asks > 0 else held  # the exceptions that wait are what holds them, and they count by themselves
    known = {k: v for k, v in _dict(repos).items() if isinstance(k, str) and not followed_as(follow, k)}
    unchecked, times = [], []

    def failed(repo: str, said: dict, why: str) -> dict:
        return {"repo": repo, "why": why, "missing": said.get("missing") is True}
    for repo in sorted(active):
        said = _dict(known.get(repo))
        at = _number(said.get("at"))
        if at is not None:
            times.append(at)
        if at is None or said.get("why"):
            unchecked.append(failed(repo, said, _word(said.get("why")) or "not asked yet"))
    seen, quiet = {repo.lower() for repo in active}, []
    for repo in sorted(known):
        said = _dict(known[repo])
        if repo.lower() in seen:
            continue
        if _word(said.get("why")):
            unchecked.append(failed(repo, said, said["why"]))
        elif _number(said.get("at")) is not None:
            quiet.append(said["at"])
    complete = len(times) == len(active)
    # One with nothing under way was looked at too, when its answer is of the same round: a zero can say since when.
    quiet = [at for at in quiet if max(times + quiet) - at <= SAME_LOOK]
    return {"total": counts[YOURS] + max(0, asks) + max(0, choices), "rows": rows, "counts": counts, "asks": max(0, asks),
            "not_inspected": not_inspected, "held": held, "checked": min(times or quiet, default=None) if complete else None,
            "repos": len(times) + len(quiet),
            "unchecked": unchecked, "problem": problem or None,
            "certain": not (problem or unchecked or not_inspected or held)}


def sentence(box: dict, now: float) -> str:
    """The first line of every surface: the number, and what is not known when that could change it."""
    return " · ".join(part for part in headline(box, now) if part)


def headline(box: dict, now: float) -> tuple:
    """``sentence`` in its two parts: what a surface says big, and what it says small, or ""."""
    n = box["total"]
    if box["problem"]:
        return "Foreman cannot read its own state (%s): it does not know what waits for you" % box["problem"], ""
    said = "Nothing needs your decision" if not n else "%d thing%s need%s your decision" % (n, "" if n == 1 else "s", "s" if n == 1 else "")
    if box["certain"]:
        return said, "checked %s" % ago(now - box["checked"]) if box["checked"] is not None else ""
    if not n:
        said = "Nothing needs your decision as far as Foreman knows"
    parts = []
    if box["not_inspected"]:
        parts.append("%d open pull request%s not inspected" % (box["not_inspected"], "" if box["not_inspected"] == 1 else "s"))
    if box["held"]:
        parts.append("%d with something the gate could not settle" % box["held"])
    if box["unchecked"]:
        parts.append("%d repositor%s not checked on GitHub" % (len(box["unchecked"]), "y" if len(box["unchecked"]) == 1 else "ies"))
    return said, " · ".join(parts)


def ago(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return "just now"
    for size, name in ((1440, "d"), (60, "h"), (1, "min")):
        if minutes >= size:
            return "%d %s ago" % (minutes // size, name)
    return "just now"
