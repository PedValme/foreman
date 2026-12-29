"""The agent's own ``gh pr merge`` where the repository lets an external check decide (docs/rules.md, rule 18;
docs/decisions/0022.md). Off unless the base branch's ``.foreman.json`` on GitHub names a check and the App that publishes it::

    {"agent_merge": {"check": "independent-review", "app": 7654321}}

``gate.gate_command`` asks here before it refuses a merge. ``decide`` answers None only for one exact command, whose pull
request, commit, check, verdict and stored reviews were all read; for anything else, and for anything that could not be read,
the refusal. Nothing here merges, asks a person or calls a model.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Callable, Optional
from urllib.parse import quote

from . import board, detector, pipeline, review
from .detector import Repo

logger = logging.getLogger(__name__)

KEY = "agent_merge"
# GitHub Actions publishes its checks as this one App, whatever workflow runs, the pull request's own included. The number is
# github.com's; on another host the name says it.
ACTIONS_APP, ACTIONS_SLUG = 15368, "github-actions"
# What git may answer of the change in all during one check, in bytes (and ``detector.LONGEST_LINE`` in one line): a hook that
# outlasts its harness's limit (30 seconds) stops nothing. Measured in docs/decisions/0022.md.
MOST_READ = 2 << 20
# The whole command, as it is typed: matched as text, so no wrapper, second command, variable, redirection or option that is
# not here can be in it.
_EXACT = re.compile(r"gh pr merge (?P<number>[1-9][0-9]{0,8}) --repo (?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)/(?P<owner>[A-Za-z0-9_-]+)/"
                    r"(?P<name>[A-Za-z0-9_.-]+) --(?P<method>squash|merge|rebase)(?: --delete-branch)? "
                    r"--match-head-commit (?P<head>[0-9a-f]{40})")
_COMMAND = "gh pr merge %s --repo %s --%s%s --match-head-commit %s"
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")  # as GitHub writes them: compared as text
_DELETE = " --delete-branch"
_PULL_REQUEST = """query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) {
 defaultBranchRef { target { oid } }
 pullRequest(number: $number) { url state isCrossRepository viewerDidAuthor isMergeQueueEnabled headRefOid baseRefName baseRefOid
  baseRef { target { oid } } } } }"""
_FILES = """query($owner: String!, $name: String!, $default: String!, $base: String!, $head: String!) {
 repository(owner: $owner, name: $name) { default: object(expression: $default) { ...file } base: object(expression: $base) { ...file }
  head: object(expression: $head) { ...file } } }
fragment file on GitObject { oid ... on Blob { text isTruncated } }"""


class _No(Exception):
    """Why the agent does not merge, with what to do. Without words: the option is not there, and nothing is said of it."""


def decide(command: str, args: list, where: Callable[[], str], deadline: float, refusal: str) -> Optional[dict]:
    """None when the agent may run ``command``; else the block: ``refusal`` alone, or, where the option is on, first what is missing and
    then whose decision it is otherwise. An agent that read "it is the user's decision" first did not type the command that came
    after it, with its check green. ``args``: the words after ``gh pr merge``, for the command to print. Never raises: a merge that could not be read is
    refused, never put to an approval that somebody may have given for good."""
    limit = detector.Deadline(deadline - time.monotonic(), MOST_READ)  # every git and gh call below takes from it
    token, known, why = detector.WITHIN.set(limit), False, ""  # known: that the repository has the option
    try:
        folder = where()
        root = detector.find_repo(folder, deadline=deadline) if os.path.isdir(folder) else None
        exact = _EXACT.fullmatch(command.strip(" \t\n"))
        known = root is not None and _in_the_clone(root)
        if exact is None:
            why = _exact_command(root, args) if known else ""
        elif root is not None:
            asked = _ask(exact, root)
            known = True
            _permit(exact, root, *asked)
            return None
    except _No as e:
        why = str(e)
    except Exception as e:  # noqa: BLE001 — GitHub, git, Foreman's own files: not read is not allowed
        if not isinstance(e, (board.GhError, detector.GitError)):
            logger.warning("foreman: could not check the agent's merge", exc_info=True)
        why = "Foreman could not check whether the agent may merge it: %s. Try again, or leave it to the user." % (
            detector.one_line(e, 200).rstrip(".") or type(e).__name__) if known else ""
    finally:
        detector.WITHIN.reset(token)
    if known and limit.most < 0:  # whatever was said for want of it
        why = ("This change is too large, or has a line too long, for Foreman to read in the time that a command's check has, so it is the "
               "user's to merge.")
    return {"action": "block", "message": "%s\nOtherwise m%s" % (why, refusal[1:]) if why else refusal}


def _in_the_clone(root: str) -> bool:
    """Whether the clone's copy of the default branch has the option: it allows nothing, it only decides whether a refusal says more than
    it does everywhere else, and saves GitHub a question."""
    repo = Repo(root)
    label = repo.base_ref(remote_only=True)[1]
    return bool(label) and KEY in detector.config_at(repo, "refs/remotes/" + label)


def _exact_command(root: str, args: list) -> str:
    """The one command that is read, filled in for the pull request that was named, with the method that was typed. The branch is deleted
    only if that was typed too: an agent does not add on its own what nobody asked for, and then it merges nothing."""
    words = " ".join(args)
    method = re.search(r"(?:^| )-(-squash|-merge|-rebase|s|m|r)(?= |$)", words)
    method = {"s": "squash", "m": "merge", "r": "rebase"}[method.group(1).lstrip("-")[0]] if method else "squash"
    delete = bool(re.search(r"(?:^| )(?:--delete-branch|-d)(?: |$)", words))
    named = re.search(r"(?:^| )(?:--repo|-R)[ =]([A-Za-z0-9_./-]+)", words)
    target = re.search(r"(?:^| )(?:#?([0-9]+)|(https?://[^ ]+/pull/[0-9]+))(?: |$)", words)
    asked = ["pr", "view"] + ([target.group(1) or target.group(2)] if target else []) + (["--repo", named.group(1)] if named else [])
    try:
        pr = board.gh_json(asked + ["--json", "number,url,headRefOid"], root)
        typed = _typed(pr["url"], pr["number"], method, pr["headRefOid"], delete)
    except (board.GhError, KeyError, TypeError):
        typed = _COMMAND % ("<number>", "<host>/<owner>/<name>", method, _DELETE if delete else "", "<the full commit you checked>")
    return ("Foreman did not run this merge as it was typed. This repository's `%s` may let the agent merge its own pull request, while the check it "
            "names is green. If the user asked you to merge it, type this command, as it is and alone in its call: `%s`. Foreman "
            "reads all of it from GitHub when it is run, and refuses it if something does not hold." % (detector.CONFIG_FILE, typed))


def _typed(url: str, number: int, method: str, head: str, delete: bool) -> str:
    where = board._on_repo({"url": url})[8:]
    if not where:
        raise board.GhError("GitHub did not say which repository the pull request is in")
    return _COMMAND % (number, where, method, _DELETE if delete else "", head)


def _query(query: str, host: str, root: str, **values) -> dict:
    args = ["api", "graphql", "--hostname", host, "-f", "query=" + query]
    for name, value in values.items():
        args += ["-F" if isinstance(value, int) else "-f", "%s=%s" % (name, value)]
    data = board.gh_json(args, root)
    found = data["data"]["repository"] if isinstance(data, dict) and isinstance(data.get("data"), dict) else None
    if not isinstance(found, dict):
        raise board.GhError("GitHub gave no answer about the repository")
    return found


def _option(blob) -> object:
    """What a ``.foreman.json`` on GitHub says of the agent's merge; None when it says nothing, or is no JSON object."""
    if not isinstance(blob, dict) or not isinstance(blob.get("text"), str) or blob.get("isTruncated") is not False:
        return None
    try:
        data = json.loads(blob["text"])
    except ValueError:
        return None
    return data.get(KEY) if isinstance(data, dict) else None


def _ask(typed, root: str) -> tuple:
    """(the pull request, the three files, what the base's says) as GitHub has them; ``_No`` when it says nothing."""
    host, owner, name, number = typed["host"], typed["owner"], typed["name"], int(typed["number"])
    found = _query(_PULL_REQUEST, host, root, owner=owner, name=name, number=number)
    pr = found.get("pullRequest")
    if not isinstance(pr, dict):
        raise board.GhError("GitHub shows no pull request %d there" % number)
    tips = {"default": ((found.get("defaultBranchRef") or {}).get("target") or {}).get("oid"),
            "base": ((pr.get("baseRef") or {}).get("target") or {}).get("oid"), "head": pr.get("headRefOid")}
    if not all(isinstance(t, str) and board._OID.fullmatch(t) for t in tips.values()):
        raise board.GhError("GitHub did not give the commits of the pull request and its base")
    files = _query(_FILES, host, root, owner=owner, name=name, **{k: "%s:%s" % (t, detector.CONFIG_FILE) for k, t in tips.items()})
    option = _option(files.get("base"))
    if option is None:
        raise _No()
    return pr, files, option


def _permit(typed, root: str, pr: dict, files: dict, option) -> None:
    """Raises ``_No`` unless everything holds; then notes on the change's card that the agent may merge it."""
    host, owner, name, head = (typed[k] for k in ("host", "owner", "name", "head"))
    number, where, base = int(typed["number"]), "%s/%s/%s" % (host, owner, name), detector.one_line(pr.get("baseRefName"), 60)
    check, app = (option.get("check"), option.get("app")) if isinstance(option, dict) else (None, None)
    if not (isinstance(check, str) and check.strip() and type(app) is int and app > 0):
        raise _No("The `%s` of the `%s` in %s is not valid, so it allows nothing: it needs `check`, the check's name, and `app`, the "
                  "App's number (`gh api apps/<its name> --jq .id`)." % (KEY, detector.CONFIG_FILE, base))
    if app == ACTIONS_APP:
        raise _No(_ACTIONS)
    under = "the check `%s` of the App %d" % (detector.one_line(check, 100), app)

    def no(why: str) -> _No:
        return _No("This repository lets the agent merge its own pull request under %s. Not this one: %s" % (under, why))
    if _option(files.get("default")) != option:
        raise no("the default branch's `%s` does not say the same as %s's, and a branch cannot turn this on by itself."
                 % (detector.CONFIG_FILE, base))
    if pr.get("state") != "OPEN":
        raise no("it is not open.")
    if pr.get("isCrossRepository") is not False or pr.get("viewerDidAuthor") is not True:
        raise no("it comes from a fork, or another account opened it. That is a person's decision.")
    if pr.get("isMergeQueueEnabled") is not False:
        raise no("%s merges through a queue, or GitHub did not say, so it would be merged later on its own." % base)
    right = _typed(pr.get("url"), number, typed["method"], pr["headRefOid"], _DELETE in typed.group())
    if head != pr["headRefOid"] or (" --repo %s " % where).lower() not in right.lower():
        raise no("GitHub has it at another commit or address than the one typed. If the present one is what you mean, type: `%s`" % right)
    if (files.get("head") or {}).get("oid") != files["base"].get("oid"):
        raise no("its `%s` is not identical to %s's. If it changes that file, a person merges it; if the branch is only behind, bring %s "
                 "into it and push." % (detector.CONFIG_FILE, base, base))
    slug = _green(host, "%s/%s" % (owner, name), head, check, app, root, no)
    v = _inspected(root, number, where, pr, no)
    _still_within()
    ref = board._pipeline_pr(root, v, merging=True)
    if ref is None or pipeline.record_agent_merge(ref, typed["method"], "%s (%s)" % (under, slug)) is not True:
        raise no("Foreman could not write it down in its own record.")


def _still_within() -> None:
    """Raises when the time or the size ran out: what they left without an answer may have been taken for "there is none"."""
    limit = detector.WITHIN.get()
    if limit.left() <= 0:
        raise board.GhError("the time for a command's check ran out")
    limit.took()


_ACTIONS = ("The `%s` of this repository names GitHub Actions, so it allows nothing: any workflow publishes its checks as that App, a "
            "pull request's own workflow included. It has to name an App that only the reviewer can publish as." % KEY)


def _green(host: str, repository: str, head: str, check: str, app: int, root: str, no: Callable[[str], _No]) -> str:
    """The App's name, when the newest run of the check in each of its suites on that commit completed with success. Every run is
    asked for, not GitHub's own choice of the latest: one that began again must count while it has not ended. One that a newer run
    replaced does not: some Apps open a run when they begin, publish the result as another, and never close the first. Commit
    statuses, which anyone who can push may write, are another list, never read."""
    said = board.gh_json(["api", "repos/%s/commits/%s/check-runs?check_name=%s&app_id=%d&filter=all&per_page=100" % (
        repository, head, quote(check, safe=""), app), "--hostname", host], root)
    runs = said.get("check_runs") if isinstance(said, dict) else None
    if not isinstance(runs, list) or said.get("total_count") != len(runs):
        raise no("Foreman could not read every run of that check on %s." % head[:7])
    mine = [(r["id"], (r.get("check_suite") or {}).get("id"), r) for r in runs
            if isinstance(r, dict) and type(r.get("id")) is int and r.get("name") == check and r.get("head_sha") == head
            and (r.get("app") or {}).get("id") == app]
    if not mine:
        raise no("that check has no run on its present commit, %s. Wait for it, then type the same command again." % head[:7])
    slug = detector.one_line(mine[0][2]["app"].get("slug"), 60)
    if slug == ACTIONS_SLUG:
        raise _No(_ACTIONS)
    newest = {suite: r for _id, suite, r in sorted(mine, key=lambda one: one[0])}
    if any(r.get("status") != "completed" and not _replaced(r, newest[suite]) for _id, suite, r in mine):
        raise no("that check has not finished on %s. Wait for it, then type the same command again." % head[:7])
    ended = sorted({detector.one_line(r.get("conclusion"), 30) or "unknown" for r in newest.values()})
    if ended != ["success"]:
        raise no("that check ended as %s on %s. Read what it says, fix it and push; only its success counts." % (
            " and ".join("`%s`" % e for e in ended), head[:7]))
    return slug


def _replaced(run: dict, newest: dict) -> bool:
    """Whether ``newest``, another run of the same suite that ended, began after ``run`` did. Without both times it is not known, so no."""
    began, later = run.get("started_at"), newest.get("started_at")
    return newest.get("status") == "completed" and all(isinstance(t, str) and _TIME.fullmatch(t) for t in (began, later)) and began < later


def _inspected(root: str, number: int, where: str, pr: dict, no: Callable[[str], _No]) -> dict:
    """The verdict on the pull request, as ``/foreman merge`` computes it: clean, or with the person's own exceptions, and with no
    review that blocks it. From the clone's own commits only: what GitHub's diff leaves out is told to a person, and here nobody reads it."""
    v = board.pr_verdict(root, number)
    if v.get("error"):
        raise board.GhError(v["error"])
    _still_within()
    if board._on_repo(v)[8:].lower() != where.lower():
        raise no("the clone this runs in is another repository's. Run it from its own.")
    if v["head_oid"] != pr["headRefOid"] or v.get("base") != pr.get("baseRefName"):
        raise no("it changed while Foreman read it. Look at it again.")
    # GitHub's own commit of the base: the clone's branch of that name is a file the agent can move
    if v.get("how") != "local" or Repo(root).try_git("cat-file", "-e", str(pr.get("baseRefOid")) + "^{commit}") is None \
            or v.get("base_oid") != pr.get("baseRefOid"):
        shallow = Repo(root).try_git("rev-parse", "--is-shallow-repository") == "true"
        raise no("the clone does not have its commits as GitHub has them%s. Run `git fetch %sorigin`, then type the same command again." % (
            (", or not their history: it is a shallow one", "--unshallow ") if shallow else ("", "")))
    if v["verdict"] != board.CLEAN:
        shown = ["[%s] %s: %s" % (d["rule"], d["location"], d["message"]) for d in v["blockers"] + v["marked"]] + list(v.get("errors") or [])
        raise no("Foreman's verdict is %s: %s" % (v["verdict"], "; ".join(detector.one_line(s, 200) for s in shown[:5])))
    hold = board.not_ready(v)
    if hold:
        raise no(" ".join(hold))
    try:
        held = review.held_by_pr(root, v)
        last = board.stored_review(v["name"], number, v["head_oid"], v["head"], root, strict=True)  # 0.2.3 kept a block only there
    except review.Unreadable as e:
        raise no("a stored review could not be read (%s), so whether one blocks it is not known." % detector.one_line(e, 160))
    if held or (last and review.blocking(last)):
        raise no("a review stored in Foreman blocks this change, and only a person goes over it. Fix what it found and push, or leave it "
                 "to the user.")
    return v
