"""What a change's card keeps: questions that end, scans of the whole change, a stuck agent, one card per change, and a
file that is never lost. Fakes only: no model, no network, and the clock of the pipeline is fixed."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from tests_support import PLUGIN_DIR  # first: it puts plugin/ on sys.path
from foreman import board, commands, finish, gate, grants, inbox, pipeline, review, running
from test_merge_two_steps import MergeCase, OID, OTHER
from test_pipeline import KEYS, FakeCtx, FakeGh, FakeLlm, FinishBase, PipelineCase, SKIP, answer, finding, pr_view

A, B, C = "a" * 40, "b" * 40, "c" * 40
MARK = "  # " + gate.MARKER + ": flaky on CI"
BAD = {"verdict": "BLOCKED", "findings": [finding("BLOCKING", "a.py", "x")], "cache_key": "k1"}
GOOD = {"verdict": "PASS", "findings": [], "cache_key": "k2", "deterministic": {"verdict": "CLEAN"}}


def store(name="pipeline.json"):
    return os.path.join(grants.store_dir(), name)


def texts(item):
    return [e["text"] for e in item["events"]]


class Cards(PipelineCase):
    def card(self, ref=None):
        return pipeline.find(ref or self.ref())

    def ids(self):
        return sorted(i["id"] for i in pipeline.snapshot()["items"])

    def ready(self, ref):
        pipeline.record_gate(ref, "pass", "CLEAN", "Gate passed")
        pipeline.record_review(ref, GOOD)


class QuestionsEnd(Cards):
    def asked(self):
        ref = self.ref()
        self.ready(ref)
        pipeline.record_waiting(ref, "merge question asked")
        self.assertEqual(self.card()["stage"], "awaiting_owner")
        return ref

    def test_an_answer_puts_it_back_where_its_review_left_it(self):
        ref = self.asked()
        pipeline.record_question_ended(ref, "You cancelled the merge")
        self.assertEqual((self.card()["stage"], texts(self.card())[-1]), ("ready", "You cancelled the merge"))
        self.assertNotIn("question", self.card())

    def test_a_failed_review_is_what_it_goes_back_to(self):
        ref = self.ref()
        pipeline.record_gate(ref, "pass", "CLEAN")
        pipeline.record_review(ref, dict(BAD, findings=[finding("HIGH", "a.py", "x")]), then="awaiting_owner")
        pipeline.record_waiting(ref)
        pipeline.record_question_ended(ref)
        self.assertEqual(self.card()["stage"], "review")

    def test_one_that_nobody_answers_ends_with_its_time(self):
        self.asked()
        self.tick(pipeline.QUESTION_SECONDS - 1)
        self.assertEqual(self.card()["stage"], "awaiting_owner")
        self.tick(1)
        self.assertEqual(self.card()["stage"], "ready")  # read, with nothing written
        pipeline.record_event(self.ref(), "something else")
        with open(store(), encoding="utf-8") as fh:
            [item] = json.load(fh)["items"]
        self.assertEqual((item["stage"], "question" in item), ("ready", False))
        self.assertIn("The merge question is no longer open; nobody answered it", texts(item))

    @unittest.skipUnless(os.name == "posix", "Windows ends it by its time")
    def test_one_whose_process_died_ends_with_it(self):
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        with mock.patch.object(pipeline.os, "getpid", return_value=dead.pid):
            self.asked()
        self.assertEqual(self.card()["stage"], "ready")

    def test_one_a_harness_asks_itself_outlives_the_process_that_asked(self):
        ref = self.asked()
        pipeline.record_asked_elsewhere(ref)
        self.assertIsNone(self.card()["question"]["pid"])
        self.assertEqual(self.card()["stage"], "awaiting_owner")

    def test_a_refused_merge_asks_nobody(self):
        pipeline.record_merge_refused(self.asked(), "CI failed before the confirmation")
        self.assertEqual(self.card()["stage"], "ready")

    def test_an_answer_about_an_older_commit_does_not_bring_it_back(self):
        old = self.asked()
        pipeline.record_gate(self.ref(head=B), "pass", "CLEAN")
        pipeline.record_question_ended(old, "You cancelled the merge")
        self.assertEqual((self.card()["head"], self.card()["stage"]), (B, "review"))

    def test_a_question_of_an_older_version_is_left_as_it_is(self):
        self.asked()
        with open(store(), encoding="utf-8") as fh:
            data = json.load(fh)
        del data["items"][0]["question"]
        with open(store(), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(self.card()["stage"], "awaiting_owner")
        self.assertNotEqual(inbox.place(self.card(), self.clock[0])[1], "question")


class QuestionsOfAMerge(PipelineCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
        board.pin(self.root, KEYS)
        board.GH_RUNNER = FakeGh(pr_view())

    def merge(self, args="merge 7", choice="merge", can_ask=True):
        ctx = FakeCtx(FakeLlm(parsed=answer()), choice=choice, can_ask=can_ask)
        review._CTX = ctx
        board.bind(ctx)
        # reviewed before, as a person does: a merge makes no review
        review.record_in_pipeline(review.run_review("7", where=self.root), then="awaiting_owner")
        commands.handle_slash(args, session_key=KEYS[0])

    def stage(self):
        return pipeline.get("acme/widgets#pr:7")["stage"]

    def test_cancelled_unanswered_or_refused_after_a_yes(self):
        for choice, said in (("cancel", "You cancelled the merge"), (None, "Merge question not answered; nothing merged")):
            self.merge(choice=choice)
            self.assertEqual((self.stage(), texts(pipeline.get("acme/widgets#pr:7"))[-1]), ("ready", said))
        with mock.patch.object(board, "_terminal", return_value=("denied", "")):
            self.merge()
        self.assertEqual(self.stage(), "ready")

    def test_a_merge_confirmed_beforehand_leaves_no_question_behind(self):
        with mock.patch.object(board, "_terminal", return_value=("denied", "")):
            self.merge("merge 7 --yes", can_ask=False)
        self.assertEqual(self.stage(), "ready")
        self.assertEqual(self.sent, [])  # nor a notice that it is ready, in the middle of its merge

    def test_an_interrupted_question_is_over_and_a_harness_s_own_is_not(self):
        class Asking(BaseException):
            pass
        for stops, stage in ((KeyboardInterrupt, "ready"), (Asking, "awaiting_owner")):
            with mock.patch.object(board, "_confirm", side_effect=stops), self.assertRaises(stops):
                self.merge()
            self.assertEqual(self.stage(), stage)


class DesktopsCard(MergeCase):
    def stage(self):
        return pipeline.get("acme/widgets#pr:7")["stage"]

    def test_cancelled_expired_or_confirmed_too_late(self):
        self.slash("merge 7")
        self.assertEqual(self.stage(), "awaiting_owner")
        self.slash("merge 7 --cancel " + self.cards()[0]["id"])
        self.assertNotEqual(self.stage(), "awaiting_owner")
        self.slash("merge 7")
        with mock.patch.object(pipeline, "CLOCK", lambda now=pipeline.CLOCK: now() + running.CHOICE_SECONDS):
            self.assertNotEqual(self.stage(), "awaiting_owner")
        self.pr(isDraft=True)
        self.slash("merge 7 --confirm " + self.cards()[0]["id"])  # answered, and the merge says no without a question
        self.assertNotEqual(self.stage(), "awaiting_owner")

    def test_a_question_lasts_as_long_as_the_card(self):
        self.assertEqual(pipeline.QUESTION_SECONDS, running.CHOICE_SECONDS)


class Evidence(Cards):
    def test_a_scan_is_kept_with_the_commit_it_read(self):
        ref = self.ref()
        self.assertFalse(pipeline.record_evidence(ref, A, "main", "pass", "CLEAN"))  # it makes no card
        pipeline.record_gate(ref, "pass", "CLEAN")
        self.assertNotIn("evidence", self.card())  # a pass that does not say it was of the whole change
        self.assertTrue(pipeline.record_evidence(ref, A, "main", "pass", "CLEAN", until=NOW_PLUS))
        self.assertEqual(self.card()["evidence"], {"head": A, "base": "main", "status": "pass", "detail": "CLEAN",
                                                   "until": NOW_PLUS, "at": self.clock[0]})

    def test_a_part_does_not_undo_what_the_whole_did_not_pass(self):
        ref = self.ref()
        for status in ("fail", "pending"):
            pipeline.record_gate(ref, status, "1 blocker(s): secret", "Gate on PR #6", evidence=dict(
                head=A, base="main", status=status, detail="1 blocker(s): secret"))
            pipeline.record_gate(ref, "pass", "CLEAN", "Gate passed the agent's changes")
            self.assertEqual((pipeline.stage_of(self.card(), "gate")["status"], self.card()["stage"]), (status, "gate"))
            self.assertEqual(texts(self.card())[-1], "Gate passed the agent's changes")
        pipeline.record_gate(self.ref(head=B), "pass", "CLEAN")  # another commit
        self.assertEqual(self.card()["stage"], "review")

    def test_the_whole_passes_what_the_whole_had_not(self):
        ref = self.ref()
        for status in ("fail", "pass"):
            pipeline.record_gate(ref, status, "x", evidence=dict(head=A, base="main", status=status, detail="x"))
        self.assertEqual(self.card()["stage"], "review")

    def test_a_scan_that_finds_something_is_the_gate_s_stage_too(self):
        ref = self.ref()
        self.ready(ref)
        pipeline.record_evidence(ref, A, "main", "fail", "1 blocker(s): secret")
        self.assertEqual((self.card()["stage"], pipeline.stage_of(self.card(), "gate")["status"]), ("gate", "fail"))

    def test_the_local_commit_of_a_pull_request_s_branch_is_named(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        pipeline.record_gate(self.ref("branch", head=B), "pass", "CLEAN", evidence=dict(
            head=B, base="main", status="pass", detail="CLEAN"))
        self.assertEqual((self.card()["head"], self.card()["evidence"]["head"]), (A, B))
        pushed = dict(self.card(), github={"state": "OPEN", "head": B, "base": "main"})
        self.assertEqual(inbox.place(pushed, self.clock[0]), ("yours", "ready"))

    def test_an_answer_about_an_exception_drops_what_it_may_change(self):
        for status, until, kept in (("pending", None, False), ("fail", None, False), ("pass", NOW_PLUS, False), ("pass", None, True)):
            ref = self.ref()
            pipeline.record_gate(ref, "pass", "CLEAN")
            pipeline.record_evidence(ref, A, "main", status, "x", until)
            pipeline.event_in_repo(self.root, "You allowed 1234")
            self.assertEqual("evidence" in self.card(), kept, (status, until))


NOW_PLUS = 1_700_000_000 + 3600


class WhatAPushProves(PipelineCase):
    """Real pushes to a repository on disk: which ones read the whole change."""

    def setUp(self):
        super().setUp()
        remote = os.path.join(self.tmp, "remote.git")
        self.git("init", "-q", "--bare", remote, cwd=self.tmp)
        self.git("remote", "add", "origin", remote)
        self.write("app.py", "x = 1\n")
        self.write("tests/test_app.py", "def test_x():\n    assert True\n")
        self.commit("base")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "feat/x")

    def change(self, rel, text):
        self.write(rel, text)
        self.commit("change " + rel)
        return self.git("rev-parse", "HEAD").strip()

    def run_gate(self, command):
        return gate.on_pre_tool_call("terminal", {"command": command, "workdir": self.root})

    def card(self):
        return pipeline.find(pipeline.local_ref(self.root))

    def test_the_first_push_reads_it_whole_and_the_next_one_a_part(self):
        head = self.change("app.py", "x = 2\n")
        self.assertIsNone(self.run_gate("git push -u origin feat/x"))
        ev = self.card()["evidence"]
        self.assertEqual((ev["head"], ev["base"], ev["status"], ev["until"]), (head, "main", "pass", None))
        self.git("push", "-q", "-u", "origin", "feat/x")
        self.change("app.py", "x = 3\n")
        self.assertIsNone(self.run_gate("git push"))
        self.assertEqual(self.card()["evidence"]["head"], head)  # still the first one's: the new commit was read from it
        self.assertEqual(self.card()["stage"], "review")

    def test_opening_the_pull_request_reads_it_whole(self):
        self.change("app.py", "x = 2\n")
        self.git("push", "-q", "-u", "origin", "feat/x")
        head = self.change("app.py", "x = 3\n")
        self.assertIsNone(self.run_gate("gh pr create --fill"))
        self.assertEqual((self.card()["evidence"]["head"], self.card()["evidence"]["base"]), (head, "main"))
        self.git("push", "-q", "origin", "main:next")
        self.git("fetch", "-q", "origin")
        self.assertIsNone(self.run_gate("gh pr create --fill --base next"))
        self.assertEqual(self.card()["evidence"]["base"], "next")

    def test_a_refused_push_is_evidence_too(self):
        self.change("tests/test_app.py", SKIP + "\ndef test_x():\n    assert True\n")
        self.assertEqual(self.run_gate("git push -u origin feat/x")["action"], "block")
        self.assertEqual(self.card()["evidence"]["status"], "fail")
        self.write("app.py", "x = 2\n")
        gate.on_pre_verify(coding=True, attempt=0, changed_paths=[os.path.join(self.root, "app.py")], session_id="s")
        self.assertEqual(pipeline.stage_of(self.card(), "gate")["status"], "fail")  # its own commit still has it

    def test_an_exception_gives_it_an_end(self):
        self.change("tests/test_app.py", SKIP + MARK + "\ndef test_x():\n    assert True\n")
        self.assertEqual(self.run_gate("git push -u origin feat/x")["action"], "block")
        self.assertEqual(self.card()["evidence"]["status"], "pending")
        ok, entry = grants.grant(grants.pending()[0]["id"])
        self.assertTrue(ok)
        self.assertIsNone(self.run_gate("git push -u origin feat/x"))
        self.assertEqual((self.card()["evidence"]["status"], self.card()["evidence"]["until"]), ("pass", entry["expires"]))

    def test_a_commit_and_the_end_of_a_turn_are_never_evidence(self):
        self.change("app.py", "x = 2\n")
        path = self.write("app.py", "x = 3\n")
        self.assertIsNone(self.run_gate("git commit -am more"))
        gate.on_pre_verify(coding=True, attempt=0, changed_paths=[path], session_id="s")
        self.assertEqual(self.card()["stage"], "review")
        self.assertNotIn("evidence", self.card())

    def test_nor_a_push_of_more_than_one_branch_or_from_a_local_base(self):
        self.change("app.py", "x = 2\n")
        self.assertEqual(self.run_gate("git push --all")["action"], "approve")
        self.assertNotIn("evidence", self.card())
        self.git("update-ref", "-d", "refs/remotes/origin/main")  # only the local main, which the agent can move
        self.run_gate("git push -u origin feat/x")
        self.assertNotIn("evidence", self.card())

    def test_nor_where_a_report_gates_it_that_may_not_be_the_commit_s(self):
        self.git("checkout", "-q", "main")
        self.write(".foreman.json", '{"sarif": "scan.sarif"}\n')
        self.write(".gitignore", "scan.sarif\n")
        self.commit("a report gates the change")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-B", "feat/x")
        self.change("app.py", "x = 2\n")
        self.write("scan.sarif", json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "s"}}, "results": []}]}))
        for command in ("git push -u origin feat/x", "gh pr create --fill"):
            self.assertIsNone(self.run_gate(command))
        board.pin(self.root, KEYS)
        board.bind(FakeCtx())
        commands.handle_slash("", session_key=KEYS[0])
        self.assertEqual(self.card()["stage"], "review")
        self.assertNotIn("evidence", self.card())

    def test_another_branch_s_push_is_that_branch_s_evidence(self):
        head = self.change("app.py", "x = 2\n")
        self.assertIsNone(self.run_gate("git commit --allow-empty -m x"))  # feat/x has a card
        self.git("checkout", "-q", "-b", "other", "main")
        self.change("app.py", "x = 9\n")
        self.assertIsNone(self.run_gate("git push origin feat/x"))
        [mine] = [i for i in pipeline.snapshot()["items"] if i["target"]["branch"] == "feat/x"]
        self.assertEqual(mine["evidence"]["head"], head)
        self.assertNotIn("evidence", self.card())

    def test_the_board_and_a_branch_s_verdict(self):
        board.pin(self.root, KEYS)
        board.bind(FakeCtx())
        head = self.change("app.py", "x = 2\n")
        commands.handle_slash("verdict", session_key=KEYS[0])
        self.assertIsNone(self.card())  # a verdict makes no card for a branch
        commands.handle_slash("", session_key=KEYS[0])
        self.assertEqual((self.card()["evidence"]["head"], self.card()["evidence"]["base"]), (head, "main"))
        head = self.change("app.py", "x = 3\n")
        self.git("checkout", "-q", "main")
        commands.handle_slash("verdict feat/x", session_key=KEYS[0])
        self.git("checkout", "-q", "feat/x")
        self.assertEqual(self.card()["evidence"]["head"], head)
        self.change("app.py", "x = 4\n")
        self.write("tests/test_app.py", SKIP + "\ndef test_x():\n    assert True\n")  # not committed
        commands.handle_slash("verdict", session_key=KEYS[0])
        self.assertEqual(self.card()["evidence"]["head"], head)  # what blocks may not be in the commit

    def test_a_commit_made_while_it_was_read_was_not_read(self):
        self.change("app.py", "x = 2\n")
        real = commands.verdict

        def slow(*args, **kwargs):
            found = real(*args, **kwargs)
            self.change("app.py", "x = 3\n")
            return found
        board.pin(self.root, KEYS)
        board.bind(FakeCtx())
        with mock.patch.object(commands, "verdict", slow):
            commands.handle_slash("", session_key=KEYS[0])
        self.assertNotIn("evidence", self.card())
        scan = gate._push_report

        def slow_push(*args):
            self.change("app.py", "x = 4\n")
            return scan(*args)
        with mock.patch.object(gate, "_push_report", slow_push):
            self.run_gate("git push -u origin feat/x")
        self.assertNotIn("evidence", self.card())


class APullRequestsVerdict(MergeCase):
    def items(self):
        return pipeline.snapshot()["items"]

    def test_it_is_evidence_of_the_head_it_read(self):
        self.slash("verdict 7")
        [item] = self.items()
        self.assertEqual({k: item["evidence"][k] for k in ("head", "base", "status")}, {"head": OID, "base": "main", "status": "pass"})
        self.pr(head=OTHER)
        self.slash("merge 7")
        self.assertEqual(self.items()[0]["evidence"]["head"], OTHER)

    def test_a_finished_one_or_a_fork_s_makes_no_card(self):
        for change in ({"state": "MERGED"}, {"state": "CLOSED"}, {"isCrossRepository": True}):
            self.pr(**change)
            self.slash("verdict 7")
            self.assertEqual(self.items(), [], change)

    def test_one_that_has_a_card_is_seen_to_end(self):
        self.slash("verdict 7")
        self.pr(state="MERGED")
        self.slash("verdict 7")
        [item] = self.items()
        self.assertEqual(item["stage"], "merged")
        self.assertEqual(texts(item)[-1], "Merged on GitHub")
        self.assertNotEqual(pipeline.stage_of(item, "owner")["status"], "approved")  # nobody approved it here

    def test_a_fork_s_being_merged_has_one_and_it_never_takes_the_clone_s_branch(self):
        mine = pipeline.Ref("acme/widgets", self.root, "branch", branch="feature", head=OTHER)
        pipeline.record_gate(mine, "fail", "1 blocker(s): secret", "mine")
        self.pr(isCrossRepository=True)
        self.slash("merge 7")
        self.assertEqual(sorted(i["id"] for i in self.items()), ["acme/widgets#branch:feature", "acme/widgets#pr:7"])
        pipeline.record_gate(mine, "pass", "CLEAN", "mine again")
        self.assertIn("mine again", texts(pipeline.get("acme/widgets#branch:feature")))


class AnotherCommit(Cards):
    def test_nothing_of_the_old_commit_speaks_for_the_new_one(self):
        ref = self.ref()
        self.ready(ref)
        pipeline.record_event(self.ref(head=B), "pushed")
        item = self.card()
        self.assertEqual(item["stage"], "gate")
        self.assertEqual({s["status"] for s in item["stages"]}, {"pending"})

    def test_a_scan_that_already_read_it_does(self):
        self.ready(self.ref())
        pipeline.record_evidence(self.ref(), B, "main", "pass", "CLEAN")  # the push's gate, before it was pushed
        pipeline.record_event(self.ref(head=B), "pushed")
        self.assertEqual((self.card()["stage"], pipeline.stage_of(self.card(), "gate")["status"]), ("review", "pass"))

    def test_a_new_round_keeps_what_is_told_by_its_own_commit(self):
        ref = self.ref()
        pipeline.record_gate(ref, "pass", "CLEAN")
        pipeline.record_rejected(ref, "no")

        def later(data, meta):
            data["items"][0].update(later={"head": A}, github={"state": "OPEN", "head": B}, newer_field=1)
        pipeline._mutate(later)
        pipeline.record_gate(self.ref(head=B), "pass", "CLEAN")
        item = self.card()
        self.assertEqual((item["stage"], item["later"], item["github"]["state"], item["newer_field"]), ("review", {"head": A}, "OPEN", 1))


class Stuck(FinishBase):
    def item(self):
        return pipeline.items_for(root=self.root)[0]

    def test_the_bounce_limit_and_what_ends_it(self):
        ref = pipeline.local_ref(self.root)
        for n in range(3):
            self.assertNotIn("stuck", self.item() if n else {})
            pipeline.record_review(ref, dict(BAD, cache_key="k%d" % n), bounce=True)
        self.assertEqual((self.item()["stuck"]["head"], inbox.place(self.item(), 0)), (ref.head, ("yours", "stuck")))
        self.assertIn("3 bounce", self.item()["stuck"]["why"])
        pipeline.record_review(ref, dict(GOOD))
        self.assertNotIn("stuck", self.item())

    def test_the_budget_a_new_commit_a_merge_and_a_rejection(self):
        ref = pipeline.local_ref(self.root)
        newer = pipeline.Ref(ref.slug, self.root, "branch", branch=ref.branch, head=B)
        for ends in (lambda: pipeline.record_event(newer, "x"), lambda: pipeline.record_merged(ref, "squash"),
                     lambda: pipeline.record_rejected(ref, "no")):
            os.path.exists(store()) and os.unlink(store())
            for _ in range(pipeline.review_budget()):
                pipeline.count_model_call(ref)
            self.assertIsNone(finish.step(self.root, "s", 0))
            self.assertIn("budget used up", self.item()["stuck"]["why"])
            ends()
            self.assertNotIn("stuck", self.item())

    def test_on_a_pull_request_the_agent_s_new_commit_ends_it_before_it_is_pushed(self):
        ref = pipeline.local_ref(self.root)
        pr = pipeline.Ref(ref.slug, self.root, "pr", 9, branch=ref.branch, head=C)
        pipeline.record_gate(pr, "pass", "CLEAN")
        pipeline.record_needs_owner(ref, "bounce limit reached")
        self.assertEqual(self.item()["stuck"]["head"], C)  # the commit the person sees
        pipeline.record_event(ref, "the same commit")
        self.assertIn("stuck", self.item())
        pipeline.record_event(pipeline.Ref(ref.slug, self.root, "branch", branch=ref.branch, head=B), "another")
        self.assertNotIn("stuck", self.item())


class WhatMakesACard(Cards):
    def branch(self, name, head=A):
        return self.ref("branch", branch=name, head=head)

    def test_a_clean_pass_where_there_is_no_change_makes_none(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.git("update-ref", "refs/remotes/origin/develop", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        for name in ("main", "master", "HEAD", "develop"):
            pipeline.record_gate(self.branch(name), "pass", "CLEAN", "Gate passed")
            self.assertEqual(self.ids(), [], name)
        pipeline.record_gate(self.branch("main"), "fail", "1 blocker(s): secret", "Gate blocked")
        pipeline.record_gate(self.branch("main"), "pass", "CLEAN", "Gate passed")  # it is there, and it says it was fixed
        self.assertEqual((self.ids(), self.card(self.branch("main"))["stage"]), (["acme/widgets#branch:main"], "review"))

    def test_a_finished_pull_request_s_branch_only_with_new_commits(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        old = self.git("rev-parse", "HEAD").strip()
        self.write("app.py", "x = 2\n")
        self.commit("the pull request's last commit")
        head = self.git("rev-parse", "HEAD").strip()
        pipeline.record_gate(self.ref(head=head), "pass", "CLEAN")
        pipeline.record_merged(self.ref(head=head), "squash")
        for known in (head, old):  # ``old``: GitHub's "Update branch" made the last one, and this clone does not have it checked out
            for status in ("pass", "fail"):
                pipeline.record_gate(self.branch("feat/x", known), status, "x", "again")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])
        self.assertEqual(self.card()["stage"], "merged")
        pipeline.record_gate(self.branch("feat/x", B), "pass", "CLEAN")
        self.assertEqual(self.ids(), ["acme/widgets#branch:feat/x", "acme/widgets#pr:6"])

    def test_closed_on_github_is_finished_and_rejected_without_closing_is_not(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        pipeline.record_rejected(self.ref(), "fix the tests")
        pipeline.record_event(self.branch("feat/x", B), "the fix")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])
        self.assertIn("the fix", texts(self.card()))
        pipeline.record_rejected(self.ref(), "no", closed=True)
        self.assertEqual(self.card()["github"]["state"], "CLOSED")
        pipeline.record_gate(self.branch("feat/x", B), "pass", "CLEAN")
        self.assertEqual(self.ids(), ["acme/widgets#branch:feat/x", "acme/widgets#pr:6"])


class OneCard(Cards):
    def forget(self):
        for name in (pipeline.PIPELINE_FILE, pipeline.META_FILE):
            if os.path.exists(store(name)):
                os.unlink(store(name))

    def both(self, first):
        """A pull request's card that did not know its branch, and the branch's own."""
        number = pipeline.Ref("acme/widgets", self.root, "pr", 6, head=A)
        branch = self.ref("branch")
        for ref in ((number, branch) if first == "pr" else (branch, number)):
            pipeline.record_gate(ref, "pass", "CLEAN", "gate of the " + ref.kind)
            self.tick()
            pipeline.record_review(ref, dict(BAD, cache_key="k-" + ref.kind), bounce=True)
            self.tick()
            pipeline.count_model_call(ref)
        self.assertEqual(len(self.ids()), 2)
        pipeline.record_evidence(branch, A, "main", "pass", "CLEAN")

    def test_whichever_came_first(self):
        for first in ("pr", "branch"):
            with self.subTest(first=first):
                self.forget()
                self.both(first)
                pipeline.record_event(self.ref(), "now it is known")
                [item] = pipeline.snapshot()["items"]
                self.assertEqual((item["id"], item["target"]["kind"], item["bounces"]), ("acme/widgets#pr:6", "pr", 2))
                self.assertEqual([e["at"] for e in item["events"]], sorted(e["at"] for e in item["events"]))
                self.assertEqual(len(item["events"]), 5)
                self.assertEqual(item["evidence"]["head"], A)
                self.assertEqual(pipeline.model_calls(self.ref()), 2)
                for key in ("k-pr", "k-branch"):  # a review already counted is not counted again
                    pipeline.record_review(self.ref(), dict(BAD, cache_key=key), bounce=True)
                self.assertEqual(self.card()["bounces"], 2)

    def test_a_branch_that_becomes_a_pull_request_does_not_count_its_review_twice(self):
        pipeline.record_review(self.ref("branch"), BAD, bounce=True)
        pipeline.record_review(self.ref(), BAD, bounce=True)
        self.assertEqual((self.ids(), self.card()["bounces"]), (["acme/widgets#pr:6"], 1))

    def test_the_caps_hold(self):
        for ref in (pipeline.Ref("acme/widgets", self.root, "pr", 6, head=A), self.ref("branch")):
            for n in range(40):
                pipeline.record_event(ref, "%s %d" % (ref.kind, n))
            for n in range(3):
                pipeline.record_review(ref, dict(BAD, cache_key="%s%d" % (ref.kind, n)), bounce=True)
        pipeline.record_event(self.ref(), "x")
        self.assertEqual((len(self.card()["events"]), self.card()["bounces"]), (pipeline.MAX_EVENTS, 3))

    def test_a_remote_typed_with_other_capitals_is_the_same_repository(self):
        pipeline.record_gate(pipeline.Ref("Acme/Widgets", self.root, "branch", branch="feat/x", head=A), "pass", "CLEAN")
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        self.assertEqual(len(self.ids()), 1)

    def test_two_pull_requests_of_one_branch_stay_two(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        pipeline.record_gate(self.ref(number=7), "pass", "CLEAN")
        pipeline.record_gate(self.ref("branch"), "pass", "CLEAN")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6", "acme/widgets#pr:7"])

    def test_what_github_says_can_join_them(self):
        def join(number, **more):
            pipeline._mutate(lambda data, meta: pipeline.join(data, "acme/widgets", "feat/x", number, meta, **more))
        self.assertIsNone(join(6))
        pipeline.record_gate(self.ref("branch"), "pass", "CLEAN")
        join(5, finished_head=B)  # an older pull request of the branch: these commits are another change
        self.assertEqual(self.ids(), ["acme/widgets#branch:feat/x"])
        join(6)
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])

    def test_new_commits_are_not_taken_by_the_pull_request_that_finished(self):
        pipeline.record_gate(self.ref("branch", head=B), "pass", "CLEAN")
        pipeline.record_seen_merged(pipeline.Ref("acme/widgets", self.root, "pr", 6, branch="feat/x", head=A, over=True))
        self.assertEqual(self.ids(), ["acme/widgets#branch:feat/x", "acme/widgets#pr:6"])


class JoinedBounces(Cards):
    def counted(self, ref, *keys):
        for key in keys:
            pipeline.record_review(ref, dict(BAD, cache_key=key), bounce=True)

    def joined(self):
        pipeline.record_event(self.ref(), "now it is known")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])
        return self.card()["bounces"]

    def test_the_same_diff_on_both_cards_is_one_bounce(self):
        self.counted(pipeline.Ref("acme/widgets", self.root, "pr", 6, head=A), "k1", "k2")
        self.counted(self.ref("branch"), "k2", "k1")
        self.assertEqual(self.joined(), 2)

    def test_never_fewer_than_either_had_nor_those_of_an_earlier_round(self):
        number = pipeline.Ref("acme/widgets", self.root, "pr", 6, head=A)
        self.counted(number, "k1", "k2")
        pipeline.record_rejected(number, "no")
        number.head = B
        self.counted(number, "k3")  # a new round: one bounce
        self.counted(self.ref("branch", head=B), "k4", "k5")

        def forget(data, meta):
            meta["counted"].clear()
        self.assertEqual(self.card(number)["bounces"], 1)
        pipeline._mutate(forget)
        self.assertEqual(self.joined(), 2)

    def test_an_earlier_round_is_not_added(self):
        number = pipeline.Ref("acme/widgets", self.root, "pr", 6, head=A)
        self.counted(number, "k1", "k2")
        pipeline.record_rejected(number, "no")
        number.head = B
        self.counted(number, "k3")
        self.counted(self.ref("branch", head=B), "k4")
        self.assertEqual(self.joined(), 2)


class AForksBudget(Cards):
    def test_it_is_not_the_clone_s_branch_s(self):
        mine = self.ref("branch")
        for ends in (lambda f: pipeline.record_merged(f, "squash"), lambda f: pipeline.record_rejected(f, "no"),
                     lambda f: pipeline.record_seen_merged(f), pipeline.reset_model_calls):
            pipeline.count_model_call(mine)
            fork = pipeline.Ref("acme/widgets", self.root, "pr", 9, branch="feat/x", head=C, fork=True)
            pipeline.count_model_call(fork)
            before = pipeline.model_calls(mine)
            ends(fork)
            self.assertEqual((pipeline.model_calls(mine), pipeline.model_calls(fork)), (before, 0))


class TheLock(Cards):
    """Another process keeps the store's lock for longer than this one waits."""

    def setUp(self):
        super().setUp()
        pipeline.record_event(self.ref(), "first")
        fh = open(store() + ".lock", "a+b")
        self.addCleanup(fh.close)
        self.assertTrue(grants._try_lock(fh))
        self.other = fh
        patched = mock.patch.object(grants, "LOCK_SECONDS", 0.3)
        patched.start()
        self.addCleanup(patched.stop)

    def test_nothing_is_written_without_it(self):
        with open(store(), encoding="utf-8") as fh:
            before = fh.read()
        with self.assertLogs("foreman", level="WARNING"):
            pipeline.record_event(self.ref(), "lost")
            self.assertFalse(pipeline.record_evidence(self.ref(), A, "main", "pass", "CLEAN"))
            self.assertEqual(pipeline.count_model_call(self.ref()), 0)
        with open(store(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(self.card()["head"], A)  # reading waits for nobody
        self.other.close()
        pipeline.record_event(self.ref(), "second")
        self.assertEqual(texts(self.card()), ["first", "second"])

    def test_one_hook_waits_once_however_much_it_records(self):
        began = time.monotonic()
        with self.assertLogs("foreman", level="WARNING"), pipeline.hook_context():
            for n in range(20):
                pipeline.record_event(self.ref(), "lost")
        self.assertLess(time.monotonic() - began, 3)  # 20 waits of 0.3 s are 6

    def test_a_person_s_answer_is_not_lost_for_it(self):
        held = open(grants.store_path() + ".lock", "a+b")
        self.addCleanup(held.close)
        self.assertTrue(grants._try_lock(held))
        f = gate.detector.finding("test-skipped", "tests/test_a.py", 3, allowed=True, content=SKIP + MARK, following="def test_a():")
        with self.assertLogs("foreman.grants", level="WARNING"):
            grants.record_pending([f], self.root)
            self.assertTrue(grants.grant(f.short_id)[0])
        self.assertTrue(grants.is_granted(f.fingerprint, self.root))


class WhatAnExceptionLeavesBehind(Cards):
    def setUp(self):
        super().setUp()
        self.found = gate.detector.finding("test-skipped", "tests/test_a.py", 3, allowed=True, content=SKIP + MARK, following="def test_a():")
        self.whole = {"root": self.root, "branch": "feat/x", "head": A, "base": "main", "findings": [self.found]}
        grants.record_pending([self.found], self.root)
        grants.grant(self.found.short_id)

    def test_one_withdrawn_while_it_is_judged_never_leaves_a_pass_without_an_end(self):
        real, reads = grants._load, []

        def withdrawn_after(n):
            def load():
                data = real()
                reads.append(1)
                if len(reads) > n:
                    data["denied"].update(data["granted"])
                    data["granted"].clear()
                return data
            return load
        for n in range(4):
            del reads[:]
            with mock.patch.object(grants, "_load", withdrawn_after(n)):
                said = gate._evidence_of(self.whole)
            self.assertFalse(said["status"] == "pass" and said["until"] is None, (n, said))

    def test_a_verdict_that_leaned_on_one_withdrawn_since_is_no_evidence(self):
        v = {"allowed_by_user": [self.found.to_dict()]}
        self.assertIsNotNone(board._evidence(self.root, v, A, "main", ("pass", "CLEAN"))["until"])
        grants.deny(self.found.short_id)
        self.assertIsNone(board._evidence(self.root, v, A, "main", ("pass", "CLEAN")))
        self.assertEqual(board._evidence(self.root, v, A, "main", ("fail", "x"))["status"], "fail")


class TheFile(Cards):
    def test_a_damaged_card_stays_in_the_file_and_does_not_count(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        with open(store(), encoding="utf-8") as fh:
            data = json.load(fh)
        odd = [{"id": "acme/widgets#pr:9", "stage": "ready", "target": "?"}, "x", {"id": 3}]
        data["items"] = [odd[0]] + data["items"] + odd[1:]
        data["newer"] = {"kept": 1}
        with open(store(), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        for _ in range(2):
            pipeline.record_event(self.ref(), "x")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])
        with open(store(), encoding="utf-8") as fh:
            after = json.load(fh)
        self.assertEqual([i for i in after["items"] if i in odd], odd)
        self.assertEqual((len(after["items"]), after["newer"]), (4, {"kept": 1}))

    def test_one_that_cannot_be_read_is_never_written_over(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        for junk in ("{not json", "[1, 2]", "", json.dumps({"version": 9, "items": []}), json.dumps({"version": 1, "items": 3})):
            with open(store(), "w", encoding="utf-8") as fh:
                fh.write(junk)
            with self.assertLogs("foreman.pipeline", level="WARNING"):
                pipeline.record_gate(self.ref(), "pass", "CLEAN")
            with open(store(), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), junk)
            data, problem = pipeline.state()
            self.assertEqual(data, {"version": 1, "items": [], "follow": {}})
            self.assertEqual(problem, "unsupported" if "9" in junk else "unreadable")
        os.unlink(store())
        self.assertEqual(pipeline.state(), ({"version": 1, "items": [], "follow": {}}, None))  # missing is not unreadable
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])

    def test_nor_one_the_system_refuses(self):
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        for name in (pipeline.PIPELINE_FILE, pipeline.META_FILE):
            with open(store(name), encoding="utf-8") as fh:
                before = fh.read()
            real = open

            def refuse(path, *args, **kwargs):
                if str(path).endswith(name):
                    raise PermissionError("no")
                return real(path, *args, **kwargs)
            with mock.patch("builtins.open", refuse), self.assertLogs("foreman.pipeline", level="WARNING"):
                pipeline.record_event(self.ref(), "lost")
            with open(store(name), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before)

    def test_a_damaged_bookkeeping_is_put_aside_whole(self):
        with open(store(pipeline.META_FILE), "w", encoding="utf-8") as fh:
            fh.write("garbage")
        pipeline.record_gate(self.ref(), "pass", "CLEAN")
        self.assertEqual(self.ids(), ["acme/widgets#pr:6"])
        with open(store(pipeline.META_FILE) + ".damaged", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "garbage")

    def test_several_processes_lose_nothing(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "from foreman import grants, pipeline\n"
                "grants.STORE_DIR_OVERRIDE = sys.argv[2]\n"
                "grants.LOCK_SECONDS = 60\n"
                "for n in range(8):\n"
                "    pipeline.record_event(pipeline.Ref('acme/widgets', '', 'branch', branch='b%s-%d' % (sys.argv[3], n)), 'x')\n")
        running_now = [subprocess.Popen([sys.executable, "-c", code, PLUGIN_DIR, grants.store_dir(), str(p)]) for p in range(5)]
        self.assertEqual([p.wait() for p in running_now], [0] * 5)
        self.assertEqual(len(self.ids()), 40)

    def test_a_notice_is_sent_after_the_lock_is_left(self):
        held = []
        pipeline.NOTIFIER = lambda event: held.append(pipeline._lock.locked())
        self.ready(self.ref())
        self.assertEqual(held, [False])

    def test_only_the_history_is_dropped(self):
        with mock.patch.object(pipeline, "MAX_ITEMS", 2):
            for n in range(1, 5):
                self.tick()
                pipeline.record_gate(self.ref(number=n, branch="b%d" % n), "pass", "CLEAN")
            self.assertEqual(len(self.ids()), 4)  # each of them is under way
            pipeline._mutate(lambda data, meta: data["items"][1].update(github={"state": "CLOSED"}))
            self.assertEqual(self.ids(), ["acme/widgets#pr:%d" % n for n in (1, 3, 4)])

    def test_a_file_written_by_the_version_before_loads_and_its_rewrite_keeps_what_it_does_not_know(self):
        stages = [{"name": "gate", "status": "pass", "detail": "CLEAN", "at": "2026-12-01T00:00:00Z"},
                  {"name": "review", "status": "pass", "detail": "no findings", "model": "p/m", "at": "2026-12-01T00:00:00Z"},
                  {"name": "owner", "status": "pending", "detail": "", "at": "2026-12-01T00:00:00Z"},
                  {"name": "merge", "status": "pending", "detail": "", "at": "2026-12-01T00:00:00Z"}]
        old = {"id": "acme/widgets#pr:6", "repo": "acme/widgets", "root": self.root, "head": A, "stage": "awaiting_owner", "stages": stages,
               "target": {"kind": "pr", "number": 6, "branch": "feat/x", "title": "t", "url": None}, "bounces": 1, "max_bounces": 3,
               "updated": "2026-12-01T00:00:00Z", "events": [{"at": "2026-12-01T00:00:00Z", "text": "e"}]}
        with open(store(), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "items": [old]}, fh)
        self.assertEqual(pipeline.snapshot()["items"], [old])
        pipeline.record_evidence(self.ref(), A, "main", "pass", "CLEAN")
        pipeline.record_waiting(self.ref())
        with open(store(), encoding="utf-8") as fh:
            data = json.load(fh)
        for item in data["items"]:  # what that version does with a card it updates
            item["events"].append({"at": "2026-12-02T00:00:00Z", "text": "by the old one"})
        with open(store(), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "items": data["items"]}, fh)
        item = self.card()
        self.assertEqual((item["id"], item["evidence"]["head"], item["stage"]), ("acme/widgets#pr:6", A, "awaiting_owner"))
        pipeline.record_question_ended(self.ref())
        self.assertEqual(self.card()["stage"], "ready")

    def test_a_review_that_cannot_be_counted_is_not_asked_for(self):
        self.settings["auto_review"] = "finish"
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "x = 2\n")
        with open(store(), "w", encoding="utf-8") as fh:
            fh.write("garbage")
        self.assertIsNone(finish.step(self.root, "s", 0))
        llm = FakeLlm(parsed=answer())
        review._CTX = FakeCtx(llm)
        out = json.loads(finish.foreman_review_tool({"path": self.root}))
        self.assertEqual(llm.calls, [])
        self.assertIn("cannot count this review", out["next"])
        os.unlink(store())
        with mock.patch.object(pipeline, "_write", side_effect=OSError("disk full")):
            finish.foreman_review_tool({"path": self.root})
        self.assertEqual(llm.calls, [])
        finish.foreman_review_tool({"path": self.root})
        finish.foreman_review_tool({"path": self.root})  # the stored one: no call, and none counted
        self.assertEqual((len(llm.calls), pipeline.model_calls(pipeline.local_ref(self.root))), (1, 1))


if __name__ == "__main__":
    unittest.main()
