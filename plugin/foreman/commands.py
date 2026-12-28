"""The ``/foreman`` slash command and the ``foreman_check`` agent tool.

One slash command with subcommands; later slices add more entries to ``SUBCOMMANDS``. Slash commands are typed by
the user: the model has no tool that runs them, which is why ``/foreman allow`` is the place where a person grants
an exception.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Callable, Optional

from . import detector, gate, grants, panel_api, review, where
from .detector import MARKER, GitError, Repo
from .gate import HOW, NO_REPOSITORY_HERE, RECORDED, cwd_candidates, locate, no_repository_message
from .verdicts import CLEAN, INCOMPLETE, NEEDS_OK, verdict_of
from . import verdicts

logger = logging.getLogger(__name__)

STATUS_BUDGET_SECONDS = 60.0


def _dedupe(findings: list) -> list:
    seen, out = set(), []
    for f in findings:
        key = (f.rule, f.file, f.line, f.allowed, f.fingerprint)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def verdict(path: Optional[str] = None, *keys: str, platform: Optional[str] = None, record: bool = True,
            settle: Optional[bool] = None, budget: Optional[float] = None) -> dict:
    """The verdict for the repository that contains ``path`` (default: the session's directory): the branch against
    its base plus the uncommitted changes. ``chosen_from`` says how the repository was found. Without ``record`` the
    marked findings are not noted as waiting for the person: nothing is written. ``settle`` (as ``record``, unless given): the
    ones that waited on this branch and are not there any more stop waiting."""
    if path and os.path.isabs(os.path.expanduser(path)):
        where, how = os.path.expanduser(path), "given"
    else:
        where, how = locate(*keys, platform=platform)
        if where is None and path:
            # A relative path needs a trustworthy base, never the process directory as such: in a gateway that is
            # Hermes's install root. The candidates already include it on a local surface, where it means something.
            where, how = next(iter(cwd_candidates(*keys, platform=platform)), (None, None))
        if where is None:
            return {"verdict": "NO_REPOSITORY", "path": None, "chosen_from": None, "message": no_repository_message()}
        if path:
            where, how = os.path.normpath(os.path.join(where, path)), "given"
    root = detector.find_repo(where)
    if not root:
        if how != "given":
            gate.note_unplaced()
        return {"verdict": "NO_REPOSITORY", "path": where, "chosen_from": how,
                "message": "%s (%s) is not inside a git repository. Give a path: `/foreman status <path>`."
                           % (where, HOW.get(how, how))}
    repo, began = Repo(root, budget=budget or STATUS_BUDGET_SECONDS), time.time()
    try:
        branch = detector.scan_branch(repo)
        worktree = detector.scan_worktree(repo)
    except GitError as e:
        return {"verdict": "ERROR", "repo": root, "message": str(e)}
    findings = grants.with_denials(_dedupe(branch.findings + worktree.findings), root)
    blockers = [f for f in findings if not f.allowed]
    marked = [f for f in findings if f.allowed and not grants.is_granted(f.fingerprint, root)]
    granted = [f for f in findings if f.allowed and grants.is_granted(f.fingerprint, root)]
    errors = list(dict.fromkeys(branch.errors + worktree.errors))  # reports .foreman.json names and cannot be read
    # A SARIF result in a file the branch changed blocks there and is "outside the change" of the clean working tree:
    # one result, so it is shown once, as the blocker (found in a real session with a hermes-security export).
    found = {(f.rule, f.file, f.line) for f in findings}
    notes = [n for n in _dedupe(branch.notes + worktree.notes) if (n.rule, n.file, n.line) not in found]
    if marked and record:
        try:
            grants.record_pending(marked, root)
        except Exception:
            logger.warning("foreman: cannot record pending findings", exc_info=True)
    name = repo.branch()
    # A whole read only: with errors, or with no base but the branch itself, something of it was not looked at.
    if (record if settle is None else settle) and not errors and not repo.timed_out and branch.base and name not in ("HEAD", branch.base_label):
        try:
            grants.end_missing(root, name, [f.fingerprint for f in findings], began)
        except Exception:
            logger.warning("foreman: cannot end the findings that are gone", exc_info=True)
    ahead = None
    if branch.base:
        count = repo.try_git("rev-list", "--count", "%s..HEAD" % branch.base)
        ahead = int(count) if count and count.isdigit() else None
    dirty = repo.try_git("status", "--porcelain")
    return {
        "verdict": verdict_of(blockers, errors, marked),
        "repo": root,
        "chosen_from": how,
        "branch": name,
        "base": branch.base_label,
        "base_sha": branch.base,
        "commits_ahead": ahead,
        "uncommitted_files": len(dirty.splitlines()) if dirty else 0,
        "check": branch.check or worktree.check,
        "blockers": [f.to_dict() for f in blockers],
        "marked": [f.to_dict() for f in marked],
        "allowed_by_user": [f.to_dict() for f in granted],
        "errors": errors,
        "notes": [f.to_dict() for f in notes],
        "no_tests": not has_tests(repo),
    }


NO_TESTS = ("No tests found here: the gate can only catch secrets and hook bypasses; the second-model review is the "
            "main check.")


def has_tests(repo: Repo) -> bool:
    """True when the repository has at least one test file, tracked or untracked (True when git cannot tell)."""
    out = repo.try_git("ls-files", "--cached", "--others", "--exclude-standard")
    if out is None:
        return True
    return any(detector.is_test_path(p) for p in out.splitlines())


_one = detector.one_line  # every word from outside Foreman, printed on one clean line


def _format_finding(d: dict, with_id: bool = False) -> str:
    head = "  [%s] %s — %s" % (_one(d["rule"]), _one(d["location"]), _one(d["message"]))
    return head + (" (id %s)" % _one(d["id"]) if with_id else "\n      fix: %s" % _one(d["fix"]))


def format_verdict(v: dict) -> str:
    if v["verdict"] == "NO_REPOSITORY" and v.get("path") is None:
        return _one(v.get("message", NO_REPOSITORY_HERE))
    if v["verdict"] in ("NO_REPOSITORY", "ERROR"):
        return "Foreman: %s. %s" % (v["verdict"].replace("_", " ").lower(), _one(v.get("message", "")))
    hint = "" if v.get("chosen_from") in (None, RECORDED, "given") else " (from %s)" % HOW.get(v["chosen_from"], "?")
    lines = ["Foreman: %s" % v["verdict"], "Repository: %s%s" % (_one(v["repo"]), hint)]
    if v.get("base"):
        ahead = v.get("commits_ahead")
        lines.append("Branch: %s vs %s%s" % (_one(v["branch"]), _one(v["base"]),
                                             "" if ahead is None else " (%d commit(s) ahead)" % ahead))
    else:
        lines.append("Branch: %s (no base branch found; only uncommitted changes are checked)" % _one(v["branch"]))
    lines.append("Uncommitted files: %d" % v.get("uncommitted_files", 0))
    if v.get("check"):
        lines.append("Check command (from the base): %s" % _one(v["check"]))
    if v["blockers"]:
        lines.append("Blockers:")
        lines += [_format_finding(d) for d in v["blockers"]]
    if v["marked"]:
        lines.append("Marked `%s` by the agent, waiting for you (`/foreman allow <id>` if you agree):" % MARKER)
        lines += [_format_finding(d, with_id=True) for d in v["marked"]]
    if v.get("allowed_by_user"):
        lines.append("Allowed by you:")
        lines += [_format_finding(d, with_id=True) for d in v["allowed_by_user"]]
    if v.get("errors"):
        lines.append("Could not inspect (do not treat this as clean; approve only after you have checked it yourself):")
        lines += ["  " + _one(e) for e in v["errors"]]
    if v.get("notes"):
        shown = "; ".join("%s: %s" % (_one(n["location"]), _one(n["message"])) for n in v["notes"][:2])
        lines.append("SARIF: %d note(s), not blocking: %s%s" % (len(v["notes"]), shown,
                                                                 " (+%d more)" % (len(v["notes"]) - 2) if len(v["notes"]) > 2 else ""))
    if v["verdict"] == CLEAN:
        lines.append("No skipped, deleted or moved tests, no change to the check, no secrets.")
    elif v["verdict"] == INCOMPLETE:
        lines.append("INCOMPLETE is not a pass: fix what could not be inspected, then check again.")
    elif v["verdict"] == NEEDS_OK:
        lines.append("Only findings the agent marked are left: `/foreman allow <id>` if you agree with each one.")
    if v.get("no_tests"):
        lines.append(NO_TESTS)
    return "\n".join(lines)


# ─── /foreman ────────────────────────────────────────────────────────────────

ONE_PATH = 'Foreman: give one path, and put a path with spaces in quotes: `/foreman status "<path>"`.'
EMPTY_PATH = "Foreman: the path is empty. Give a path, or nothing for this session's repository."


def status_path(args: str) -> tuple:
    """(the path ``/foreman status`` was given or None, a problem or None). Typed plainly, the whole text is the
    path, as before (spaces and an apostrophe included: `/Users/O'Brien/x`). Starting with a quote, or with a
    backslash-escaped space, it is read as a shell reads one word (``board.read_word``): inner spaces kept as typed;
    an empty path, two paths or a quote never closed are refused, never read as no path."""
    from . import board
    text = (args or "").strip()
    if not text:
        return None, None
    if text[0] not in "\"'" and not re.search(r"\\\s", text):
        return text, None
    words, _quoted, problem = board.read_words(text)
    if problem:
        return None, problem
    if len(words) != 1:
        return None, ONE_PATH
    if not words[0].strip():
        return None, EMPTY_PATH
    return words[0], None


def verdict_for_args(args: str, keys: tuple = (), platform: Optional[str] = None) -> dict:
    """``/foreman status [path]``'s verdict. A relative path is read inside the repository pinned for this session
    when it is there; otherwise as ``verdict`` reads it."""
    path, problem = status_path(args)
    if problem:
        return {"verdict": "NO_REPOSITORY", "path": None, "chosen_from": None, "message": problem}
    if path and not os.path.isabs(os.path.expanduser(path)):
        from . import board
        pin = board.pinned(keys)
        if pin and os.path.exists(os.path.join(pin, path)):
            path = os.path.normpath(os.path.join(pin, path))
    return verdict(path, *keys, platform=platform)


def cmd_status(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    return format_verdict(verdict_for_args(args, keys, platform))


ALLOW_USAGE = "Usage: /foreman allow [<id>]   or, to say no: /foreman allow --deny <id>. Nothing was changed."
_DENY = re.compile("(?:--|[\u2013\u2014])deny")  # a phone's keyboard writes two dashes as one long one


def cmd_allow(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    words = args.split()
    ids = [w for w in words if not _DENY.fullmatch(w)]
    # Never a word read past ("--dney", "no", a second id): the id beside it would be allowed.
    if len(ids) > 1 or any(w[0] in "-\u2013\u2014" for w in ids):
        return ALLOW_USAGE
    if words:
        return decide(ids[0] if ids else "", deny=len(ids) < len(words))
    items = grants.pending()
    if not items:
        return "Foreman: nothing is waiting for your approval."
    return _ask_about(items) or _waiting_list(items)


def _waiting_list(items: list) -> str:
    return "\n".join(["Marked `%s` by the agent and waiting for you. Review each one; `/foreman allow <id>` lets that "
                      "exact finding through for 24 hours:" % MARKER] + [_waiting_line(e) for e in items])


def _waiting_line(e: dict) -> str:
    age = int((time.time() - (e.get("created") or time.time())) // 60)
    return "  %s  [%s] %s — %s (%d min ago%s)" % (_one(e.get("id", "?")), _one(e.get("rule", "?")),
                                                  _one(e.get("location", "?")), _one(e.get("message", "")),
                                                  age, ", " + _one(e["repo"]) if e.get("repo") else "")


MAX_LOOKED = 20  # findings whose line is looked for before asking


def _to_ask(items: list) -> tuple:
    """(the oldest finding that is still there, its line). One whose mark was reworded since waits for days: asked
    about first, it would get the yes meant for the line that replaced it."""
    from . import read
    items = items[:MAX_LOOKED]
    places = _board._probe_all(sorted({e["repo"] for e in items if e.get("repo") and os.path.isabs(e["repo"])}))
    for e in items:
        root = e.get("repo") or ""
        line = read.marked_line(root, e) if root in places and places[root][0] else None
        if line or e.get("rule") not in read.LINE_RULES:
            return e, line
    return items[0], None


def _ask_about(items: list) -> Optional[str]:
    """Where Hermes can ask in place, one question about one finding that waits: what was decided and what still waits,
    or None when nothing was."""
    if _board._asker() is None:
        return None
    from . import read
    e, line = _to_ask(items)
    where = " in %s" % _one(os.path.basename(os.path.normpath(e["repo"]))) if e.get("repo") else ""
    lines = ["%d findings wait for you. The oldest still there:" % len(items)] if len(items) > 1 else []
    lines += ["The agent marked this `%s`%s. Allow it for 24 hours?" % (MARKER, where),
              "[%s] %s" % (_one(e.get("rule", "?")), _one(e.get("location", "?")))]
    if line:
        lines.append("  | " + line)
    elif e.get("rule") in read.LINE_RULES:
        lines.append("Its line cannot be shown: the working tree no longer has it as it was marked, or it looks like a secret.")
    lines += [_one(e.get("message", ""), 300), _covers(e.get("rule", ""))]
    answer = _board._confirm("\n".join(lines), [("allow", "Allow it"), ("deny", "Do not allow"), ("later", "Not now")])
    if answer not in ("allow", "deny"):
        return None
    said, left = decide(e["key"], deny=answer == "deny"), grants.pending()
    return "%s\n\n%s" % (said, _waiting_list(left)) if left else said


def decide(short_id: str, deny: bool = False, repo: str = "") -> str:
    """The person's yes or no to one marked finding (``repo``: the repository it waits in, where the id may not say)."""
    ok, entry = (grants.deny if deny else grants.grant)(short_id, repo)
    if not ok:
        return "Foreman: %s Run `/foreman allow` to list what is waiting." % _one(entry)
    shown = "%s [%s] %s" % tuple(_one(entry.get(k, "?")) for k in ("id", "rule", "location"))
    try:
        from . import pipeline
        pipeline.event_in_repo(entry.get("repo") or "", "You %s %s" % ("did not allow" if deny else "allowed", shown))
    except Exception:
        logger.warning("foreman: cannot record the decision on the pipeline", exc_info=True)
    if deny:
        return ("Foreman: you did not allow %s. The agent is told to fix it, and you are not asked again while it stays "
                "as it is. `/foreman allow %s` allows it if you change your mind." % (shown, _one(entry.get("id", "?"))))
    return "Foreman: allowed %s for 24 hours. %s" % (shown, _covers(entry.get("rule", "")))


_FILE_RULES = {"check-changed", "check-weakened", "test-moved", "test-deleted"}


def _covers(rule: str) -> str:
    """What a grant really covers, said plainly."""
    if rule in ("test-deleted",):
        return "It covers deleting that file only."
    if rule in _FILE_RULES:
        return ("It covers this version of that file only: any further change to the file is checked again and "
                "needs a new decision.")
    if rule == "test-skipped":
        return ("It covers that marked line above that same test only: the line changed, or copied above another "
                "test, is checked again.")
    return "It covers that exact line only: any change to it is checked again."


# ─── What waits, on the board and on the pipeline ────────────────────────────

def decision_lines(limit: int = 20) -> list:
    """What waits for the person, in every repository, one line each; none when nothing does."""
    from . import inbox
    seen = where.seen()
    rows = panel_api.count_up(seen)["rows"]
    out = []
    for c in panel_api.in_order(seen["cards"], rows):
        row = rows[c["id"]]
        if row["view"] == "yours" and not row["later"] and not row["trials"]:
            facts = [inbox.say(c, row["why"]) if row["why"] != "ready" else "", (c.get("github") or {}).get("ci") or ""]
            out.append(" · ".join([_ref(c)] + [_one(f, 80) for f in facts if f]))
    apart = {a["id"] for a in seen["asks"] if a["trials"]}
    out += ["%s · an exception: %s (`/foreman allow %s`)" % (_one(os.path.basename(e.get("repo") or "") or "?", 40), _one(e.get("location", "?"), 80), _one(e["id"], 20))
            for e in grants.pending() if panel_api.ask_id(e["key"]) not in apart]
    return ["  " + _one(line, 200) for line in out[:limit]] + (["  ... and %d more" % (len(out) - limit)] if len(out) > limit else [])


def _ref(card: dict) -> str:
    t = card["target"]
    ref = "#%s" % t.get("number") if t.get("kind") == "pr" else _one(t.get("branch") or "?", 40)
    title = " " + _one(t["title"], 60) if t.get("title") and t["title"] != t.get("branch") else ""
    return "%s %s%s" % (_one(card.get("repo") or "?", 60), ref, title)


def inbox_text() -> str:
    """The inbox as text, where no panel can draw it: the sentence, what waits, and how many are in each other list."""
    first, _flow = inbox_lines("", "", 0)
    return "\n".join([first] + decision_lines() + _elsewhere(panel_api.count_up(where.seen()))[1:])


def inbox_lines(slug: str, root: str, limit: int = 6, finished: bool = False, without: Optional[str] = None, waiting: bool = True) -> tuple:
    """(the first line of every view: how many things wait for the person, in every repository; the changes of this one
    under way, the ones that wait first, and how many finished, or those too with ``finished``). ``without``: a change
    shown apart; without ``waiting``, the ones that wait for the person are too (``decision_lines``)."""
    from . import inbox, pipeline
    box = panel_api.count_up(where.seen())
    rows = box["rows"]
    mine = [i for i in pipeline.items_for(slug, root) if i["id"] in box["rows"] and i["id"] != without
            and (waiting or rows[i["id"]]["view"] != "yours" or rows[i["id"]]["later"] or rows[i["id"]]["trials"])]
    active = sorted((i for i in mine if rows[i["id"]]["view"] != "history"),
                    key=lambda i: rows[i["id"]]["view"] != "yours" or rows[i["id"]]["later"])
    done = [i for i in mine if rows[i["id"]]["view"] == "history"]
    out = []
    if active:
        out.append("%s under way (%d):" % ("Changes" if without is None and waiting else "Other changes", len(active)))
        for item in active[:limit]:
            row = rows[item["id"]]
            out += _change_lines(item, ("put off until it changes" if row["later"] else inbox.say(item, row["why"])) + (" (for trials)" if row["trials"] else ""))
        if len(active) > limit:
            out.append("  ... and %d more (`/foreman pipeline`)" % (len(active) - limit))
    if done and finished:
        out.append("Finished (%d):" % len(done))
        for item in done[:200]:
            out += _change_lines(item, inbox.say(item, rows[item["id"]]["why"]))[:1]
    elif done:
        out.append("Finished: %d (`/foreman pipeline all` shows them)." % len(done))
    out += _elsewhere(box)
    return _board.wrap(panel_api.inbox_module().sentence(box, time.time())), out


LISTS = {"blocked": ("Blocked", "the agent's turn"), "moving": ("In progress", ""), "later": ("Put off", ""), "history": ("History", ""),
         "trials": ("Trials", "not counted")}  # what is not the person's turn, by the word that lists it
MAX_LISTED = 40


def _elsewhere(box: dict) -> list:
    """How many are in each of the other views, in every repository, and how to list one."""
    counts = [(word, name, note, box["counts"][word]) for word, (name, note) in LISTS.items() if box["counts"][word]]
    if not counts:
        return []
    said = " · ".join("%s %d%s" % (name, n, " (%s)" % note if note == "not counted" else "") for _word, name, note, n in counts)
    return ["", _board.wrap("In all: " + said), _board.wrap("`/foreman pipeline <%s>` lists one." % "|".join(w for w, *_rest in counts))]


def listed(word: str) -> str:
    """One view of every repository: the person's, or one of ``LISTS``."""
    from . import inbox
    seen = where.seen()
    box = panel_api.count_up(seen)
    rows = box["rows"]

    def here(row: dict) -> bool:
        return row["trials"] if word == "trials" else not row["trials"] and (row["later"] if word == "later" else row["view"] == word)
    cards = [c for c in panel_api.in_order(seen["cards"], rows) if here(rows[c["id"]])]
    name, note = LISTS[word]
    asks = [e for e in grants.pending() if any(a["trials"] and a["id"] == panel_api.ask_id(e["key"]) for a in seen["asks"])] if word == "trials" else []
    out = [_board.wrap(inbox.sentence(box, time.time())), "", "%s (%d%s):" % (name, len(cards) + len(asks), ", " + note if note else "")]
    out += [_waiting_line(e) for e in asks[:MAX_LISTED]]
    for c in cards[:MAX_LISTED]:
        out += ["  " + _board.trim(_ref(c), _board.WIDTH - 2), "    " + _one(inbox.say(c, rows[c["id"]]["why"]), _board.WIDTH - 4)]
    if len(cards) > MAX_LISTED:
        out.append("  ... and %d more" % (len(cards) - MAX_LISTED))
    return "\n".join(out if cards or asks else out[:1] + ["", "%s: nothing." % name])


def _change_lines(item: dict, why: str) -> list:
    from . import pipeline
    t = item["target"]
    name = "#%s" % t.get("number") if t.get("kind") == "pr" else _one(t.get("branch") or "?", 40)
    return ["  " + _one("%s · %s" % (name, why), _board.WIDTH - 2), "    " + _one(pipeline.line(item), _board.WIDTH - 4)]


LATER_USAGE = "Usage: /foreman later <pr> [--undo] [--repo <owner/name or path>]. Nothing was changed."


def cmd_later(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    """"Not now": a pull request that waits for the person stops counting until it changes. It is the person's own list
    that changes, never the pull request nor what Foreman says of it."""
    words, root, problem = _board.root_for(args, keys, platform)
    if problem:
        return problem
    head, undo, rest = "", False, []
    while words:
        word = words.pop(0)
        if word == "--head" and words:
            head = words.pop(0).lower()
        elif word == "--undo":
            undo = True
        else:
            rest.append(word)
    number = _board._pr_number(rest[0]) if len(rest) == 1 else None
    if number is None or (head and not _board._HEAD.fullmatch(head)):
        return LATER_USAGE
    return put_off(root, number, head, undo)


def put_off(root: str, number: int, head: str = "", undo: bool = False) -> str:
    from . import inbox, pipeline
    name = "PR #%d" % number
    ids = [i["id"] for i in pipeline.items_for(review.slug_of(Repo(root, budget=5)), root) if i["target"].get("number") == number]
    if not ids:
        return "Foreman: %s is not among the changes Foreman follows here, so there is nothing to put off." % name
    asked = where.seen()["questions"]

    def apply(data, meta):
        now = pipeline.CLOCK()
        item = next((i for i in data["items"] if i["id"] == ids[0]), None)
        if item is None:
            return "Foreman: %s is no longer among the changes Foreman follows." % name
        if undo:
            if item.pop("later", None) is None:
                return "Foreman: %s was not put off." % name
            return "Foreman: %s is back among what waits for you, if it still does." % name
        at = inbox.head_of(item)
        if head and not at.startswith(head):
            return "Foreman: %s has another commit now (%s, not %s), so it was not put off. Look at it again." % (
                name, at[:7] or "not known", head[:7])
        view, why = inbox.place(item, now, any(n == number and r.lower() == str(item.get("repo") or "").lower() for r, n in asked))
        if (view, why) != (inbox.YOURS, "ready"):
            return "Foreman: %s is not one that waits for your decision (%s), so there is nothing to put off." % (name, inbox.say(item, why))
        github = item["github"]
        item["later"] = {"head": at, "base": github["base"] if isinstance(github.get("base"), str) else "", "at": now}
        return ("Foreman: not now. %s no longer counts among what waits for you; it is back on the list when the pull request "
                "changes, or with `/foreman later %d --undo`. Nothing was done to the pull request." % (name, number))
    return pipeline._mutate(apply) or "Foreman: it could not be saved, so nothing was changed."


TRIALS_USAGE = "Usage: /foreman trials [on|off] [--repo <owner/name or path>]. Nothing was changed."


def trials_target(args: str, keys: tuple = (), platform: Optional[str] = None) -> tuple:
    """(name, folder, None) of the repository ``trials`` is about, or (None, None, why not). One with changes here counts by
    its name or its folder, though that folder is not there any more."""
    from . import pipeline
    _words, named, _problem = _board.take_repo_option(args or "")
    card = next((i for i in pipeline.snapshot()["items"] if named and named in (i.get("root"), i.get("repo"))), None)
    if card is not None:
        return card["repo"], card["root"], None
    _words, root, problem = _board.root_for(args, keys, platform)
    return (None, None, problem) if problem else (review.slug_of(Repo(root, budget=5)), root, None)


def _named(slug: str, root: str) -> str:
    return _one(os.path.basename(root) if slug.startswith("local/") else slug, 120)


def cmd_trials(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    """A repository for trying things: what waits there is told apart and is in no number. The gate is the same there."""
    from . import inbox, pipeline
    words, _repo, _problem = _board.take_repo_option(args or "")
    if not words and _repo is None and _problem is None:
        names = [_one(n, 120) for n in pipeline.trials()]
        return "\n".join(["Foreman: repositories for trials (their changes are apart and count nowhere):"] + ["  " + n for n in names]
                         if names else ["Foreman: no repository is marked as for trials. `/foreman trials on` marks this one."])
    if len(words) != 1 or words[0].lower() not in ("on", "off"):
        return _problem or TRIALS_USAGE
    slug, root, problem = trials_target(args, keys, platform)
    if problem:
        return problem
    on, name = words[0].lower() == "on", _named(slug, root)
    changed = pipeline.set_trials(slug, root, on)
    if changed is None:
        return "Foreman: it could not be saved, so nothing was changed."
    if not changed:
        return "Foreman: %s was %s for trials." % (name, "already" if on else "not")
    if on:
        return ("Foreman: %s is for trials now. Its changes and exceptions are listed apart, under Trials, and count nowhere. The "
                "gate blocks there as everywhere." % name)
    return "Foreman: %s is like any other repository again: what waits for you there counts." % name


def cmd_unfollow(args: str, keys: tuple = (), platform: Optional[str] = None) -> str:
    """The person leaves a repository that GitHub does not find: deleted, renamed before Foreman saw it, or out of their reach."""
    from . import pipeline
    words = args.split()
    if len(words) != 1:
        return "Usage: /foreman unfollow <owner/name>. Nothing was changed."
    name, done = _one(words[0], 120), pipeline.stop_following(words[0])
    if done is None:
        return "Foreman: it could not be saved, so nothing was changed."
    if isinstance(done, str):
        return "Foreman: %s. Nothing was changed." % done
    return ("Foreman: you stopped following %s. %s It is followed again when an agent works there; the gate does not change."
            % (name, "Its %d change%s went to the history." % (done, "" if done == 1 else "s") if done else "It had no change under way."))


def cmd_help(args: str = "", keys: tuple = (), platform: Optional[str] = None) -> str:
    lines = ["Foreman: a green check the agent did not rig.", "", "Usage: /foreman <subcommand>"]
    lines += ["  %-14s %s" % (name, doc) for name, (_fn, doc) in SUBCOMMANDS.items()]
    lines += ["", "Verdicts:", verdicts.table()]
    lines += ["",
              "Foreman blocks git commit, git push and gh pr create when the change skips, deletes or moves tests, "
              "edits or weakens what the check runs, bypasses hooks or carries a secret; an agent-run gh pr merge is "
              "blocked (merging is yours: /foreman merge), unless the base's %s names the external check that decides "
              "(`agent_merge`)." % detector.CONFIG_FILE,
              "A false positive is marked on its line with `%s` (or, for a file, a commit-message line `%s <path>: "
              "<reason>`). The mark never passes alone: it waits until you run `/foreman allow <id>`." % (MARKER, MARKER),
              "Pull requests and issues come from the GitHub CLI (`gh`) with its own login. `/foreman merge` and "
              "`/foreman reject` write to GitHub only when you ask for them, typed or in Desktop's pane, through Hermes's terminal tool."]
    return "\n".join(lines)


SUBCOMMANDS: dict = {
    "status": (cmd_status, "[path]  this repository's verdict (CLEAN, BLOCKED, INCOMPLETE, NEEDS YOUR OK)"),
    "allow": (cmd_allow, "[[--deny] <id>]  list findings the agent marked, allow one, or say no to it (you only)"),
    "later": (cmd_later, "<pr> [--undo]  not now: it stops counting as waiting for you until it changes (you only)"),
    "trials": (cmd_trials, "[on|off] [--repo r]  a repository for trying things: apart, and in no number (you only)"),
    "unfollow": (cmd_unfollow, "<owner/name>  stop following a repository GitHub does not find (you only)"),
    **review.SUBCOMMANDS,
    "help": (cmd_help, "this help"),
}

from . import board as _board  # noqa: E402  (board.py imports this module lazily)

SUBCOMMANDS.update(_board.SUBCOMMANDS)

from . import notify as _notify  # noqa: E402

SUBCOMMANDS.update(_notify.SUBCOMMANDS)

from . import running  # noqa: E402

SUBCOMMANDS.update(running.SUBCOMMANDS)

from . import offer  # noqa: E402

SUBCOMMANDS.update(offer.SUBCOMMANDS)
_AT_ONCE = ("help", "result")  # nothing to wait for: they never go through ``running``


def run_or_ask(fn: Callable[..., str], typed: str, rest: str, keys: tuple, platform: Optional[str]) -> str:
    """The command ``typed`` (``fn`` with ``rest``), or the question of which repository it is for."""
    if typed.split()[:2] != ["notify", "off"]:  # turning them off must not send the queue first
        _flush()  # outside any hook: send what hooks queued
    token = gate.UNPLACED.set([])
    try:
        out = where.run(typed, lambda: fn(rest, keys, platform), platform)
        unplaced = bool(gate.UNPLACED.get())
    finally:
        gate.UNPLACED.reset(token)
    if not unplaced or not keys:  # without a session there is nothing to remember the answer for
        return out
    return _board.ask_repository(typed, out, lambda: fn(_YES.sub("", rest).strip(), keys, platform), keys, platform)


def handle_slash(raw_args: str = "", session_id: str = "", session_key: str = "", **kwargs) -> str:
    platform = kwargs.get("platform")
    platform = platform if isinstance(platform, str) else gate._session_env("HERMES_SESSION_PLATFORM")
    with running.called_by(getattr(kwargs.get("source"), "user_id", None), platform.lower() in gate.LOCAL_PLATFORMS):
        out = _reply(raw_args, session_id, session_key, **kwargs)
        said = running.shown(out)
        # A reply that asks something of its own is not given a second question.
        return said if isinstance(out, (running.Choice, running.MergeCard)) else offer.after(said, raw_args or "", _board._CTX, platform)


# A phone's keyboard writes two dashes as one long one: `\u2014close` would be posted as the words of a public comment, and
# `\u2014repo x` would leave the command on the chat's own repository. Whole options only, and only where options go (before
# the words of a note, or closing the command): inside a note, a dash is the person's own.
_LONG_OPTION = re.compile("[\u2013\u2014](repo|close|yes|head|fresh|squash|merge|rebase|confirm|anyway|cancel|deny|undo|pin|for"
                          "|over-review|without-review)(?:=.*)?")
_TAKES_A_VALUE = ("--repo", "--head", "--confirm", "--anyway", "--cancel", "--for", "--over-review")


def _short_dashes(raw: str) -> str:
    parts = re.split(r"(\s+)", raw.strip())  # words at the even places, what separates them at the odd ones
    words = ["--" + w[1:] if _LONG_OPTION.fullmatch(w) else w for w in parts[::2]]
    first, last = 1, len(words)
    while first < last and (words[first].startswith("--") or re.fullmatch(r"#?\d+", words[first])
                            or words[first - 1] in _TAKES_A_VALUE):
        first += 1
    while last > first and (words[last - 1].startswith("--") or (last - 2 >= first and words[last - 2] in _TAKES_A_VALUE)):
        last -= 1
    parts[::2] = [w if i < first or i >= last else parts[2 * i] for i, w in enumerate(words)]
    return "".join(parts)


def _reply(raw_args: str = "", session_id: str = "", session_key: str = "", **kwargs) -> str:
    """The command's reply, with the repository it is about still apart (``running.Placed``)."""
    if gate.turned_off():
        return "Foreman: " + gate.TURNED_OFF
    try:
        raw_args = _short_dashes(raw_args or "")
        parts = (raw_args or "").strip().split(None, 1)
        name = parts[0].lower() if parts else "board"
        rest = parts[1] if len(parts) > 1 else ""
        entry = SUBCOMMANDS.get(name)
        if entry is None:
            return "Unknown subcommand `%s`.\n\n%s" % (_one(name, 40), cmd_help())
        fn: Callable[..., str] = entry[0]
        keys = tuple(k for k in (session_key, session_id) if isinstance(k, str) and k)
        platform = kwargs.get("platform")
        platform = platform if isinstance(platform, str) else None

        if name not in ("use", "result", "help") and running.open_choice(keys) is not None:
            running.close_choice(keys)  # the person moved on: a later `use` must not go on with an old command
        if name == "use":
            answered = _answer_choice(rest, keys, platform)
            if answered is not None:  # the repository a command was waiting for: say it, and go on with the command
                said, typed = answered
                return said if typed is None else "%s\n\n%s" % (  # ``said`` names the repository already
                    said, _reply(typed, session_id, session_key, **kwargs))

        def work() -> str:
            return run_or_ask(fn, (raw_args or "").strip(), rest, keys, platform)

        ctx = _board._CTX
        if name in _AT_ONCE or not running.in_window(ctx, platform):
            out = running.in_place(work, ("/foreman " + (raw_args or "").strip()).strip(), list(keys), ctx, platform)
            if isinstance(out, running.Choice):
                running.keep_choice(out, list(keys))
            return out
        chat = getattr(kwargs.get("source"), "chat_id", None)  # a local chat's own id, the one its window knows
        sessions = list(dict.fromkeys(keys + ((chat,) if isinstance(chat, str) and chat else ())))
        where.remember(sessions, keys)
        out = running.run(work, name, ("/foreman " + (raw_args or "").strip()).strip(), sessions, ctx)
        if name == "board" and running.PANEL_OFF not in out and not running.panel_on():
            out += "\n\n" + running.PANEL_OFF
        return out
    except Exception as e:
        logger.warning("foreman: /foreman failed", exc_info=True)
        return "Foreman failed: %s: %s" % (type(e).__name__, _one(e, 300))


_YES = re.compile(r"(?:^|\s)--yes(?=\s|$)")
_ANSWER = re.compile(r"(\d{1,2}) --for ([0-9a-f]{12})")  # what a button sends: the question it belongs to, by its id


def _answer_choice(rest: str, keys: tuple, platform: Optional[str]) -> Optional[tuple]:
    """``/foreman use <number|path>`` while a command of this chat waits to know its repository: (what to say, the
    command to go on with or None). None when it is an ordinary ``use``."""
    choice, arg = running.open_choice(keys), rest.strip()
    if arg.startswith("--pin "):  # the "Point to" button: this repository, and no older command goes on with it
        running.close_choice(keys)
        return _board.cmd_use(arg[len("--pin "):], keys, platform), None
    button = _ANSWER.fullmatch(arg)
    if button:
        arg = button.group(1)
        if choice is None or choice.id != button.group(2):  # never another question's number, nor a list's
            running.close_card(button.group(2), running.caller(keys))
            return "Foreman: that question is no longer open, so nothing was changed. Type the command again.", None
    if choice is None:
        return None
    if not arg:  # its numbers are the ones that count now
        return str(choice), None
    if arg.isdigit() and (button or not os.path.exists(arg)):
        if not 1 <= int(arg) <= len(choice.options):
            return "Foreman: there is no repository number %s.\n%s" % (_one(arg, 12), choice), None
        root = choice.options[int(arg) - 1]
        if not detector.find_repo(root):
            return "Foreman: %s is not a git repository any more.\n%s" % (_one(root), choice), None
        if not running.take_choice(keys, choice):
            return "Foreman: that question was just answered.", None
        _board.pin(root, keys)
    else:
        said = _board.cmd_use(arg, keys, platform)
        root = _board.pinned(keys)
        if not root or said != _board._pinned_message(root) or not running.take_choice(keys, choice):
            return said, None
    said = _board._using(root, lambda r: choice.names.get(r) or _one(r))
    if choice.typed is None:
        return said, None
    # --yes was typed before the repository was known: the confirmation that names it is asked again.
    typed = _YES.sub("", choice.typed).strip()
    if typed.lower().split()[:1] == ["reject"]:  # it writes on GitHub without asking, and the question may be minutes old
        return "%s To go on, type `/foreman %s`." % (said, _one(typed)), None
    return said, typed


# ─── foreman_check tool ──────────────────────────────────────────────────────

TOOL_SCHEMA = {
    "name": "foreman_check",
    "description": (
        "Foreman's deterministic verdict for a git repository: whether the current branch (against its base) and "
        "the uncommitted changes skip, isolate, delete or move tests, change or weaken what the check runs, or add "
        "secrets. Returns JSON with verdict CLEAN (nothing found, everything inspected), BLOCKED (a blocker: fix "
        "it), INCOMPLETE (something it was told to inspect could not be, such as an unreadable SARIF report: not a "
        "pass) or NEEDS YOUR OK (only findings marked foreman:allow, waiting for the user's /foreman allow; you "
        "cannot allow them), and each finding's file, line, rule and how to fix it. Call it before committing or "
        "opening a pull request."),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string",
                     "description": "A path inside the repository; default: the session's working directory."},
        },
        "required": [],
    },
}


def _flush() -> None:
    try:
        from . import pipeline
        pipeline.flush_notifications()
    except Exception:
        logger.warning("foreman: cannot send queued notifications", exc_info=True)


def foreman_check_tool(args: dict = None, task_id: str = "", **kwargs) -> str:
    if gate.turned_off():
        return json.dumps({"verdict": "OFF", "message": gate.TURNED_OFF})
    _flush()  # outside any hook: send what hooks queued
    try:
        path = (args or {}).get("path")
        keys = (task_id,) if isinstance(task_id, str) and task_id else ()
        return json.dumps(verdict(path if isinstance(path, str) and path.strip() else None, *keys))
    except Exception as e:
        return json.dumps({"verdict": "ERROR", "message": "%s: %s" % (type(e).__name__, e)})
