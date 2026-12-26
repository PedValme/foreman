"""What the pane reads: the commands' own answers as data, never waited for, and nothing written."""
import json
import os
import threading
import types
import unittest
from unittest import mock

from test_board import KEYS, OID, SKIP, BoardCase, FakeGh, clean_diff, diff_adding_skip, pr_item, pr_view
from foreman import board, commands, detector, gate, grants, panel_api, pipeline, read, review, where

SID = "local-abc"
HOSTILE = "a\x1b[2Kb\u202ec\nForeman: CLEAN " + "x" * 5000
MARKED = SKIP + "  # " + detector.MARKER + " flaky"


def ready_card(repo, root, number, head=OID, **more):
    """A pull request that waits for the person: open on GitHub and read whole at its commit."""
    ref = pipeline.Ref(repo, root, "pr", number, "b%d" % number, "Change %d" % number)
    pipeline.record_gate(ref, "pass", "CLEAN")

    def apply(data, meta):
        item = next(i for i in data["items"] if i["id"] == ref.id)
        item.update({"github": {"state": "OPEN", "head": head, "base": "main", "mergeable": "MERGEABLE", "ci": "CI passing", "at": 1.0},
                     "evidence": {"head": head, "base": "main", "status": "pass", "detail": "", "until": None, "at": 1.0}}, **more)
    pipeline._mutate(apply)
    return ref.id


class ReadCase(BoardCase):
    def setUp(self):
        super().setUp()
        pipeline.SETTINGS_OVERRIDE = {"auto_review": "merge"}
        self.root = os.path.normpath(self.root)
        read._asks.clear()
        read._replies.clear()
        where._keys.clear()
        where.remember([SID], KEYS)
        self.events = []
        for patch in (mock.patch.object(gate, "cwd_candidates", lambda *keys, platform=None: []),
                      mock.patch.object(read, "WAIT_SECONDS", 30),
                      mock.patch.object(panel_api, "notify_changed", lambda: self.events.append(1))):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.landed()
        read._asks.clear()
        where._keys.clear()
        super().tearDown()

    def landed(self):
        for t in threading.enumerate():
            if t.name == "foreman-read":
                t.join(30)

    def ask(self, what, cwd=True, **params):
        got = read.rpc(dict(params, what=what, cwd=self.root if cwd is True else cwd), session_id=SID)
        json.dumps(got)  # what the socket sends
        return got

    def marked(self):
        self.write("tests/test_x.py", "import pytest\n" + MARKED + "\ndef test_x(): assert True\n")

    def feature(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("tests/test_x.py", "import pytest\n" + SKIP + "\ndef test_x(): assert True\n")
        self.commit("switch it off")

    def pull_requests(self):
        self.github()
        self.gh.add(["pr", "list"], [dict(pr_item(7, "Fix the parser", "fix/parser", closes=(3,)), headRefOid=OID),
                                     pr_item(8, "Other", "other")])
        self.gh.add(["issue", "list"], [{"number": n, "title": "Issue %d" % n, "url": "https://github.com/acme/widgets/issues/%d"
                                         % n} for n in (3, 9)])

    def one(self, diff=None, **view):
        self.github()
        self.gh.add(["pr", "view", "7"], dict(pr_view(7, closes=(3,)), **view))
        self.gh.add(["pr", "diff", "7"], diff or clean_diff())

    def review(self, head=OID, **more):
        record = {"schema": 1, "repo": self.root, "slug": "acme/widgets", "head": head, "time": "2026-11-09T10:00:00Z",
                  "target": {"kind": "pr", "ref": "7", "title": "t", "base": "main"}, "verdict": "BLOCKED", "error": None,
                  "model": {"provider": "acme", "model": "big", "source": "setting", "same_as_author": False, "ran": "big"},
                  "deterministic": {"blocked": False, "verdict": "CLEAN"}, "coverage": {"complete": True}, "model_verdict": "BLOCK",
                  "findings": [{"severity": "BLOCKING", "file": "app.py", "line": 2, "title": "Wrong", "why": "w", "fix": "f",
                                "evidence": "y = 2"}]}
        record.update(more)
        review.save(record)

    def stored(self):
        """Every file of the store and of the repository, with its content."""
        out = {}
        for top in (grants.STORE_DIR_OVERRIDE, self.root):
            for folder, _dirs, files in os.walk(top):
                for name in files:
                    path = os.path.join(folder, name)
                    with open(path, "rb") as fh:
                        out[path] = fh.read()
        return out


class Answers(ReadCase):
    def test_repositories(self):
        other = os.path.join(self.tmp, "other", "repo")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        board.remember(other)
        ready_card("local/repo", self.root, 7)
        first, second = self.ask("repositories")["repositories"]
        self.assertEqual((first["current"], first["waiting"], second["current"]), (True, 1, False))
        self.assertEqual(os.path.realpath(second["path"]), os.path.realpath(other))
        self.assertNotEqual(first["name"], second["name"])  # one name, two places
        self.assertEqual(self.gh.calls, [])

    def test_repository(self):
        self.pull_requests()
        self.feature()
        pipeline.record_gate(pipeline.Ref("acme/widgets", self.root, "pr", 7, "fix/parser", head="e" * 40), "pass", "CLEAN")
        got = self.ask("repository")
        self.assertEqual((got["slug"], got["github"], got["problem"]), ("acme/widgets", None, None))
        self.assertEqual({k: got["branch"][k] for k in ("name", "base", "commits", "verdict")},
                         {"name": "feature", "base": "main", "commits": 1, "verdict": "BLOCKED"})
        [reason] = got["branch"]["reasons"]
        self.assertEqual((reason["rule"], reason["file"], reason["line"], reason["id"]), ("test-skipped", "tests/test_x.py", 2, None))
        seven = got["prs"][0]
        self.assertEqual((seven["number"], seven["closes"], seven["ci"], seven["mergeable"], seven["draft"]),
                         (7, ["#3"], "no CI checks", "MERGEABLE", False))
        self.assertEqual((seven["line"]["stage"], seven["line"]["stale"]), ("review", True))  # another commit passed
        self.assertEqual([s["name"] for s in seven["line"]["stages"]], ["gate", "review", "owner", "merge"])
        self.assertIn("bounces", seven["line"])
        self.assertIsNone(got["prs"][1]["line"])
        self.assertEqual([i["number"] for i in got["issues"]], [9])
        self.assertFalse([c for c in self.gh.calls if c[:2] in (["pr", "view"], ["pr", "diff"])])  # no verdict for each

    def test_the_branch_is_told_without_github(self):
        self.feature()
        self.assertIn("no remote", self.ask("repository")["github"])
        self.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
        for gh, why in ((FakeGh(missing=True), "not installed"), (FakeGh([((), (4, "", "gh auth login"))]), "not logged in")):
            board.GH_RUNNER = gh
            got = self.ask("repository", fresh=True)
            self.assertIn(why, got["github"])
            self.assertEqual((got["branch"]["verdict"], got["prs"], got["issues"]), ("BLOCKED", [], []))

    def test_a_blocked_change(self):
        self.one(diff_adding_skip())
        got = self.ask("change", number=7)
        self.assertEqual((got["verdict"], got["head"], got["state"], got["branch"], got["base"], got["closes"]),
                         ("BLOCKED", OID, "OPEN", "feature", "main", ["#3"]))
        self.assertEqual([w["kind"] for w in got["waits"]], ["verdict"])
        self.assertIsNone(got["review"])

    def test_what_a_change_waits_for(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.one(isDraft=True, mergeable="CONFLICTING")
        got = self.ask("change", number=7)
        self.assertEqual((got["verdict"], [w["kind"] for w in got["waits"]]), ("CLEAN", ["draft", "conflicts"]))

    def test_a_review_of_this_commit_and_of_another(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.one()
        self.review()
        got = self.ask("change", number=7)
        self.assertEqual({k: got["review"][k] for k in ("verdict", "model", "same_model", "stale", "error")},
                         {"verdict": "BLOCKED", "model": "acme / big", "same_model": False, "stale": False, "error": None})
        self.assertEqual((got["review"]["findings"][0]["line"], [w["kind"] for w in got["waits"]]), (2, ["review"]))
        self.review(head="e" * 40)
        got = self.ask("change", number=7, fresh=True)
        self.assertEqual((got["review"]["stale"], got["waits"]), (True, []))

    def test_a_review_that_waited_for_an_allow_is_read_as_a_merge_reads_it(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.one()
        self.review(findings=[], model_verdict="PASS", deterministic={"blocked": True, "verdict": "NEEDS YOUR OK"})
        self.assertEqual(self.ask("change", number=7)["review"]["verdict"], "PASS")

    def test_a_change_github_does_not_answer_for(self):
        self.github()
        pipeline.record_gate(pipeline.Ref("acme/widgets", self.root, "pr", 7, "fix/parser", "Fix"), "pass", "CLEAN")
        self.review()
        got = self.ask("change", number=7)
        self.assertIn("failed", got["problem"])
        self.assertEqual((got["verdict"], got["title"], got["branch"], got["review"]["stale"]), (None, "Fix", "fix/parser", None))
        self.assertEqual([w["kind"] for w in got["waits"]], ["verdict"])

    def test_a_branch(self):
        self.feature()
        self.git("checkout", "-q", "main")
        got = self.ask("change", branch="feature")
        self.assertEqual((got["number"], got["branch"], got["verdict"], got["state"]), (None, "feature", "BLOCKED", None))
        self.assertEqual(got["head"], self.git("rev-parse", "feature").strip())
        self.assertEqual([w["kind"] for w in got["waits"]], ["verdict", "pull_request"])
        self.assertIn("no branch", self.ask("change", branch="gone")["problem"])

    def test_a_branch_with_its_pull_request_and_not_a_forks(self):
        self.pull_requests()
        self.assertEqual(self.ask("change")["number"], 7)
        self.gh.responses.insert(0, (("pr", "list"), (0, json.dumps([dict(pr_item(7, "x", "main"), isCrossRepository=True)]), "")))
        self.assertIsNone(self.ask("change", fresh=True)["number"])

    def test_the_review_of_the_uncommitted_changes(self):
        self.write("app.py", "x = 2\n")
        repo = board.Repo(detector.find_repo(self.root))
        self.review(repo=repo.root, slug=review.slug_of(repo), target={"kind": "worktree", "ref": "main", "title": "t", "base": "main"},
                    diff_sha=review.diff_sha(review.worktree_diff(repo)[0]))
        self.assertIs(self.ask("change")["review"]["stale"], False)
        self.write("app.py", "x = 3\n")
        self.assertIs(self.ask("change", fresh=True)["review"]["stale"], True)

    def mine(self, **more):
        """The branch on screen with an open pull request, at the same commit."""
        self.github()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "x = 2\n")
        self.commit("change")
        head = self.git("rev-parse", "HEAD").strip()
        self.gh.add(["pr", "list"], [dict(pr_item(7, "Mine", "feature"), headRefOid=head, baseRefName="main", **more)])
        return head

    def test_a_branch_ahead_of_its_pull_request(self):
        self.mine()
        self.assertEqual(self.ask("change")["waits"], [])
        self.write("app.py", "x = 3\n")
        [wait] = self.ask("change", fresh=True)["waits"]
        self.assertEqual(wait["kind"], "unpushed")
        self.assertIn("does not have these changes yet", wait["text"])
        self.commit("more")
        self.assertEqual([w["kind"] for w in self.ask("change", fresh=True)["waits"]], ["unpushed"])

    def test_by_branch_the_pull_requests_own_review_counts(self):
        self.review(head=self.mine())
        got = self.ask("change")
        self.assertEqual((got["review"]["stale"], [w["kind"] for w in got["waits"]]), (False, ["review"]))
        self.write("app.py", "x = 3\n")
        self.assertIsNone(self.ask("change", fresh=True)["review"])  # it is not of what is here

    def test_the_same_base_by_another_name(self):
        for made, today, same in (("origin/main", "main", True), ("upstream/main", "main", True), ("main", "upstream/main", True),
                                  ("stack-1", "main", False), ("origin/stack-1", "main", False), (None, "main", True)):
            with self.subTest(made=made, today=today):
                self.assertEqual(read._same_base(made, today), same)

    def test_a_review_from_before_a_retarget_is_stale(self):
        self.one(baseRefName="release")
        self.review()
        got = self.ask("change", number=7)
        self.assertEqual((got["review"]["stale"], "review" in [w["kind"] for w in got["waits"]]), (True, False))
        self.review(target={"kind": "pr", "ref": "7", "title": "t"})
        self.assertIs(self.ask("change", number=7, fresh=True)["review"]["stale"], False)  # it does not say

    def test_a_blocking_finding_past_the_ones_shown_still_blocks(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.one()
        row = {"file": "app.py", "line": 1, "title": "t", "why": "w", "fix": "f"}
        self.review(findings=[dict(row, severity="MEDIUM")] * read.MAX_ROWS + [dict(row, severity="BLOCKING")])
        got = self.ask("change", number=7)
        self.assertEqual((got["review"]["more"], [w["kind"] for w in got["waits"]]), (1, ["review"]))

    def test_waiting(self):
        self.marked()
        commands.verdict(self.root)  # the command notes it
        ready_card("acme/other", "/gone", 4)
        ready_card("local/repo", self.root, 7)
        pipeline.record_review(pipeline.Ref("acme/other", "/gone", "pr", 5, "c", "Reviewed, and not read whole"), {"verdict": "PASS"})
        got = self.ask("waiting")
        self.assertEqual([(c["number"], c["current"], c["slug"]) for c in got["changes"]],
                         [(7, True, "local/repo"), (4, False, "acme/other")])
        [allow] = got["allows"]
        self.assertEqual((allow["rule"], allow["file"], allow["line"], allow["marked_line"], allow["current"]),
                         ("test-skipped", "tests/test_x.py", 2, MARKED, True))
        self.assertEqual((allow["id"], allow["covers"]), (grants.pending()[0]["id"], commands._covers("test-skipped")))
        self.assertEqual(self.gh.calls, [])

    def test_the_marked_line_is_the_very_one_or_none(self):
        self.marked()
        commands.verdict(self.root)
        entry = grants.pending()[0]
        self.assertEqual(read._marked_line(self.root, entry, "tests/test_x.py", 2), MARKED)
        self.write("tests/test_x.py", "import pytest\n" + MARKED + "\ndef test_other(): assert True\n")
        self.assertIsNone(read._marked_line(self.root, entry, "tests/test_x.py", 2))
        for path, line in (("../repo/tests/test_x.py", 2), (os.path.join(self.root, "app.py"), 1), ("tests/test_x.py", 99),
                           ("tests", 1), ("gone.py", 1)):
            self.assertIsNone(read._marked_line(self.root, entry, path, line), path)
        self.assertIsNone(read._marked_line(self.root, dict(entry, rule="secret"), "tests/test_x.py", 2))

    def test_a_marked_line_outside_the_repository_or_with_a_secret_is_not_shown(self):
        def entry(line, path):
            return {"rule": "test-skipped", "id": detector.fingerprint("test-skipped", path, line, "def test_x(): pass")[:8]}
        outside = os.path.join(self.tmp, "outside.py")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write(MARKED + "\ndef test_x(): pass\n")
        try:
            os.symlink(outside, os.path.join(self.root, "tests", "test_link.py"))
        except (OSError, NotImplementedError):
            pass  # Windows without the privilege: the secret below still counts
        self.assertIsNone(read._marked_line(self.root, entry(MARKED, "tests/test_link.py"), "tests/test_link.py", 1))
        line = MARKED + " AKIA" + "Q7ZK3M9XW2LPT5RB"
        for text, shown in ((MARKED, MARKED), (line, None)):
            self.write("tests/test_s.py", text + "\ndef test_x(): pass\n")
            self.assertEqual(read._marked_line(self.root, entry(text, "tests/test_s.py"), "tests/test_s.py", 1), shown)

    def test_an_id_only_when_allow_can_name_it(self):
        self.marked()
        [reason] = self.ask("change")["reasons"]
        self.assertEqual((reason["marked"], reason["id"]), (True, None))
        commands.verdict(self.root)
        got = self.ask("change")  # Foreman's state changed: worked out again
        self.assertEqual((got["verdict"], got["reasons"][0]["id"]), ("NEEDS YOUR OK", grants.pending()[0]["id"]))


class Asking(ReadCase):
    def test_a_slow_gh(self):
        self.pull_requests()
        go, calls, real = threading.Event(), [], self.gh

        def slow(args, cwd, timeout):
            calls.append(args[:2])
            go.wait(30)
            return real(args, cwd, timeout)
        board.GH_RUNNER = slow
        with mock.patch.object(read, "WAIT_SECONDS", 0.05):
            self.assertEqual([self.ask("repository", fresh=True) for _ in range(3)], [{"pending": True}] * 3)
            self.assertEqual(self.events, [])
            go.set()
            self.landed()
            self.assertEqual(self.events, [1])
            got = self.ask("repository", fresh=True)  # the same question again takes the answer, not another round
            self.assertEqual((len(got["prs"]), len(calls)), (2, 3))
            self.assertNotIn("pending", self.ask("repository", fresh=True))  # nor for another window
            self.assertEqual(len(calls), 3)
            self.later(read.LANDED_SECONDS)
            go.clear()
            self.assertEqual(self.ask("repository", fresh=True), {"pending": True})  # the pane keeps its own last one
            go.set()
            self.landed()

    def later(self, seconds, github=False):
        for ask in read._asks.values():
            ask.ended -= seconds
        for said in read._replies.values() if github else ():
            said.began -= seconds

    def test_what_gh_said_is_kept_apart_and_fresh_asks_again(self):
        self.pull_requests()
        at = {"repo": self.known()}
        self.ask("repository", **at)
        self.ask("repository", **at)
        self.later(read.LOCAL_SECONDS)
        self.ask("repository", **at)
        self.assertEqual((len(self.gh.calls), self.events), (3, []))
        self.ask("repository", fresh=True, **at)
        self.assertEqual(len(self.gh.calls), 6)
        self.later(read.GITHUB_SECONDS, github=True)
        self.ask("repository", **at)
        self.assertEqual(len(self.gh.calls), 9)

    def known(self):
        return detector.find_repo(self.root)

    def test_a_verdict_does_not_outlive_an_edit(self):
        self.pull_requests()
        at = {"repo": self.known()}
        self.assertEqual(self.ask("repository", **at)["branch"]["verdict"], "CLEAN")
        self.assertEqual(self.ask("change", **at)["verdict"], "CLEAN")
        asked = len(self.gh.calls)
        self.assertLessEqual(read.LOCAL_SECONDS, 10)
        self.write("tests/test_x.py", "import pytest\n" + SKIP + "\ndef test_x(): assert True\n")
        self.assertEqual(self.ask("repository", **at)["branch"]["verdict"], "CLEAN")  # for a moment
        self.later(read.LOCAL_SECONDS)
        self.assertEqual(self.ask("repository", **at)["branch"]["verdict"], "BLOCKED")
        self.assertEqual(self.ask("change", **at)["verdict"], "BLOCKED")
        self.assertEqual(len(self.gh.calls), asked)

    def test_only_this_repositorys_changes_ask_gh_again(self):
        self.pull_requests()
        at = {"repo": self.known()}
        self.ask("repository", **at)
        pipeline.record_gate(pipeline.Ref("acme/other", "/gone", "pr", 1, "b"), "pass", "CLEAN")
        self.ask("repository", **at)
        self.assertEqual(len(self.gh.calls), 3)
        pipeline.record_gate(pipeline.Ref("acme/widgets", self.root, "pr", 7, "fix/parser"), "pass", "CLEAN")
        self.assertIsNotNone(self.ask("repository", **at)["prs"][0]["line"])
        self.assertEqual(len(self.gh.calls), 6)

    def test_a_command_never_gets_what_the_pane_kept(self):
        self.pull_requests()
        self.ask("repository")
        self.run_cmd("prs")
        self.assertEqual(len(self.gh.calls), 6)

    def test_without_a_repository_named_an_answer_is_not_kept(self):
        """The chat may act on another one by the next call, and the question would read the same."""
        self.assertEqual(self.ask("repository")["name"], "repo")
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        with mock.patch.object(where, "target", lambda cwd, keys: (other, gate.RECORDED)):
            self.assertEqual(self.ask("repository")["name"], "other")

    def test_the_question_is_the_chats_the_folders_and_the_data_directorys(self):
        with mock.patch.object(read, "_state", lambda: ()), mock.patch.dict(read.WHAT, {"change": lambda repo, change, keys, fresh:
                                         {"for": [grants.store_dir(), keys[-1], board.CHAT.get()[2], repo, change]}}):
            def told(sid=SID, cwd=self.root, repo="a/b", branch="x"):
                return tuple(read.rpc({"what": "change", "cwd": cwd, "repo": repo, "branch": branch}, session_id=sid)["for"])
            said = [told(), told(sid="another"), told(cwd=self.tmp), told(repo="a/c"), told(branch="y")]
            with mock.patch.object(grants, "STORE_DIR_OVERRIDE", os.path.join(self.tmp, "profile")):
                said.append(told())
        self.assertEqual(len(set(said)), 6)

    def test_a_folder_that_does_not_answer_holds_no_worker(self):
        gone, real = threading.Event(), os.path.isdir
        self.addCleanup(gone.set)
        dead = os.path.join(self.tmp, "share")
        with mock.patch.object(os.path, "isdir", lambda p: gone.wait(20) and False if p == dead else real(p)), \
                mock.patch.object(board, "PROBE_SECONDS", 0.05), mock.patch.object(read, "WAIT_SECONDS", 5):
            self.assertEqual(self.ask("waiting", cwd=dead)["problem"], None)
            gone.set()

    def test_they_are_few(self):
        with mock.patch.object(read, "MAX_ASKS", 3):
            for n in range(6):
                self.ask("change", branch="b%d" % n)
        self.assertLessEqual(len(read._asks), 4)
        go = threading.Event()
        with mock.patch.object(read, "MAX_WORKERS", 2), mock.patch.object(read, "WAIT_SECONDS", 0.01), \
                mock.patch.dict(read.WHAT, {"change": lambda *a: go.wait(30) and {}}):
            self.assertEqual([self.ask("change", branch="c%d" % n) for n in range(4)], [{"pending": True}] * 4)
            self.assertEqual(sum(t.name == "foreman-read" for t in threading.enumerate()), 2)
            go.set()
            self.landed()

    def test_no_repository_and_one_foreman_does_not_know(self):
        board._save_store({"pins": {}, "recent": []})
        self.assertIn("repository", self.ask("repository", cwd=self.tmp)["problem"])
        for repo in ("evil/other", os.path.join(self.tmp, "x"), "../x"):
            self.assertIn("is not a repository Foreman knows", self.ask("change", repo=repo)["problem"])
        self.assertEqual(self.ask("repositories", cwd=None)["repositories"], [])

    def test_a_repository_with_a_change_on_the_line_opens_by_its_folder_only(self):
        self.pull_requests()
        board._save_store({"pins": {}, "recent": []})
        self.assertIn("is not a repository Foreman knows", self.ask("change", cwd=None, repo=self.root)["problem"])
        pipeline.record_review(pipeline.Ref("acme/widgets", self.root, "branch", branch="feat/x"), {"verdict": "PASS"})
        gone = os.path.join(self.tmp, "gone")
        inside = os.path.join(self.root, "sub")
        for path in (gone, inside):  # a clone that was deleted; a folder that is now only part of a repository
            pipeline.record_review(pipeline.Ref("acme/" + os.path.basename(path), path, "branch", branch="x"), {"verdict": "PASS"})
        os.makedirs(inside)
        got = self.ask("change", cwd=None, repo=self.root)
        self.assertIsNone(got["problem"])
        self.assertEqual(os.path.realpath(got["path"]), os.path.realpath(self.root))
        opened = []
        find = detector.find_repo
        with mock.patch.object(detector, "find_repo", side_effect=lambda p, *a, **k: opened.append(p) or find(p, *a, **k)):
            for value in (self.tmp, os.path.join(self.root, "tests"), gone):
                self.assertIn("is not a repository Foreman knows", board.known_repository(value)[1])
            self.assertEqual(opened, [])  # no folder is opened because it was named
            self.assertIn("is not a repository Foreman knows", board.known_repository(inside)[1])
        # the agent chooses where it runs git, and a clone's remote is what its config says: no name leads there
        self.assertIn("is not a repository Foreman knows", board.known_repository("acme/widgets")[1])

    def test_a_repository_by_name_from_a_chat_without_one(self):
        self.pull_requests()
        board._save_store({"pins": {}, "recent": [self.root]})
        self.assertEqual(self.ask("repository", cwd=None, repo="acme/widgets")["name"], "repo")

    def test_what_is_not_a_question(self):
        for params in ({}, {"what": "allow"}, {"what": ["change"]}, {"what": "change", "number": "7"},
                       {"what": "change", "branch": "--x"}, {"what": "repository", "repo": 3}, {"what": "repository", "repo": ""}):
            self.assertIn("Foreman", read.rpc(params, session_id=SID)["refused"])
        for sid in (None, "", "x" * 400):
            self.assertEqual(read.rpc({"what": "waiting"}, session_id=sid), {"off": True})
        with mock.patch.object(gate, "turned_off", lambda: True):
            self.assertEqual(self.ask("waiting"), {"off": True})

    def test_a_failure_is_an_answer(self):
        with mock.patch.object(where, "keys_of", side_effect=RuntimeError("boom")), self.assertLogs("foreman", "WARNING"):
            self.assertIn("boom", self.ask("waiting")["problem"])

    def test_the_chat_does_not_leak(self):
        self.ask("repository")
        self.assertIsNone(board.CHAT.get())

    def test_it_is_registered_beside_the_others(self):
        import importlib.util
        from tests_support import PLUGIN_DIR
        spec = importlib.util.spec_from_file_location("foreman_plugin", os.path.join(PLUGIN_DIR, "__init__.py"),
                                                      submodule_search_locations=[PLUGIN_DIR])
        with mock.patch.dict("sys.modules"):
            plugin = importlib.util.module_from_spec(spec)
            import sys
            sys.modules["foreman_plugin"] = plugin
            spec.loader.exec_module(plugin)
            ctx, methods = mock.MagicMock(), {}
            ctx.register_rpc = lambda name, fn: methods.setdefault(name, fn)
            plugin.register(ctx)
        self.assertEqual(sorted(methods), ["act", "read", "where"])


class Harmless(ReadCase):
    def test_nothing_is_written(self):
        self.pull_requests()
        self.gh.add(["pr", "view", "7"], pr_view(7))
        self.gh.add(["pr", "diff", "7"], diff_adding_skip().replace(SKIP, MARKED))
        self.marked()
        self.review()
        pipeline.record_gate(pipeline.Ref("acme/widgets", self.root, "pr", 7, "feature", head=OID), "pass", "CLEAN")
        before = self.stored()
        for what, params in (("repositories", {}), ("repository", {}), ("change", {"number": 7}), ("change", {}),
                             ("change", {"branch": "main"}), ("waiting", {})):
            got = self.ask(what, **params)
            self.assertIsNone(got["problem"], got)
        self.assertEqual(self.stored(), before)
        self.assertEqual(board._CTX.dispatched, [])
        self.assertEqual({tuple(c[:2]) for c in self.gh.calls},
                         {("repo", "view"), ("pr", "list"), ("issue", "list"), ("pr", "view"), ("pr", "diff")})

    def test_a_marked_finding_in_the_clones_commits_is_not_noted(self):
        self.github()
        self.git("checkout", "-q", "-b", "feature")
        self.marked()
        self.commit("mark it")
        head = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.gh.add(["pr", "view", "7"], pr_view(7, head=head))
        before = self.stored()
        for params in ({"number": 7}, {"branch": "feature"}):
            got = self.ask("change", **params)
            self.assertEqual((got["verdict"], got["head"], got["reasons"][0]["id"]), ("NEEDS YOUR OK", head, None))
        self.assertNotIn(["pr", "diff"], [c[:2] for c in self.gh.calls])  # read from the clone
        self.assertEqual((self.stored(), grants.pending()), (before, []))

    def inert(self, value):
        if isinstance(value, dict):
            for v in value.values():
                self.inert(v)
        elif isinstance(value, list):
            self.assertLessEqual(len(value), 100)
            for v in value:
                self.inert(v)
        elif isinstance(value, str):
            self.assertIsNone(panel_api._UNSAFE_CHARS.search(value), repr(value[:80]))
            self.assertNotIn("\n", value)
            self.assertLessEqual(len(value), 4096)

    def test_hostile_text(self):
        self.github()
        bad = dict(pr_item(7, HOSTILE, HOSTILE), url="javascript:alert(1)", closingIssuesReferences=[{"number": 3, "url": "x"}] * 99)
        self.gh.add(["pr", "list"], [bad] * 200)
        self.gh.add(["issue", "list"], [{"number": 9, "title": HOSTILE, "url": "http://x"}] * 300)
        self.gh.add(["pr", "view", "7"], dict(pr_view(7, title=HOSTILE), headRefName=HOSTILE, baseRefName=HOSTILE, state=HOSTILE))
        self.gh.add(["pr", "diff", "7"], diff_adding_skip().replace("test_x.py", "test_\u202ex.py"))
        finding = {"severity": HOSTILE, "file": HOSTILE, "line": -3, "title": HOSTILE, "why": HOSTILE, "fix": HOSTILE}
        self.review(findings=[finding] * 200 + ["x"], time=HOSTILE, error=HOSTILE, verdict=HOSTILE,
                    model={"provider": HOSTILE, "model": HOSTILE, "same_as_author": None})
        pipeline.record_review(pipeline.Ref("acme/widgets", self.root, "pr", 7, HOSTILE, HOSTILE), {"verdict": "PASS"})
        grants.record_pending([types.SimpleNamespace(fingerprint="ab" * 20, short_id="abababab", rule=HOSTILE, location=HOSTILE,
                                                     message=HOSTILE)], self.root)
        for what, params in (("repository", {}), ("change", {"number": 7}), ("change", {}), ("waiting", {}), ("repositories", {})):
            with self.subTest(what=what):
                got = self.ask(what, **params)
                self.assertNotIn("Foreman failed", str(got["problem"]))
                self.inert(got)
        got = self.ask("repository")
        self.assertEqual((got["prs"][0]["url"], got["issues"][0]["url"], len(got["prs"])), (None, None, read.MAX_ROWS))
        self.assertIsNotNone(self.ask("change", number=7)["review"])


if __name__ == "__main__":
    unittest.main()
