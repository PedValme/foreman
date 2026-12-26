"""One look at GitHub (``foreman/reconcile.py``): what it asks, what it saves, and what it never concludes."""
import copy
import json
import os
import re
import subprocess
import threading
import unittest
from unittest import mock

import tests_support  # noqa: F401  first: it puts plugin/ on sys.path
from tests_support import GitRepoCase
from foreman import board, commands, detector, grants, inbox, panel_api, pipeline, reconcile

SHOP = "acme/shop"
SKIP = "@pytest.mark." + "skip"
A, B = "a" * 40, "b" * 40


class Hub:
    """GitHub behind ``gh api graphql``: repositories with their pull requests, and the ways it does not answer."""

    def __init__(self, **repos):
        self.repos, self.calls, self.fail, self.edit = repos, [], None, lambda name, said: (0, said, "")
        self.branches = set()  # the ones that are still there
        self.lock = threading.Lock()

    def __call__(self, args, cwd, timeout):
        with self.lock:
            self.calls.append(list(args))
        if self.fail is not None:
            if isinstance(self.fail, Exception):
                raise self.fail
            return self.fail
        assert args[:3] == ["api", "graphql", "--hostname"], args
        given = dict(a.split("=", 1) for a in args[5::2])
        name = "%s/%s" % (given["owner"], given["name"])
        prs = self.repos.get(name.lower())
        if prs is None:
            said = {"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]}
            return 1, json.dumps(said), "gh: Could not resolve"
        said = {"nameWithOwner": name, "open": {"nodes": [p for p in prs if p["state"] == "OPEN"]}}
        for alias, value in given.items():
            if re.fullmatch(r"n\d+", alias):
                said[alias] = next((p for p in prs if p["number"] == int(value)), None)
            elif re.fullmatch(r"b\d+", alias):
                said[alias] = {"nodes": [p for p in reversed(prs) if p["headRefName"] == value]}
            elif re.fullmatch(r"r\d+", alias):
                said[alias] = {"name": value} if value[len("refs/heads/"):] in self.branches else None
        rc, said, err = self.edit(name, {"data": {"repository": copy.deepcopy(said)}})
        return rc, json.dumps(said), err


def pull(number, branch="feat/x", head=A, state="OPEN", base="main", base_oid=B, draft=False, mergeable="MERGEABLE", fork=False, checks=(),
         repo=SHOP, title="Change"):
    rollup = {"state": "SUCCESS", "contexts": {"nodes": list(checks)}} if checks else None
    return {"number": number, "title": title, "url": "https://github.com/%s/pull/%d" % (repo, number), "state": state, "isDraft": draft,
            "mergeable": mergeable, "updatedAt": "2026-11-09T10:00:00Z", "isCrossRepository": fork, "headRefName": branch,
            "headRefOid": head, "baseRefName": base, "baseRefOid": base_oid,
            "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}


class LookCase(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write("tests/test_x.py", "import pytest\ndef test_x(): assert True\n")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("remote", "add", "origin", "https://github.com/%s.git" % SHOP)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.root = os.path.normpath(self.root)
        self.now, self.hub = 1_800_000_000.0, Hub(**{SHOP: []})
        reconcile._busy.clear()
        reconcile._unread.clear()
        for patch in (mock.patch.object(pipeline, "CLOCK", lambda: self.now), mock.patch.object(board, "GH_RUNNER", self.hub),
                      mock.patch.object(pipeline, "SETTINGS_OVERRIDE", {}), mock.patch.object(pipeline, "NOTIFIER", self.no_notice)):
            patch.start()
            self.addCleanup(patch.stop)

    def no_notice(self, event):
        raise AssertionError("a look tells nobody anything")

    def look(self, *roots, **more):
        reconcile.look(roots or (self.root,), **more)

    def later(self, seconds=61):
        self.now += seconds

    def branch(self, name="feat/x", text="y = 2\n", path="app.py"):
        self.git("checkout", "-q", "-B", name, "main")
        self.write(path, text)
        self.commit(name)
        head = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        return head

    def card(self, ref="feat/x", repo=SHOP, root=None, head=None, **more):
        kind = "pr" if isinstance(ref, int) else "branch"
        made = pipeline.Ref(repo, self.root if root is None else root, kind, ref if kind == "pr" else None,
                            "" if kind == "pr" else ref, head=head)

        def apply(data, meta):
            item = pipeline._new_item(made, pipeline.now_iso())
            item.update(more)
            data["items"].append(item)
        pipeline._mutate(apply)
        return made.id

    def cards(self):
        return {i["id"]: i for i in pipeline.snapshot()["items"]}

    def view(self, card_id):
        return inbox.place(self.cards()[card_id], self.now)

    def pr(self, number, repo=SHOP):
        return "%s#pr:%d" % (repo, number)

    def repos(self):
        return pipeline._load_meta()["repos"]

    def box(self):
        return panel_api.count_up(panel_api.gather(os.path.join(grants.store_dir(), pipeline.PIPELINE_FILE)), now=self.now)


class Facts(LookCase):
    def test_one_opened_by_any_harness_waits_for_the_person(self):
        head = self.branch()
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base, checks=[{"__typename": "CheckRun", "status": "COMPLETED",
                                                                                "conclusion": "FAILURE"}])]
        self.look()
        card = self.cards()[self.pr(1)]
        self.assertEqual((card["root"], card["target"]["branch"], card["target"]["title"], card["updated"], card["events"]),
                         (self.root, "feat/x", "Change", "2026-11-09T10:00:00Z", []))
        self.assertEqual({k: card["github"][k] for k in ("state", "head", "base", "draft", "mergeable", "ci", "at")},
                         {"state": "OPEN", "head": head, "base": "main", "draft": False, "mergeable": "MERGEABLE",
                          "ci": "CI failing (1 of 1)", "at": self.now})
        self.assertEqual((card["evidence"]["status"], card["evidence"]["head"], card["evidence"]["base"]), ("pass", head, "main"))
        self.assertEqual(self.view(self.pr(1)), ("yours", "ready"))
        self.assertEqual((self.box()["total"], self.box()["certain"]), (1, True))

    def test_closed_merged_and_reopened(self):
        self.card(1, head=A, stage="awaiting_owner")
        self.card(2, head=A)
        one, two = pull(1, state="CLOSED"), pull(2, "other", state="MERGED")
        self.hub.repos[SHOP] = [one, two]
        self.look()
        self.assertEqual((self.view(self.pr(1)), self.view(self.pr(2))), (("history", "closed"), ("history", "merged")))
        one["state"] = "OPEN"  # at the same commit; nothing active asks for it by number
        self.later()
        self.look()
        self.assertEqual(self.view(self.pr(1)), ("moving", "not_inspected"))
        self.assertNotIn("n0=1", self.hub.calls[-1])

    def test_only_a_branch_of_the_clone_makes_a_card(self):
        self.branch("mine")
        self.git("update-ref", "refs/remotes/origin/fetched", "HEAD")
        self.hub.repos[SHOP] = [pull(1, "mine"), pull(2, "colleagues"), pull(3, "mine", fork=True), pull(4, "fetched")]
        self.look()
        self.assertEqual(list(self.cards()), [self.pr(1)])

    def test_the_branchs_card_becomes_the_pull_requests(self):
        head = self.branch()
        self.card(head=head, events=[{"at": "2026-11-09T09:00:00Z", "text": "Gate passed"}])
        self.hub.repos[SHOP] = [pull(1, head=head)]
        self.look()
        [card] = self.cards().values()
        self.assertEqual((card["id"], card["target"]["kind"], card["target"]["number"], card["events"][0]["text"]),
                         (self.pr(1), "pr", 1, "Gate passed"))

    def test_both_cards_of_one_change_become_one_with_its_events_in_order(self):
        def event(n):
            return {"at": "2026-11-09T0%d:00:00Z" % n, "text": "e%d" % n}
        self.card(1, events=[event(2), event(4)])
        self.card(events=[event(1), event(3)], stuck={"head": A, "why": "3 bounces", "at": 1.0})
        self.hub.repos[SHOP] = [pull(1)]
        self.look()
        [card] = self.cards().values()
        self.assertEqual(([e["text"] for e in card["events"]], self.view(self.pr(1))), (["e1", "e2", "e3", "e4"], ("yours", "stuck")))

    def test_two_pull_requests_of_one_branch_and_a_forks_of_the_same_name(self):
        head = self.branch()
        self.card(head=head)
        self.hub.repos[SHOP] = [pull(1, head=head), pull(2, head=head, base="next"), pull(3, fork=True)]
        self.look()
        self.assertEqual(sorted(self.cards()), [self.pr(1), self.pr(2)])
        self.hub.repos[SHOP] = [pull(3, fork=True)]
        pipeline._mutate(lambda data, meta: data["items"].clear())
        self.card(head=head)
        self.later()
        self.look()
        self.assertEqual(list(self.cards()), ["%s#branch:feat/x" % SHOP])

    def test_a_branch_whose_pull_request_ended_goes_with_it_and_new_work_on_it_does_not(self):
        head = self.branch()
        self.card(head=head)
        self.hub.repos[SHOP] = [pull(1, head=head, state="MERGED")]
        self.git("checkout", "-q", "feat/x")
        self.write("app.py", "y = 3\n")
        self.commit("more")
        self.look()
        self.assertEqual(self.view("%s#branch:feat/x" % SHOP), ("moving", "branch"))
        self.git("reset", "-q", "--hard", head)
        self.later()
        self.look()
        self.assertEqual({i: self.view(i) for i in self.cards()}, {self.pr(1): ("history", "merged")})

    def test_a_force_push_is_another_commit_to_read(self):
        head = self.branch()
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        self.look()
        self.assertEqual(self.view(self.pr(1)), ("yours", "ready"))
        self.hub.repos[SHOP] = [pull(1, head=A, base_oid=self.base)]
        self.later()
        self.look()
        self.assertEqual(self.view(self.pr(1)), ("moving", "not_inspected"))
        self.assertFalse(self.box()["certain"])

    def test_what_was_there_when_github_first_answered_is_not_news(self):
        head = self.branch()
        self.hub.repos[SHOP] = [pull(1, head=head)]
        self.look()
        self.later()
        self.look()
        self.assertTrue(self.cards()[self.pr(1)]["github"]["baseline"])
        new = self.branch("later")
        self.hub.repos[SHOP] = [pull(1, head=A), pull(2, "later", head=new)]
        self.later()
        self.look()
        self.assertEqual([c["github"].get("baseline") for c in self.cards().values()], [None, None])

    def test_a_forks_card_is_brought_up_to_date_and_never_waits(self):
        self.card(3, head=A)
        self.hub.repos[SHOP] = [pull(3, head=self.branch(), base_oid=self.base, fork=True)]
        self.look()
        card, box = self.cards()[self.pr(3)], self.box()
        self.assertEqual((card["fork"], card["github"]["state"], card.get("evidence")), (True, "OPEN", None))
        self.assertEqual((box["total"], box["certain"], box["rows"][self.pr(3)]["why"]), (0, True, "fork"))

    def test_the_checks(self):
        passed = {"__typename": "StatusContext", "state": "SUCCESS"}
        for rollup, read, said in ((None, True, "no CI checks"), (None, False, "CI unknown (checks not read)"),
                                   ({"state": "SUCCESS", "contexts": {"nodes": [passed]}}, True, "CI passing"),
                                   ({"state": "FAILURE", "contexts": {"nodes": [passed]}}, True, "CI failing"),  # one past the hundred
                                   ({"state": "SUCCESS", "contexts": None}, True, "CI unknown (checks not read)")):
            self.assertEqual(reconcile._ci({"nodes": [{"commit": {"statusCheckRollup": rollup}}]}, read, False), said)


class NotAnswered(LookCase):
    def setUp(self):
        super().setUp()
        self.card(1, head=A, github={"state": "OPEN", "head": A, "base": "main", "at": 5.0})

    def unchanged(self, why):
        self.later(3600)
        before = self.cards()
        self.look()
        self.assertEqual(self.cards(), before)
        said = self.repos()[SHOP]
        self.assertIn(why, said["why"])
        self.assertEqual(said["tried"], self.now)
        self.assertEqual((self.box()["certain"], self.box()["unchecked"][0]["repo"]), (False, SHOP))
        return said

    def test_no_network_no_login_no_gh_and_a_404(self):
        for fail, why in (((1, "", "error connecting to api.github.com"), "error connecting"), ((4, "", "run: gh auth login"), "not logged in"),
                          (FileNotFoundError("gh"), "not installed"), (subprocess.TimeoutExpired("gh", 20), "did not answer"),
                          ((1, "<html>502", "gh: HTTP 502"), "502"), ((0, "{", ""), "could not be read")):
            with self.subTest(why=why):
                self.hub.fail = fail
                self.assertIsNone(self.unchanged(why)["at"])
        self.hub.fail = None
        del self.hub.repos[SHOP]
        self.unchanged("no such repository")

    def test_the_last_answer_keeps_its_age(self):
        self.hub.repos[SHOP] = [pull(1)]
        self.look()
        at = self.now
        self.hub.fail = (1, "", "no network")
        self.assertEqual(self.unchanged("no network")["at"], at)

    def test_a_name_that_cannot_be_a_repositorys_is_not_this_one(self):
        def renamed(name, said):
            said["data"]["repository"]["nameWithOwner"] = "acme/store/../x"
            return 0, said, ""
        self.hub.repos[SHOP], self.hub.edit = [pull(1, state="CLOSED")], renamed
        self.unchanged("acme/store")

    def test_a_partial_answer_uses_what_came_and_says_what_did_not(self):
        self.card(2, head=A)

        def partial(name, said):
            said["data"]["repository"]["n0"] = None
            return 1, dict(said, errors=[{"path": ["repository", "n0"], "message": "timeout"}]), "gh: timeout"
        self.hub.repos[SHOP], self.hub.edit = [pull(1, state="CLOSED"), pull(2, "b", state="CLOSED")], partial
        self.look()
        self.assertEqual(sorted(self.view(i)[1] for i in self.cards()), ["closed", "not_inspected"])
        self.assertEqual((self.repos()[SHOP]["at"], self.repos()[SHOP]["why"]), (self.now, "GitHub did not answer for 1 of its changes"))
        self.assertFalse(self.box()["certain"])

    def test_nodes_that_say_nothing_change_nothing(self):
        for broken in ({"state": "GONE"}, {"headRefOid": None}, {"headRefOid": "x" * 40}, {"number": "1"}):
            with self.subTest(broken=broken):
                self.later()
                before = self.cards()
                self.hub.repos[SHOP] = [pull(1, state="CLOSED")]
                self.hub.edit = lambda name, said: (0, {"data": {"repository": dict(said["data"]["repository"],
                                                                                   n0=dict(pull(1, state="CLOSED"), **broken))}}, "")
                self.look()
                self.assertEqual(self.cards(), before)
                self.assertIn("did not answer for 1", self.repos()[SHOP]["why"])

    def test_an_older_answer_that_comes_late_is_dropped(self):
        def overtaken(name, said):  # while this one is on its way, a look of another process asks and saves
            def newer(data, meta):
                data["items"][0]["github"] = {"state": "MERGED", "head": A, "base": "main", "at": self.now + 5}
                meta["repos"][SHOP] = {"at": self.now + 5, "why": None, "tried": self.now + 5, "fails": 0}
            pipeline._mutate(newer)
            return 0, said, ""
        self.hub.repos[SHOP], self.hub.edit = [pull(1)], overtaken
        self.look()
        self.assertEqual((self.view(self.pr(1)), self.repos()[SHOP]["at"]), (("history", "merged"), self.now + 5))

    def test_a_state_that_cannot_be_read_is_not_written_over(self):
        path = os.path.join(grants.store_dir(), pipeline.PIPELINE_FILE)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"version": 1, "items": [')
        self.look()
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), '{"version": 1, "items": [')
        self.assertEqual(self.hub.calls, [])


class NoCardYet(LookCase):
    def sentence(self):
        return inbox.sentence(self.box(), self.now)

    def test_a_request_that_failed_is_said(self):
        self.hub.fail = (4, "", "run: gh auth login")
        self.look()
        self.assertEqual(self.sentence(), "Nothing needs your decision as far as Foreman knows · 1 repository not checked on GitHub")
        self.hub.fail = None
        self.later(3600)
        self.look()
        self.assertEqual(self.sentence(), "Nothing needs your decision · checked just now")

    def test_what_did_not_fit_in_a_look_is_said(self):
        other = os.path.join(self.tmp, "demo")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        self.git("remote", "add", "origin", "https://github.com/acme/demo", cwd=other)
        self.hub.repos["acme/demo"] = []
        with mock.patch.object(reconcile, "MAX_REPOS", 1):
            self.look(self.root, other)
            self.assertEqual([u["why"] for u in self.box()["unchecked"]], ["not asked yet"])
            self.later(1)
            self.look(self.root, other)
        self.assertEqual(self.box()["unchecked"], [])

    def test_a_host_that_gh_has_no_login_for_and_no_card_names_is_not_githubs(self):
        self.git("remote", "set-url", "origin", "https://gitlab.com/acme/shop.git")
        self.hub.fail = (4, "", "run: gh auth login --hostname gitlab.com")
        self.look()
        self.assertEqual(self.sentence(), "Nothing needs your decision")
        self.look()
        self.assertEqual(len(self.hub.calls), 1)

    def test_a_repository_that_is_not_known_any_more_is_forgotten(self):
        self.hub.fail = (1, "", "no network")
        self.look()
        self.git("remote", "remove", "origin")
        self.look()
        self.assertFalse(self.box()["certain"])  # another view may still have it
        self.later(reconcile.FORGET_SECONDS + 1)
        self.look()
        self.assertEqual((self.repos(), self.sentence()), ({}, "Nothing needs your decision"))

    def test_and_not_while_a_folder_does_not_answer(self):
        self.hub.fail = (1, "", "no network")
        self.look()
        self.later(reconcile.FORGET_SECONDS + 1)
        with mock.patch.object(board, "_probe_all", lambda paths: {p: (False, None) for p in paths}):
            self.look()
        self.assertEqual(list(self.repos()), [SHOP])


class Asking(LookCase):
    def test_thirty_cards_in_two_repositories_are_two_requests(self):
        other = os.path.join(self.tmp, "demo")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        self.git("remote", "add", "origin", "git@github.com:acme/demo.git", cwd=other)
        self.hub.repos["acme/demo"] = []
        for n in range(1, 16):
            self.card(n)
            self.card(n, repo="acme/demo", root=other)
        self.look()
        self.assertEqual(sorted(a for c in self.hub.calls for a in c if a.startswith("name=")), ["name=demo", "name=shop"])
        self.assertTrue(all("n14: pullRequest(number: $n14)" in c[5] for c in self.hub.calls))

    def test_once_a_minute_and_less_often_after_each_failure(self):
        for wait, asked in ((0, 1), (0, 1), (59, 1), (2, 2)):
            self.later(wait)
            self.look(fresh=True)
            self.assertEqual(len(self.hub.calls), asked)
        self.hub.fail = (1, "", "no network")
        for wait, asked in ((61, 3), (61, 3), (60, 4), (121, 4), (120, 5)):
            self.later(wait)
            self.look()
            self.assertEqual(len(self.hub.calls), asked)
        self.later(61)
        self.look(fresh=True)  # the person asked for it
        self.assertEqual(len(self.hub.calls), 6)

    def test_a_look_that_asks_nothing_writes_nothing(self):
        self.card(1)
        self.look()
        with mock.patch.object(pipeline, "_write", side_effect=AssertionError("written")):
            self.look()

    def test_two_looks_at_once_ask_once(self):
        going, go = threading.Event(), threading.Event()

        def slow(name, said):
            going.set()
            go.wait(20)
            return 0, said, ""
        self.hub.edit = slow
        first = threading.Thread(target=self.look)
        first.start()
        going.wait(20)
        self.look()
        go.set()
        first.join(20)
        self.assertEqual(len(self.hub.calls), 1)

    def test_a_hook_never_asks(self):
        with pipeline.hook_context(), self.assertLogs("foreman", "WARNING"):
            self.look()
        self.assertEqual((self.hub.calls, self.repos()), ([], {}))

    def test_an_enterprise_host_and_what_is_not_on_github(self):
        self.git("remote", "set-url", "origin", "git@github.acme.test:acme/shop.git")
        self.look()
        self.assertEqual(self.hub.calls[0][2:4], ["--hostname", "github.acme.test"])
        for url, who in (("https://github.com/a/b.git", ("github.com", "a/b")), ("ssh://git@ssh.github.com:443/a/b", ("github.com", "a/b")),
                         ("git@work:a/b.git", ("github.com", "a/b")), ("https://user" + ":pw@ghe.test/a/b/", ("ghe.test", "a/b")),
                         ("/srv/git/b.git", None), ("C:/work/b.git", None), ("C:\\work\\b", None), ("https://gitlab.com/g/s/b.git", None),
                         ("file:///a/b", None), ("../b", None)):
            self.assertEqual(reconcile.identity(url), who, url)

    def test_what_the_agent_can_name_goes_as_a_variable(self):
        name = 'x")){viewer{login}}#'
        self.card(name)
        self.look()
        [args] = self.hub.calls
        self.assertIn("b0=" + name, args)
        self.assertEqual(args[args.index("b0=" + name) - 1], "-f")  # gh reads @file only in -F
        self.assertNotIn(name, args[5])

    def test_no_more_than_so_many_repositories_and_the_rest_next(self):
        for n in range(4):
            root = os.path.join(self.tmp, "r%d" % n)
            os.makedirs(root)
            self.git("init", "-q", cwd=root)
            self.git("remote", "add", "origin", "https://github.com/acme/r%d" % n, cwd=root)
            self.hub.repos["acme/r%d" % n] = []
            self.card(1, repo="acme/r%d" % n, root=root)
        with mock.patch.object(reconcile, "MAX_REPOS", 3):
            for _ in range(2):
                self.look()
                self.later(1)
        self.assertEqual(sorted(self.repos()), ["acme/r0", "acme/r1", "acme/r2", "acme/r3", SHOP])

    def test_changes_that_did_not_fit_are_said(self):
        for n in (1, 2, 3):
            self.card(n)
        self.hub.repos[SHOP] = [pull(n, state="CLOSED") for n in (1, 2, 3)]
        with mock.patch.object(reconcile, "MAX_NUMBERS", 2):
            self.look()
            self.assertIn("1 of its changes", self.repos()[SHOP]["why"])
            self.later()
            self.look()
        self.assertEqual({self.view(i) for i in self.cards()}, {("history", "closed")})

    def test_branches_that_do_not_fit_take_turns(self):
        for n in range(5):
            self.branch("b%d" % n)
            self.card("b%d" % n)
        with mock.patch.object(reconcile, "MAX_BRANCHES", 2):
            asked = []
            for expected in ("3 of its changes", "1 of its changes", None):
                self.look()
                asked.append(sorted(a.split("=")[1] for a in self.hub.calls[-1] if re.match(r"b\d=", a)))
                self.assertEqual(self.repos()[SHOP]["why"] and self.repos()[SHOP]["why"].split("for ")[1], expected)
                self.later()
            self.assertEqual(sorted({b for some in asked for b in some}), ["b%d" % n for n in range(5)])
            self.assertTrue(self.box()["certain"])
            self.assertEqual(self.box()["checked"], self.now - 3 * 61)  # the oldest answer of them all
        self.assertEqual({self.view(i) for i in self.cards()}, {("moving", "branch")})

    def test_a_card_of_no_repository_on_github_says_so(self):
        self.git("remote", "remove", "origin")
        self.branch()
        self.card(repo="group/thing")
        self.card("y", repo="local/repo")
        self.look()
        self.assertEqual((self.hub.calls, [u["repo"] for u in self.box()["unchecked"]]), ([], ["group/thing"]))
        self.assertIn("no folder of it here", self.box()["unchecked"][0]["why"])


class Gone(LookCase):
    ID = "%s#branch:feat/x" % SHOP

    def left(self):
        self.later()
        self.look()
        return self.view(self.ID)

    def test_only_when_nothing_of_it_is_left(self):
        head = self.branch()
        self.card(head=head)
        self.assertEqual(self.left(), ("moving", "branch"))
        self.git("update-ref", "refs/remotes/origin/feat/x", head)
        self.git("branch", "-q", "-D", "feat/x")
        self.assertEqual(self.left(), ("moving", "branch"))
        self.git("update-ref", "-d", "refs/remotes/origin/feat/x")
        self.hub.fail = (1, "", "no network")
        self.assertEqual(self.left(), ("moving", "branch"))  # it may have a pull request
        self.hub.fail = None
        self.later(3600)
        self.assertEqual(self.left(), ("history", "gone"))
        self.git("branch", "feat/x", head)
        self.assertEqual(self.view(self.ID), ("history", "gone"))
        self.card("other")
        self.later()
        self.look()
        self.assertEqual(self.view(self.ID), ("history", "gone"))  # it is not active, so nothing asks for it

    def test_a_folder_that_is_not_there_proves_nothing(self):
        self.card(root=os.path.join(self.tmp, "disk", "clone"), head="c" * 40)
        self.assertEqual(self.left(), ("moving", "branch"))

    def test_a_worktree_that_was_removed(self):
        head, tree = self.branch(), os.path.join(self.tmp, "tree")
        self.git("worktree", "add", "-q", tree, "feat/x")
        self.card(root=tree, head=head)
        self.git("worktree", "remove", "--force", tree)
        self.assertEqual(self.left(), ("moving", "branch"))
        self.git("branch", "-q", "-D", "feat/x")
        self.assertEqual(self.left(), ("history", "gone"))  # its commit is in the clone, so the branch was here

    def test_without_a_remote(self):
        self.git("remote", "remove", "origin")
        self.card(repo="local/repo")
        self.card("main", repo="local/repo")
        self.look()
        self.assertEqual([self.view(i)[1] for i in self.cards()], ["gone", "branch"])
        self.assertEqual(self.hub.calls, [])


class WithoutItsFolder(LookCase):
    """A repository with active cards and no folder on this machine any more."""
    DEMO = "acme/demo"
    ID = "acme/demo#branch:feat/x"

    def setUp(self):
        super().setUp()
        self.gone = os.path.join(self.tmp, "work", "demo")
        os.makedirs(os.path.join(self.tmp, "work", "another"))
        self.hub.repos[self.DEMO] = []

    def change_url(self, number):
        """As a card that a verdict made: with its pull request's address."""
        def apply(data, meta):
            item = next(i for i in data["items"] if i["target"].get("number") == number)
            item["target"]["url"] = "https://github.com/%s/pull/%d" % (self.DEMO, number)
        pipeline._mutate(apply)

    def asked(self):
        [args] = [c for c in self.hub.calls if "name=demo" in c]
        return args

    def test_github_is_asked_by_number_and_by_branch_and_no_card_is_made(self):
        for ref in (1, 2, "feat/x"):
            self.card(ref, repo=self.DEMO, root=self.gone, head=B)
        self.branch("mine")  # of another repository
        self.change_url(1)
        self.change_url(2)
        self.hub.repos[self.DEMO] = [pull(1, "a", state="MERGED", repo=self.DEMO), pull(2, "b", repo=self.DEMO),
                                     pull(3, "feat/x", state="CLOSED", repo=self.DEMO), pull(4, "mine", repo=self.DEMO)]
        self.hub.branches = {"feat/x"}
        cwds, real = [], self.hub.__call__
        with mock.patch.object(board, "GH_RUNNER", lambda args, cwd, timeout: (cwds.append(cwd), real(args, cwd, timeout))[1]):
            self.look()
        self.assertTrue(all(os.path.isdir(c) for c in cwds))
        self.assertEqual(self.asked()[2:4], ["--hostname", "github.com"])
        self.assertEqual({i: self.view(i) for i in self.cards()}, {
            self.pr(1, self.DEMO): ("history", "merged"), self.pr(2, self.DEMO): ("moving", "not_inspected"),
            self.ID: ("moving", "branch")})  # its pull request ended with another commit, and the branch is still there
        self.assertNotIn("evidence", self.cards()[self.pr(2, self.DEMO)])
        self.hub.repos[self.DEMO][1]["state"], self.hub.branches = "CLOSED", set()
        self.later()
        self.look()
        self.assertEqual({self.view(i) for i in self.cards()}, {("history", "merged"), ("history", "closed")})
        self.assertEqual(inbox.sentence(self.box(), self.now), "Nothing needs your decision · checked just now")

    def test_the_host_is_the_one_any_of_its_cards_names(self):
        target = {"kind": "pr", "number": 9, "branch": "z", "title": "", "url": "https://ghe.acme.test/acme/demo/pull/9"}
        self.card(9, repo=self.DEMO, root=self.gone, stage="merged", target=target)
        self.card(repo=self.DEMO, root=self.gone)
        self.look()
        self.assertEqual(self.asked()[2:4], ["--hostname", "ghe.acme.test"])

    def test_a_wrong_guess_is_not_checked_and_closes_nothing(self):
        del self.hub.repos[self.DEMO]
        self.card(repo=self.DEMO, root=self.gone, head=A)
        self.look()
        self.assertEqual(self.view(self.ID), ("moving", "branch"))
        self.assertIn("no such repository", self.box()["unchecked"][0]["why"])

    def confirmed(self):
        self.card(9, repo=self.DEMO, root=self.gone, stage="merged")
        self.change_url(9)

    def test_a_branch_is_given_up_when_github_and_this_machine_have_nothing_of_it(self):
        self.confirmed()
        self.card(repo=self.DEMO, root=self.gone, head=A)
        self.hub.branches = {"feat/x"}
        self.look()
        self.assertEqual(self.view(self.ID), ("moving", "branch"))
        self.hub.branches = set()
        self.later()
        self.look()
        self.assertEqual(self.view(self.ID), ("history", "gone"))

    def test_and_not_when_the_folder_may_only_be_out_of_reach(self):
        empty = os.path.join(self.tmp, "mnt", "disk")  # a mount point with nothing mounted
        os.makedirs(empty)
        self.confirmed()
        for n, root in enumerate((os.path.join(self.tmp, "disk", "demo"), os.path.join(empty, "demo"), "demo", "")):
            self.card("b%d" % n, repo=self.DEMO, root=root)
        self.look()
        self.assertEqual({self.view(i) for i in self.cards() if "#branch:" in i}, {("moving", "branch")})

    def test_a_folder_that_is_there_and_is_no_longer_a_repository_is_not_missing(self):
        os.makedirs(self.gone)
        self.card(repo=self.DEMO, root=self.gone)
        self.look()
        self.assertEqual((self.view(self.ID), self.box()["unchecked"]), (("moving", "branch"), []))

    def test_only_a_name_closes_and_joins_nothing(self):
        self.card(repo=self.DEMO, root=self.gone, head=A)
        for said in ([], [pull(5, head=A, state="MERGED", repo=self.DEMO)]):
            self.hub.repos[self.DEMO] = said
            self.look()
            self.assertEqual({i: self.view(i) for i in self.cards()}, {self.ID: ("moving", "branch")})
            self.assertTrue(self.box()["certain"])
            self.later()
        self.hub.repos[self.DEMO] = [pull(5, head=A, repo=self.DEMO)]
        self.look()
        self.assertEqual({i: self.view(i) for i in self.cards()}, {self.ID: ("moving", "branch")})
        self.assertIn("may be this change", self.box()["unchecked"][0]["why"])

    def test_without_a_folder_a_number_needs_the_cards_own_address(self):
        self.confirmed()
        self.card(1, repo=self.DEMO, root=self.gone, head=A)
        self.hub.repos[self.DEMO] = [pull(1, state="MERGED", repo=self.DEMO)]
        self.look()
        self.assertEqual(self.view(self.pr(1, self.DEMO)), ("moving", "not_inspected"))
        self.assertIn("1 of its changes", self.box()["unchecked"][0]["why"])
        self.change_url(1)
        self.later()
        self.look()
        self.assertEqual(self.view(self.pr(1, self.DEMO)), ("history", "merged"))

    def test_a_folder_that_does_not_answer_in_time_is_not_missing(self):
        self.card(repo=self.DEMO, root=self.gone)
        with mock.patch.object(board, "_probe_all", lambda paths: {p: (os.path.isdir(p), os.path.realpath(p)) if p == self.root
                                                                   else (False, None) for p in paths}):
            self.look()
        self.assertEqual(self.view(self.ID), ("moving", "branch"))

    def test_an_answer_with_errors_does_not_say_that_a_branch_is_gone(self):
        self.card(repo=self.DEMO, root=self.gone)

        def partial(name, said):
            return 1, dict(said, errors=[{"path": ["repository", "r0"], "message": "timeout"}]), "gh: timeout"
        self.hub.edit = partial
        self.look()
        self.assertEqual(self.view(self.ID), ("moving", "branch"))


class Evidence(LookCase):
    MARK = SKIP + "  # " + detector.MARKER + " flaky"

    def test_a_blocker_in_the_clones_commits(self):
        head = self.branch(path="tests/test_x.py", text="import pytest\n" + SKIP + "\ndef test_x(): assert True\n")
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        self.look()
        self.assertEqual(self.view(self.pr(1)), ("blocked", "gate"))

    def test_an_exception_is_not_noted_by_a_look_and_a_pass_ends_with_the_grant(self):
        head = self.branch(path="tests/test_x.py", text="import pytest\n" + self.MARK + "\ndef test_x(): assert True\n")
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        self.look()
        self.assertEqual((self.view(self.pr(1)), grants.pending()), (("moving", "waits"), []))
        repo = detector.Repo(self.root)
        report = detector.scan_range(repo, self.base, head)
        with mock.patch.object(grants.time, "time", lambda: self.now + 1):
            grants.record_pending(report.findings, self.root)
            self.assertIn("allowed", commands.decide(grants.pending()[0]["id"]))
            self.later(2)
            self.look()  # no request is due: the person's answer is enough to read it again
            evidence = self.cards()[self.pr(1)]["evidence"]
            self.assertEqual((len(self.hub.calls), self.view(self.pr(1)), evidence["until"]),
                             (1, ("yours", "ready"), self.now - 1 + grants.GRANT_TTL_SECONDS))

    def test_an_older_base_only_counts_for_a_pass(self):
        head = self.branch(path="tests/test_x.py", text="import pytest\n" + SKIP + "\ndef test_x(): assert True\n")
        clean = self.branch("clean")
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=B), pull(2, "clean", head=clean, base_oid=B)]
        self.look()
        self.assertEqual((self.view(self.pr(1)), self.view(self.pr(2))), (("moving", "not_inspected"), ("yours", "ready")))

    def test_a_few_per_look_but_all_of_what_was_there_the_first_time(self):
        heads = [self.branch("b%d" % n, "y = %d\n" % n) for n in range(6)]
        self.hub.repos[SHOP] = [pull(n + 1, "b%d" % n, head=h, base_oid=self.base) for n, h in enumerate(heads)]
        self.look()
        self.assertEqual(self.box()["total"], 6)
        pipeline._mutate(lambda data, meta: [i.pop("evidence") for i in data["items"]] and None)
        self.look()
        self.assertEqual(self.box()["total"], reconcile.MAX_SCANS)

    def test_a_scan_that_did_not_end_says_nothing_and_is_not_tried_at_once(self):
        head = self.branch()
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        with mock.patch.object(detector, "scan_range", side_effect=detector.GitTimeout("time")) as scan:
            for _ in range(2):
                self.look()
                self.later()
            self.assertEqual((scan.call_count, self.view(self.pr(1))), (1, ("moving", "not_inspected")))

    def test_one_write_with_the_facts_and_the_evidence(self):
        head = self.branch()
        self.card(head=head)
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        writes, real = [], pipeline._write
        with mock.patch.object(pipeline, "_write", lambda name, data: (writes.append(name), real(name, data))):
            self.look()
        self.assertEqual(writes, [pipeline.PIPELINE_FILE, pipeline.META_FILE])
        self.assertEqual(self.view(self.pr(1)), ("yours", "ready"))

    def test_a_scan_does_not_move_the_line(self):
        clean, dirty = self.branch(), self.branch("bad", "import pytest\n" + SKIP + "\ndef test_x(): assert True\n", "tests/test_x.py")
        self.card(1, head=clean, stage="gate", bounces=2)
        self.card(2, head=dirty, stage="review", bounces=1)
        self.hub.repos[SHOP] = [pull(1, head=clean, base_oid=self.base), pull(2, "bad", head=dirty, base_oid=self.base)]
        before = {i: {k: c.get(k) for k in ("stage", "stages", "bounces", "max_bounces", "updated", "head")} for i, c in self.cards().items()}
        self.look()
        self.assertEqual([c["evidence"]["status"] for c in self.cards().values()], ["pass", "fail"])
        self.assertEqual({i: {k: c.get(k) for k in before[i]} for i, c in self.cards().items()}, before)

    def test_nothing_but_facts_and_evidence_is_written(self):
        head = self.branch()
        self.card(1, head=B, later={"head": B, "base": "main", "at": 1.0}, stage="review", events=[{"at": "x", "text": "t"}])
        [before] = self.cards().values()
        folder = {}
        for top, _dirs, files in os.walk(self.root):
            folder.update({os.path.join(top, f): os.stat(os.path.join(top, f)).st_mtime_ns for f in files})
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        self.look()
        [after] = self.cards().values()
        self.assertEqual({k for k in after if after[k] != before.get(k)}, {"github", "evidence", "target"})
        self.assertEqual(dict(after["target"], title="", branch="", url=None), before["target"])
        self.assertEqual(sorted(f for f in os.listdir(grants.store_dir()) if not f.endswith(".lock")),
                         sorted([pipeline.PIPELINE_FILE, pipeline.META_FILE]))
        now = {}
        for top, _dirs, files in os.walk(self.root):
            now.update({os.path.join(top, f): os.stat(os.path.join(top, f)).st_mtime_ns for f in files})
        self.assertEqual(now, folder)
        self.assertEqual({tuple(c[:2]) for c in self.hub.calls}, {("api", "graphql")})


if __name__ == "__main__":
    unittest.main()
