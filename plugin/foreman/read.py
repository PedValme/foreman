"""What the Desktop pane reads to be worked from: the repositories, one repository, one change and what waits for the
person (``ctx.register_rpc("read")``, read-only).

- One core: every verdict, reason, CI phrase, readiness and coverage comes from the function its ``/foreman`` command uses,
  as data. Unlike the command, nothing is recorded: a marked finding is not noted as waiting, no gate goes on the line. What
  waits for the person asked with ``look`` is the exception: GitHub's facts are saved first (``reconcile``). And ``offer``
  notes that the question about the review was shown.
- The call shares the chat's connection with everything the person sends, and ``gh`` or a verdict may take a minute. So
  the work runs in a thread, one per question; what is not ready after ``WAIT_SECONDS`` is ``{"pending": true}``, and when
  it lands an event makes the pane ask again.
- Answers are kept in memory only, few, for ``LOCAL_SECONDS`` and while Foreman's own state stays the same: a verdict
  must not outlive an edit or an allow. What gh said is kept apart, for ``GITHUB_SECONDS`` and while the repository's own
  changes on the line stay where they are.
- An empty ``waits`` is not "ready to merge": a merge queue or GitHub's own protection can still refuse. The merge says so.
- What a pull request, a branch, a file or a model says goes through ``panel_api``'s normalisers, bounded.
"""
from __future__ import annotations

import calendar
import contextvars
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Optional

from . import act, board, commands, detector, gate, grants, inbox, notify, offer, panel_api, pipeline, reconcile, review, running, where
from .detector import MARKER, GitError, Repo
from .verdicts import ALL, CLEAN

logger = logging.getLogger(__name__)

WAIT_SECONDS = 1.0
GITHUB_SECONDS = 60.0
LOCAL_SECONDS = 5.0
LANDED_SECONDS = 10.0  # an answer that came after "pending" serves every call this long, even a ``fresh`` one
MAX_ASKS = 40
MAX_REPLIES = 20
MAX_WORKERS = 12
MAX_ROWS = 50
MAX_ISSUES = 100
MAX_WORDS = 1000
MAX_LINE = 300
MAX_FILE_BYTES = 1024 * 1024
WAITS = ("ready", "awaiting_owner")  # the stages that were the person's turn; what waits now is ``inbox.py``'s to say


class Unanswered(Exception):
    """The question has no answer here; its text says why."""


def _said(value: Any, limit: int = panel_api.MAX_SHORT) -> str:
    return panel_api.text(value, limit) or ""


def _number(value: Any) -> Optional[int]:
    return panel_api.count(value, 1, 10 ** 9)


def _slug(root: str) -> str:
    try:
        return review.slug_of(Repo(root, budget=5))
    except GitError:
        return ""


def _name(root: str) -> str:
    return _said(os.path.basename(root) or root)


class _Replies:
    def __init__(self, line: tuple):
        self.line, self.began, self.at, self.said = line, time.monotonic(), pipeline.now_iso(), {}


_replies: dict = {}  # (data directory, repository, what is asked) -> what gh said for it


def _github(root: str, about: tuple, fresh: bool) -> _Replies:
    """From here on this work's gh calls are answered with what gh said for the same question, while that holds."""
    line = tuple((i["id"], i.get("stage"), i.get("updated")) for i in pipeline.items_for(_slug(root), root))
    key = (grants.store_dir(), root) + about
    with _lock:
        got = _replies.pop(key, None)
        if got is None or fresh or got.line != line or time.monotonic() - got.began >= GITHUB_SECONDS:
            got = _Replies(line)
        _replies[key] = got
        while len(_replies) > MAX_REPLIES:
            del _replies[next(iter(_replies))]
    board.REPLIES.set(got.said)
    return got


# ─── Parts of the answers ────────────────────────────────────────────────────

def _label(rule: Any) -> str:
    return detector.FIXES.get(rule, (_said(rule),))[0]


def _reasons(v: dict, root: str) -> tuple:
    """(why the verdict is not CLEAN, how many more there are). A marked finding has an ``id`` once it is among the ones
    ``/foreman allow`` can name."""
    marked = v.get("marked") or []
    ids = grants.pending_ids(root) if marked else {}
    rows = [{"rule": _said(d.get("rule")), "label": _label(d.get("rule")), "file": _said(d.get("file"), panel_api.MAX_TEXT),
             "line": _number(d.get("line")), "message": _said(d.get("message"), MAX_WORDS), "fix": _said(d.get("fix"), MAX_WORDS),
             "marked": waits, "id": ids.get(d.get("fingerprint")) if waits else None,
             "covers": commands._covers(str(d.get("rule") or "")) if waits else None}
            for waits, found in ((False, v.get("blockers") or []), (True, marked)) for d in found]
    rows += [{"rule": None, "label": "could not inspect", "file": None, "line": None, "message": _said(e, MAX_WORDS),
              "fix": None, "marked": False, "id": None, "covers": None} for e in v.get("errors") or []]
    return rows[:MAX_ROWS], max(0, len(rows) - MAX_ROWS)


def _verdict(v: dict, root: str) -> dict:
    """``{"verdict", "reasons", "more", "problem"}``; ``verdict`` is None when there is none, and ``problem`` says why."""
    word = v.get("verdict")
    problem = v.get("error") or (None if word in ALL else v.get("message") or "no verdict")
    reasons, more = _reasons(v, root)
    return {"verdict": None if problem else word, "reasons": reasons, "more": more,
            "problem": _said(problem, panel_api.MAX_TEXT) if problem else None}


def _branch_verdict(root: str, branch: str, keys: tuple) -> dict:
    try:
        return board.branch_verdict(root, branch, keys, record=False)
    except GitError as e:
        return {"verdict": "ERROR", "message": str(e), "name_branch": branch}


def _on_the_line(item: Optional[dict], head: Optional[str]) -> Optional[dict]:
    """A change's place on Foreman's line. ``stale``: what it says is of another commit than ``head``."""
    if item is None:
        return None
    shown = panel_api.normalize_item(item) or {}
    return dict({"stage": _said(pipeline.shown_stage(item)), "text": _said(pipeline.line(item), 400),
                 "stale": item["head"] != head if item.get("head") and head else None},
                **{k: shown.get(k) for k in ("stages", "bounces", "max_bounces")})


def _facts(pr: dict, name: str) -> dict:
    """What GitHub says of a pull request, from one entry of its list."""
    mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
    return {"draft": bool(pr.get("isDraft")), "mergeable": _mergeable(mergeable),
            "ci": board.ci_summary(pr.get("statusCheckRollup"), conflicting=mergeable == "CONFLICTING"),
            "closes": _closes(board.closing_refs(pr, name))}


def _mergeable(word: Any) -> str:
    return word if word in ("MERGEABLE", "CONFLICTING") else "UNKNOWN"


def _closes(refs: list) -> list:
    return [_said(ref) for ref in refs[:20]]


def _is_for_trials(slug: str, root: str) -> bool:
    return inbox.followed_as(pipeline.state()[0].get("follow"), slug, root) == inbox.TRIALS


# ─── repositories ────────────────────────────────────────────────────────────

def _repositories(repo: Optional[str], change: Optional[str], keys: tuple, fresh: bool) -> dict:
    """The ones to choose from, the chat's own first."""
    here, how = board.CHAT.get()[:2]
    found = board.candidates(keys, "local")
    at = board._same_place(here) if here else None
    mine = [(root, why) for root, why in found if board._same_place(root) == at]
    if here:
        found = [(here, board._how(how))] + [f for f in found if f not in mine]
    names, short = [_name(root) for root, _why in found], board._short_names([root for root, _why in found])
    rows = []
    for name, (root, why) in zip(names, found):
        slug = _slug(root)
        waiting = where._waiting(root, slug)[2]
        rows.append({"path": _said(root, 4096), "name": name if names.count(name) == 1 else _said(short[root]),
                     "why": _said(why, panel_api.MAX_TEXT), "current": root == here, "waiting": waiting,
                     "trials": _is_for_trials(slug, root)})
    return {"repositories": rows}


# ─── repository ──────────────────────────────────────────────────────────────

def _repository(repo: Optional[str], change: Optional[str], keys: tuple, fresh: bool) -> dict:
    root = _root(repo)
    github = _github(root, ("repository",), fresh)
    v = _branch_verdict(root, "", keys)
    branch = dict({"name": _said(v.get("name_branch")), "base": _said(v.get("base")) or None,
                   "commits": panel_api.count(v.get("commits_ahead"), 0, 10 ** 9),
                   "uncommitted": panel_api.count(v.get("uncommitted_files"), 0, 10 ** 9)}, **_verdict(v, root))
    snap, slug, reason = None, _slug(root), board._local_has_github(root)
    if reason is None:
        try:
            snap = board.snapshot(root)
        except board.GhError as e:
            reason = e.reason
    prs, issues, own = [], [], slug
    if snap is not None:
        slug = snap["name"] or slug
        line: dict = {}
        for item in pipeline.items_for(slug, root):
            line.setdefault(item["target"].get("number"), item)
        for pr in snap["prs"][:MAX_ROWS]:
            number = _number(pr.get("number"))
            if number is not None:
                prs.append(dict({"number": number, "title": _said(pr.get("title"), panel_api.MAX_TITLE),
                                 "branch": _said(pr.get("headRefName")), "url": panel_api.https_url(pr.get("url")),
                                 "line": _on_the_line(line.get(number), pr.get("headRefOid"))}, **_facts(pr, slug)))
        closed = board._closed_numbers(snap["prs"], slug)
        issues = [{"number": i["number"], "title": _said(i.get("title"), panel_api.MAX_TITLE),
                   "url": panel_api.https_url(i.get("url"))}
                  for i in snap["issues"][:MAX_ISSUES] if _number(i.get("number")) and i["number"] not in closed]
    return {"name": _name(root), "slug": _said(slug), "path": _said(root, 4096), "branch": branch, "prs": prs, "issues": issues,
            "trials": _is_for_trials(own, root), "read_at": github.at, "github": _said(reason, panel_api.MAX_TEXT) if reason else None}


# ─── change ──────────────────────────────────────────────────────────────────

def _same_base(made: Any, today: Any) -> bool:
    """A branch's review names its base as the clone does (``origin/main``, ``upstream/main`` in a fork's), a pull
    request's as GitHub does."""
    made, today = str(made or ""), str(today or "")
    return not made or not today or made == today or made.partition("/")[2] == today or today.partition("/")[2] == made


def _stored(v: dict, slug: str, root: str) -> tuple:
    """``_last``, and stale too when it was made against another base (a pull request that was retargeted)."""
    rec, stale = _last(v, slug, root)
    if rec and stale is False and not _same_base((rec.get("target") or {}).get("base"), v.get("base")):
        stale = True
    return rec, stale


def _last(v: dict, slug: str, root: str) -> tuple:
    """(the last stored review of the change or None, whether it is of something else than what is there now: None when
    what is there now is not known)."""
    head = v.get("head_oid") or ""
    if v["kind"] == "pr":
        rec = board.stored_review(slug, v["number"], head, v.get("head") or "", root)
        return (rec, False) if rec else (review.load(slug, "pr", str(v["number"])), True if head else None)
    name = v.get("name_branch") or ""
    if v.get("current"):
        rec = review.load(slug, "worktree", name, root)
        if rec:  # the uncommitted changes are part of it, so its commit does not tell
            return rec, rec.get("diff_sha") != review.diff_sha(review.worktree_diff(Repo(root, budget=20))[0])
    rec = review.load(slug, "branch", name, root)
    return rec, bool(rec) and (rec.get("head") != head or bool(v.get("uncommitted_files")))


def _held(v: dict, slug: str, root: str) -> list:
    """The reviews that block this change, whoever made them (``review.blocks_of``)."""
    if v["kind"] == "pr":
        return [] if v.get("error") else review.held_by_pr(root, v)
    if not v.get("current"):
        return []
    commit = "" if v.get("uncommitted_files") else review.commit_of(
        {"slug": slug, "head": v.get("head_oid"), "target": {"kind": "branch", "base": v.get("base")}})
    return review.blocks_of(review.diff_sha(review.worktree_diff(Repo(root, budget=20))[0]), commit)


def _review(v: dict, pr: Optional[dict], slug: str, root: str) -> tuple:
    """(the stored review to show or None, whether it stops a merge). ``pr``: the branch as its pull request, when that
    has exactly what is here; its own review comes first."""
    try:
        rec, stale = _stored(pr, slug, root) if pr else (None, None)
        if not rec or stale is not False:
            mine, old = _stored(v, slug, root)
            if mine and (not rec or old is False):
                rec, stale = mine, old
        held = _held(v, slug, root)
        if held and not (rec and stale is False and any(review.identity(rec) == review.identity(h) for h in held)):
            rec, stale = held[-1], False  # another reviewer's, or of another commit with this same diff: it holds
        if not rec:
            return None, False
        rec = dict(rec, findings=[f for f in rec.get("findings") or [] if isinstance(f, dict)])
        if stale is False and v.get("verdict") in ALL:  # as a merge reads it: the detector's part is always today's
            _found, blocked, word, errors = review._det_from_verdict(v)
            rec["deterministic"] = {"blocked": blocked, "verdict": word, "errors": errors}
            rec["verdict"] = review._final_verdict(rec, blocked, (rec.get("coverage") or {}).get("complete", True))
        m, findings = rec.get("model") or {}, rec["findings"]
        blocks = stale is False and any(f.get("severity") == "BLOCKING" for f in findings)
        return {"verdict": _said(rec.get("verdict")), "detail": _said(pipeline.review_status(rec)[1], panel_api.MAX_TEXT),
                "model": _said(review.reviewer_of(m)) if m else None, "same_model": m.get("same_as_author"),
                "at": panel_api.text(rec.get("time"), 40), "stale": stale,
                "findings": [{"severity": _said(f.get("severity")), "file": _said(f.get("file"), panel_api.MAX_TEXT),
                              "line": _number(f.get("line")), "title": _said(f.get("title"), panel_api.MAX_TITLE),
                              "why": _said(f.get("why"), MAX_WORDS), "fix": _said(f.get("fix"), MAX_WORDS)}
                             for f in findings[:MAX_ROWS]],
                "more": max(0, len(findings) - MAX_ROWS), "error": panel_api.text(rec.get("error"), panel_api.MAX_TEXT)}, blocks
    except Exception:  # a damaged record is no review
        logger.warning("foreman: cannot read the stored review", exc_info=True)
        return None, False


def _waits(v: dict, blocks: bool, note: str, unpushed: str) -> list:
    """What Foreman knows is missing before the change can merge, in the words a merge refuses with. CI is not here: it
    never decides. Empty is not "ready": a merge queue or GitHub's own protection can still refuse."""
    if v.get("state") and v["state"] != "OPEN":
        return []
    out = []
    if v.get("verdict") not in ALL or v.get("error"):
        out.append(("verdict", "Foreman cannot compute a verdict."))
    elif v["verdict"] != CLEAN:
        out.append(("verdict", board.NOT_CLEAN[v["verdict"]]))
    if note:
        out.append(("pull_request", note))
    elif v.get("mergeable"):
        out += board.holds(v)
    if unpushed:
        out.append(("unpushed", unpushed))
    if blocks:  # the only one that does not stop a merge: the person may merge over it
        out.append(("review", board.REVIEW_BLOCKS))
    return [{"kind": kind, "text": _said(text, panel_api.MAX_TEXT)} for kind, text in out]


def _ask_again(github: _Replies, v: dict) -> None:
    if v.get("error") and v.get("head_oid") and not any(isinstance(r, board.GhError) for r in github.said.values()):
        github.said.clear()  # it moved while it was read: the next look asks again


def _change(repo: Optional[str], change: Optional[str], keys: tuple, fresh: bool) -> dict:
    root, note, unpushed, own = _root(repo), "", "", None
    github = _github(root, ("change", change), fresh)
    if change and change.isdigit():
        number, reason = int(change), board._local_has_github(root)
        v = board.pr_verdict(root, number, record=False) if reason is None else \
            {"kind": "pr", "number": number, "verdict": "UNKNOWN", "error": reason}
        slug, branch, title, url = v.get("name") or _slug(root), v.get("head") or "", v.get("title"), v.get("url")
        facts = {"draft": v["draft"], "mergeable": _mergeable(v["mergeable"]), "ci": v["ci"], "closes": _closes(v["closes"])} \
            if "ci" in v else None
        _ask_again(github, v)
        ref = pipeline.Ref(slug, root, "pr", number, branch=branch)
    else:
        v = _branch_verdict(root, change or "", keys)
        v["kind"] = "branch"
        slug, branch, title, url, number, facts = _slug(root), v.get("name_branch") or "", None, None, None, None
        pr, note = board.open_pr_of(root, branch)
        if pr is not None and (pr.get("isCrossRepository") or _number(pr.get("number")) is None):
            pr, note = None, "No open pull request for this branch."  # a fork's branch of the same name
        if pr is not None:
            number, title, url, facts = pr["number"], pr.get("title"), pr.get("url"), _facts(pr, slug)
            v.update(number=number, draft=facts["draft"], mergeable=facts["mergeable"])
            if pr.get("headRefOid") != v.get("head_oid") or v.get("uncommitted_files"):
                unpushed = ("the pull request does not have these changes yet: its head is %s, not this branch as it is here."
                            % (_said(pr.get("headRefOid"))[:7] or "not known"))
            else:
                own = dict(v, kind="pr", head=branch, base=pr.get("baseRefName"))
        ref = pipeline.Ref(slug, root, "branch", branch=branch)
    head = v.get("head_oid") if panel_api._SHA.match(v.get("head_oid") or "") else None
    item = pipeline.find(ref)
    known = item["target"] if item else {}  # what Foreman remembers of it, where GitHub did not answer
    line = _on_the_line(item, head)
    if line is not None:
        shown = panel_api.normalize_item(item) or {}
        line.update({k: shown.get(k) for k in ("events", "updated")})
    stored, blocks = _review(v, own, slug, root)
    return dict({"number": number, "branch": _said(branch or known.get("branch")),
                 "title": _said(title or known.get("title"), panel_api.MAX_TITLE),
                 "url": panel_api.https_url(url or known.get("url")), "base": _said(v.get("base")) or None, "head": head,
                 "state": _said(v.get("state")) or None, "review": stored, "line": line, "waits": _waits(v, blocks, note, unpushed),
                 "slug": _said(slug), "path": _said(root, 4096), "read_at": github.at},
                **(facts or {"draft": None, "mergeable": None, "ci": None, "closes": []}), **_verdict(v, root))


# ─── rejection ───────────────────────────────────────────────────────────────

MAX_COMMENT = 65536  # GitHub takes no longer one


def _rejection(repo: Optional[str], change: Optional[str], keys: tuple, fresh: bool) -> dict:
    """The comment a rejection would post: ``before`` + ``after``, or ``before`` + ``note_heading`` + the note +
    ``after``. These three keep their line breaks; their outside words were cleaned as the comment's are."""
    root, number = _root(repo), int(change)
    reason = board._local_has_github(root)
    if reason:
        raise Unanswered("GitHub is not available here: %s." % reason)
    github = _github(root, ("rejection", change), fresh)
    v = board.pr_verdict(root, number, record=False)
    _ask_again(github, v)
    head = v.get("head_oid") or ""
    if not board._OID.fullmatch(head):  # a rejection is held to the commit the person saw
        raise Unanswered("Foreman cannot read PR #%d: %s." % (number, str(v.get("error") or "no head commit").rstrip(".")))
    parts = before, heading, after = board.reject_parts(v, board.review_to_post(v, root))
    if len(before) + len(after) > MAX_COMMENT:
        raise Unanswered("The reasons are longer than a comment on GitHub can be.")
    return {"number": number, "title": _said(v.get("title"), panel_api.MAX_TITLE), "url": panel_api.https_url(v.get("url")),
            "head": head, "state": _said(v.get("state")) or None, "verdict": None if v.get("error") else _said(v["verdict"]),
            "needs_note": bool(board.needs_note(v)), "before": before, "note_heading": heading, "after": after,
            "digest": board.digest_of(parts, v),
            "slug": _said(v.get("name") or _slug(root)), "path": _said(root, 4096), "read_at": github.at}


# ─── waiting ─────────────────────────────────────────────────────────────────

LINE_RULES = ("test-skipped", "check-weakened")


def _placed(entry: dict) -> tuple:
    """(path, line or None) of a finding that waits."""
    location = str(entry.get("location") or "")
    m = re.fullmatch(r"(.*):(\d{1,9})", location)
    return (m.group(1), int(m.group(2))) if m else (location, None)


def marked_line(root: str, entry: dict) -> Optional[str]:
    return _marked_line(root, entry, *_placed(entry))


def _marked_line(root: str, entry: dict, path: str, number: Optional[int]) -> Optional[str]:
    """The line a marked finding is about, read from the working tree, only when it is the very line the grant would
    bind (its fingerprint says so) and carries no secret. None for a finding about a whole file."""
    rule = entry.get("rule")
    if rule not in LINE_RULES or number is None or os.path.isabs(path) or ".." in path.split("/"):
        return None
    full = os.path.join(root, *path.split("/"))
    try:
        inside = os.path.realpath(full).startswith(os.path.realpath(root) + os.sep)
        if not inside or not os.path.isfile(full) or os.path.getsize(full) > MAX_FILE_BYTES:
            return None
        with open(full, encoding="utf-8", errors="replace", newline="") as fh:
            lines = detector.lines_of(fh.read())
    except (OSError, ValueError):
        return None
    line = lines[number - 1] if number <= len(lines) else ""
    if MARKER not in line or detector.has_secret("+" + line, path):
        return None
    if rule == "test-skipped":
        above = lines[number - 2::-1] if number > 1 else []
        mark = detector.fingerprint(rule, path, line, detector.skip_identity(line, above, lines[number:]))
    else:
        mark = detector.fingerprint(rule, path, line, version=detector._versions(Repo(root, budget=5))(path))
    return _said(line, MAX_LINE) if mark.startswith(str(entry.get("id")).partition(":")[0]) else None


def _age(at: Any) -> Optional[int]:
    """Seconds since ``at``, counted here: the window may be on another machine, with another clock."""
    try:
        then = calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ")) if isinstance(at, str) else float(at)
        return max(0, int(time.time() - then))
    except (TypeError, ValueError, OverflowError):
        return None


def _ask_github(keys: tuple, fresh: bool = False) -> None:
    """Ask GitHub before answering what waits: the chat's repository and the ones it would be offered."""
    here = board.CHAT.get()[0]
    reconcile.look(([here] if here else []) + [root for root, _why in board.candidates(keys, "local")], fresh)


def _waiting(repo: Optional[str], change: Optional[str], keys: tuple, fresh: bool, look: bool = False) -> dict:
    """The person's turn, in every repository, the chat's first and the newest first; what they put off; and, by view, the
    ones that are not their turn (``lists``), with why each is there. ``trials`` has its exceptions beside its changes. With
    ``look``, GitHub is asked first; without it, only local files are read."""
    if look:
        _ask_github(keys, fresh)
    here = board.CHAT.get()[0]
    seen = where.seen()
    box = panel_api.count_up(seen)
    rows = box["rows"]
    # The parts of a card that this file's own functions read, whatever a damaged one has in their place.
    items = [dict(i, stages=[s for s in i["stages"] if isinstance(s, dict)] if isinstance(i.get("stages"), list) else [])
             for i in seen["cards"] if rows[i["id"]]["view"] == "yours" and not rows[i["id"]]["trials"]]
    apart = {a["id"] for a in seen["asks"] if a["trials"]}
    pending = grants.pending()
    roots = {str(e.get("root") or "") for e in items} | {str(e.get("repo") or "") for e in pending}
    places = board._probe_all([r for r in roots if os.path.isabs(r)] + ([here] if here else []))
    at = board._same_place(here, places) if here else None
    slugs = {r: _slug(r) for r in roots | ({here} if here else set()) if r in places and places[r][0]}

    def row(root: str, slug: Any, age: Optional[int]) -> dict:
        slug = slug or slugs.get(root) or ""
        return {"repository": _name(root), "slug": _said(slug), "path": _said(root, 4096), "age": age,
                "current": bool(here) and ((root in places and board._same_place(root, places) == at)
                                           or bool(slug) and slug == slugs.get(here))}

    def first(rows: list) -> list:
        return sorted(rows, key=lambda r: (not r[0]["current"], r[0]["age"] is None, r[0]["age"] or 0))

    def shown(put_off: bool) -> list:
        mine = first([(row(str(i.get("root") or ""), i.get("repo"), _age(i.get("updated"))), i)
                      for i in items if rows[i["id"]]["later"] is put_off])
        return [dict({"number": _number(i["target"].get("number")), "branch": _said(i["target"].get("branch")),
                      "title": _said(i["target"].get("title"), panel_api.MAX_TITLE),
                      "url": panel_api.https_url(i["target"].get("url")), "stage": i["stage"],
                      "line": _said(pipeline.line(i), 400)}, **placed,
                     **{k: v for k, v in panel_api.placed(i, rows[i["id"]]).items() if k != "view"})
                for placed, i in mine[:MAX_ROWS]], max(0, len(mine) - MAX_ROWS)

    (changes, more), (put_off, more_off) = shown(False), shown(True)
    def listed(view: str) -> dict:
        found = [c for c in panel_api.in_order(seen["cards"], rows)
                 if (rows[c["id"]]["trials"] if view == inbox.TRIALS else rows[c["id"]]["view"] == view and not rows[c["id"]]["trials"])]
        out = []
        for c in found[:MAX_ROWS]:
            told, target = panel_api.placed(c, rows[c["id"]]), c["target"]
            root, repo = str(c.get("root") or ""), str(c.get("repo") or "")
            out.append({"number": _number(target.get("number")), "branch": _said(target.get("branch")),
                        "title": _said(target.get("title"), panel_api.MAX_TITLE), "url": panel_api.https_url(target.get("url")),
                        "repository": _name(root) if repo.startswith("local/") else _said(repo.rpartition("/")[2]), "slug": _said(repo),
                        "path": _said(root, 4096), "current": bool(here) and repo == slugs.get(here), "age": _age(told["at"]),
                        "view": told["view"], "why": told["why"], "said": told["said"], "ci": told["ci"]})
        return {"rows": out, "more": max(0, len(found) - MAX_ROWS)}

    allows, trial_allows = [], []
    for placed, e in first([(row(str(e.get("repo") or ""), "", _age(e.get("created"))), e) for e in pending]):
        into = trial_allows if panel_api.ask_id(e["key"]) in apart else allows
        if len(into) >= MAX_ROWS:
            continue
        root, (path, number) = str(e.get("repo") or ""), _placed(e)
        into.append(dict({"id": _said(e.get("id")), "rule": _said(e.get("rule")), "label": _label(e.get("rule")),
                            "file": _said(path, panel_api.MAX_TEXT), "line": number,
                            "message": _said(e.get("message"), MAX_WORDS),
                            "marked_line": marked_line(root, e) if root in slugs else None,
                            "covers": commands._covers(str(e.get("rule") or ""))}, **placed))
    told = panel_api.summary(box)
    return {"total": told["total"], "news": told["news"], "sentence": told["sentence"], "inbox": told, "changes": changes, "put_off": put_off,
            "allows": allows, "lists": {**{v: listed(v) for v in ("blocked", "moving", "history")},
                                        inbox.TRIALS: dict(listed(inbox.TRIALS), allows=trial_allows)}, "more": more + more_off + max(0, len(pending) - len(apart) - MAX_ROWS)}


# ─── settings ────────────────────────────────────────────────────────────────

def _settings() -> dict:
    """Foreman's settings as they count now, in the words of ``/foreman notify`` where it has them."""
    bound, target, last = pipeline.hermes_nudge_bound(), notify.destination(), notify.last_notice()
    who = review.reviewer_now()
    return {"auto_review": {"value": pipeline.level(), "choices": list(pipeline.LEVELS)},
            "max_bounces": {"value": pipeline.wanted_bounces(), "used": pipeline.max_bounces(), "min": 1,
                            "max": pipeline.MOST_BOUNCES, "hermes": bound if bound < pipeline.MOST_BOUNCES else None},
            "review_minutes": {"value": review.minutes_now(), "chosen": pipeline.review_minutes(),
                               "max": pipeline.MOST_MINUTES},
            "reviewer": dict(who, name=_said(who["name"]) if who["name"] else None,
                             notes=[_said(n, MAX_WORDS) for n in who["notes"]], provider=_said(who["provider"]),
                             model=_said(who["model"]), pick=review.picking()),
            "notify": {"on": notify.enabled(), "destination": _said(notify._describe(target), panel_api.MAX_TEXT),
                       "valid": notify.valid_target(target),
                       "last": last and {"kind": _said(last.get("kind"), 40), "about": _said(last.get("id"), 120),
                                         "age": _age(last.get("at")), "sent": bool(last.get("sent")),
                                         "why_not": None if last.get("sent") else _said(last.get("why_not"), 160)}},
            "can_save": callable(getattr(board._CTX, "set_config", None))}


def _commands(sid: str) -> dict:
    """The day's commands of the chat Hermes authorized this window for, and of no other."""
    with running.called_by(window=True):
        who = running.caller(where.keys_of(sid))
    return {"commands": panel_api.read_commands(os.path.join(grants.store_dir(), running.RUNNING_DIR),
                                                mine=lambda record: running.mine(record, who))}


# ─── The call ────────────────────────────────────────────────────────────────

WHAT: dict = {"repositories": _repositories, "repository": _repository, "change": _change, "rejection": _rejection,
              "waiting": _waiting}


def _root(repo: Optional[str]) -> str:
    """The chat's repository, or ``repo``, which has to be one Foreman already knows."""
    root, problem = board.known_repository(repo) if repo is not None else (board.CHAT.get()[0], None)
    if not root:
        raise Unanswered(problem or board._no_repository())
    return root


class _Ask:
    def __init__(self, state: tuple):
        self.state = self.landed = state  # Foreman's own, when the work began and when it ended
        self.done, self.told = threading.Event(), False  # told: somebody was answered "pending"
        self.answer: dict = {}
        self.ended = self.keep = 0.0

    def said(self) -> dict:
        return dict(self.answer, age=int(time.monotonic() - self.ended))

    def serves(self, state: tuple, fresh: bool) -> bool:
        age = time.monotonic() - self.ended
        if self.told and age < LANDED_SECONDS and state == self.landed:
            return True  # who was told to ask again, in any window, is not told so for ever
        return not fresh and state == self.state and age < self.keep


_lock = threading.Lock()
_asks: dict = {}  # the question -> its work under way, or its last answer


def _state() -> tuple:
    """Changes whenever Foreman's own state does: the line, what waits for an allow, the repositories."""
    out = []
    for name in (pipeline.PIPELINE_FILE, grants.GRANTS_FILE, board.STORE_FILE):
        try:
            st = os.stat(os.path.join(grants.store_dir(), name))
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _failed(e: Exception) -> str:
    return _said("Foreman failed: %s: %s" % (type(e).__name__, e), panel_api.MAX_TEXT)


def _answer(key: tuple, work: Callable[[Callable[[], None]], dict], keep: float, fresh: bool) -> dict:
    """``work``'s answer, waited for ``WAIT_SECONDS`` at most; one thread per question, however often it is asked. ``work``
    gets a function to call when it has saved something itself: its answer is of the state after that, not of one that
    changed meanwhile, or each look would ask for the next one."""
    state = _state()

    def run(ask: _Ask) -> None:
        try:
            ask.answer, ask.keep = work(lambda: setattr(ask, "state", _state())), keep
        except Unanswered as e:
            ask.answer, ask.keep = {"problem": _said(str(e), MAX_WORDS)}, LOCAL_SECONDS
        except Exception as e:
            logger.warning("foreman: cannot answer the pane", exc_info=True)
            ask.answer = {"problem": _failed(e)}
            ask.keep = LOCAL_SECONDS
        landed = _state()
        with _lock:
            ask.ended, ask.landed = time.monotonic(), landed
            ask.done.set()
            told = ask.told
        if told:
            panel_api.notify_changed()

    with _lock:
        ask = _asks.get(key)
        if ask is None or (ask.done.is_set() and not ask.serves(state, fresh)):
            under_way = [a for a in _asks.values() if not a.done.is_set()]
            if len(under_way) >= MAX_WORKERS:
                for a in under_way:
                    a.told = True  # whichever ends first makes the pane ask again
                return {"pending": True}
            ask = _Ask(state)
            # with the call's own context: Hermes keeps the profile there
            threading.Thread(target=contextvars.copy_context().run, args=(run, ask), name="foreman-read", daemon=True).start()
            _asks.pop(key, None)
            _asks[key] = ask
            for k in [k for k, a in _asks.items() if a.done.is_set()][:max(0, len(_asks) - MAX_ASKS)]:
                del _asks[k]
    if not ask.told:
        ask.done.wait(WAIT_SECONDS)
    with _lock:
        if not ask.done.is_set():
            ask.told = True
            return {"pending": True}
        return ask.said()


def read(params: Any, sid: str) -> dict:
    params = params if isinstance(params, dict) else {}
    what, cwd, repo, change = params.get("what"), params.get("cwd"), None, None
    if what in ("settings", "commands", "offer"):
        # Answered in the call: small local files, no repository, and never the value before a change.
        try:
            return dict({"what": what, "problem": None, "age": 0}, **(
                _settings() if what == "settings" else {"ask": offer.pending()} if what == "offer" else _commands(sid)))
        except Exception as e:
            logger.warning("foreman: cannot read the %s", what, exc_info=True)
            return {"problem": _failed(e)}
    if not isinstance(what, str) or what not in WHAT:
        raise act.Refused("Foreman does not know that question. Update Foreman.")
    cwd = cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None
    if what in ("repository", "change", "rejection"):
        repo = params.get("repo")
        if repo is not None and not (isinstance(repo, str) and 0 < len(repo) <= 4096):
            raise act.Refused("Foreman: that is not a repository's name.")
    if what == "change":
        change = act._change(params).strip()
    elif what == "rejection":
        change = str(act._number(params))
    fn, fresh, looks = WHAT[what], params.get("fresh") is True, what == "waiting" and params.get("look") is True
    # Without ``repo`` the key does not say which repository it is about, and the chat may move to another one.
    keep = LOCAL_SECONDS if repo is not None or what in ("repositories", "waiting") else 0.0

    def work(saved: Callable[[], None]) -> dict:  # in its thread's own context, which ends with it
        keys = where.keys_of(sid)
        # A share that went away would hold this thread for ever.
        at = cwd if cwd and os.path.isabs(cwd) and board._probe_all([cwd])[cwd][0] else None
        board.CHAT.set(where.target(at, keys) + (where.folder(at),))
        if looks:
            _ask_github(keys, fresh)
            saved()
        return dict({"what": what, "problem": None}, **fn(repo, change, keys, fresh))
    key, joins = (grants.store_dir(), sid, cwd, what, repo, change), looks
    if what == "waiting" and not looks:  # who was told that a look is pending asks for its answer, and never for another one
        with _lock:
            looking = _asks.get(key + ("look",))
            joins = looking is not None and (not looking.done.is_set() or looking.serves(_state(), fresh))
    return _answer(key + ("look",) if joins else key, work, keep, fresh)


def rpc(params: Any = None, *, session_id: Optional[str] = None, **_kwargs) -> dict:
    """``plugin.foreman.read`` with ``{"session_id", "cwd", "what", …}``: the answer, ``{"pending"}`` while it is worked
    out, ``{"problem"}`` when there is none, or ``{"refused"}`` for what is not a question. Reads; changes nothing."""
    if gate.turned_off() or not isinstance(session_id, str) or not 0 < len(session_id) <= where.MAX_ID:
        return {"off": True}
    try:
        return read(params, session_id)
    except act.Refused as e:
        return {"refused": str(e)}
