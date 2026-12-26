"""Statuses that must never read as clean (the gate's pipeline line, the end-of-turn scan, the review stage), grants
bound to one repository and one test, and the review's own failure paths. Fakes only: no model, no network."""
import json
import os
import time
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import board, detector, finish, gate, grants, pipeline, review
from test_pipeline import FakeCtx, FakeLlm, FinishBase, PipelineCase, answer, finding

SKIP = "@pytest.mark." + "skip"
SKIP_CALL = "self." + "skipTest"
MARK = "  # " + detector.MARKER + ": flaky on CI"


def gate_stage(root):
    return pipeline.stage_of(pipeline.items_for(root=root)[0], "gate")


class GateNotesAreNotClean(PipelineCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def test_an_approval_for_notes_only_waits_for_a_person(self):
        outcome = gate.Outcome(notes=["This push sends more than one branch."], repos=[self.root])
        result = gate.directive("this push", outcome)
        self.assertEqual(result["action"], "approve")
        gate._pipeline_gate(outcome, "this push", result, time.monotonic() + 30)
        s = gate_stage(self.root)
        self.assertEqual(s["status"], "pending")
        self.assertTrue(s["detail"].startswith("NEEDS YOUR OK"), s["detail"])

    def test_nothing_to_say_still_passes(self):
        self.git("checkout", "-q", "-b", "feature")  # on the base branch a clean pass is no change to follow
        outcome = gate.Outcome(repos=[self.root])
        gate._pipeline_gate(outcome, "this commit", gate.directive("this commit", outcome), time.monotonic() + 30)
        self.assertEqual((gate_stage(self.root)["status"], gate_stage(self.root)["detail"]), ("pass", "CLEAN"))


class MarkedAtTheEndOfATurn(FinishBase):
    def mark(self):
        return self.write("tests/test_calc.py", "from app.calc import add\n\n\n" + SKIP + MARK +
                          "\ndef test_add():\n    assert add(2, 2) == 4\n")

    def test_an_ungranted_marked_finding_is_pending_and_never_reviewed_as_clean(self):
        test = self.mark()
        d = gate.on_pre_verify(coding=True, attempt=0, changed_paths=[test], session_id="s1")
        self.assertIsNone(d)  # the agent cannot allow it; nothing to undo either
        s = gate_stage(self.root)
        self.assertEqual(s["status"], "pending")
        self.assertIn("NEEDS YOUR OK", s["detail"])
        waiting = grants.pending()
        self.assertEqual([e["rule"] for e in waiting], ["test-skipped"])
        ok, _entry = grants.grant(waiting[0]["id"])
        self.assertTrue(ok)
        d = gate.on_pre_verify(coding=True, attempt=0, changed_paths=[test], session_id="s2")
        self.assertEqual(d["action"], "continue")  # granted: the review loop runs as for a clean change
        self.assertIn("Call the `foreman_review` tool now", d["message"])
        self.assertEqual(gate_stage(self.root)["status"], "pass")


class IncompleteNeverReady(FinishBase):
    def test_a_review_with_an_incomplete_gate_is_not_a_pass(self):
        for word in ("INCOMPLETE", "NEEDS YOUR OK"):
            rec = {"verdict": "PASS WITH NOTES", "findings": [], "cache_key": "k",
                   "deterministic": {"blocked": False, "verdict": word}}
            self.assertEqual(pipeline.review_status(rec)[0], "pending", word)

    def test_a_pending_gate_is_never_promoted_to_ready(self):
        ref = pipeline.local_ref(self.root)
        pipeline.record_gate(ref, "pending", "INCOMPLETE: could not read the SARIF report")
        pipeline.record_review(ref, {"verdict": "PASS", "findings": [], "cache_key": "k",
                                     "deterministic": {"blocked": False, "verdict": "CLEAN"}})
        item = pipeline.items_for(root=self.root)[0]
        self.assertNotEqual(item["stage"], "ready")
        self.assertEqual(self.sent, [])

    def test_an_unreadable_report_is_reviewed_but_never_ready(self):
        self.write(".foreman.json", '{"sarif": "reports/scan.sarif"}\n')
        self.commit("config")
        self.path = self.write("app/calc.py", "def add(a, b):\n    return a + b + 1\n")
        self.verify(0)
        self.tool(FakeLlm(parsed=answer()))
        self.assertIsNone(self.verify(1))
        item = pipeline.items_for(root=self.root)[0]
        self.assertTrue(gate_stage(self.root)["detail"].startswith("INCOMPLETE"), gate_stage(self.root))
        self.assertNotEqual(item["stage"], "ready")
        self.assertEqual([e["kind"] for e in self.sent], [])


class GrantsAreScoped(GitRepoCase):
    def marked(self, rel="tests/test_a.py"):
        return detector.finding("test-skipped", rel, 3, allowed=True, content=SKIP + MARK, following="def test_a():")

    def test_a_grant_covers_its_own_repository_only(self):
        other = os.path.join(self.tmp, "other")
        f = self.marked()
        grants.record_pending([f], self.root)
        ok, _ = grants.grant(f.short_id)
        self.assertTrue(ok)
        self.assertTrue(grants.is_granted(f.fingerprint, self.root))
        self.assertTrue(grants.is_granted(f.fingerprint, self.root + os.sep))  # the same root, spelled otherwise
        self.assertFalse(grants.is_granted(f.fingerprint, other))
        self.assertFalse(grants.is_granted(f.fingerprint, ""))

    def test_the_same_finding_waiting_in_two_repositories_is_granted_one_at_a_time(self):
        other = os.path.join(self.tmp, "other")
        f = self.marked()
        grants.record_pending([f], self.root)
        grants.record_pending([f], other)
        ok, why = grants.grant(f.short_id)
        self.assertFalse(ok)
        ids = [e["id"] for e in grants.pending()]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        self.assertIn(ids[0], why)
        ok, entry = grants.grant(ids[1])
        self.assertTrue(ok)
        self.assertEqual(sum(grants.is_granted(f.fingerprint, r) for r in (self.root, other)), 1)

    def test_a_grant_stored_without_a_repository_no_longer_matches(self):
        f = self.marked()
        os.makedirs(grants.store_dir(), exist_ok=True)
        with open(grants.store_path(), "w", encoding="utf-8") as fh:
            json.dump({"pending": {}, "granted": {f.fingerprint: {"expires": time.time() + 3600}}}, fh)
        self.assertFalse(grants.is_granted(f.fingerprint, self.root))


BODY = "".join("    value_%d = %d\n" % (i, i) for i in range(12))


class InlineSkipIsBoundToItsTest(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.text = ("import unittest\n\n\nclass T(unittest.TestCase):\n"
                     "    def test_a(self):\n" + BODY.replace("    ", "        ") + "        assert True\n\n"
                     "    def test_b(self):\n" + BODY.replace("    ", "        ") + "        assert True\n")
        self.write("tests/test_t.py", self.text)
        self.commit("base")

    def skipped(self, names):
        lines = self.text.splitlines()
        for name in names:
            at = next(i for i, l in enumerate(lines) if "def %s(" % name in l)
            end = next(i for i in range(at + 1, len(lines)) if lines[i].strip() == "assert True")
            lines.insert(end, "        %s('later')%s" % (SKIP_CALL, MARK))
        return "\n".join(lines) + "\n"

    def fingerprints(self):
        report = detector.scan_worktree(gate.Repo(self.root))
        return {f.file + ":" + str(f.line): f.fingerprint for f in report.findings if f.rule == "test-skipped"}

    def test_the_same_skip_call_in_two_tests_has_two_identities(self):
        self.write("tests/test_t.py", self.skipped(("test_a", "test_b")))
        prints = self.fingerprints()
        self.assertEqual(len(prints), 2)
        self.assertEqual(len(set(prints.values())), 2, prints)

    def test_a_grant_for_one_test_does_not_cover_the_other(self):
        self.write("tests/test_t.py", self.skipped(("test_a",)))
        granted = list(self.fingerprints().values())
        grants.record_pending([detector.Finding("test-skipped", "tests/test_t.py", 1, "m", "f", allowed=True,
                                                fingerprint=granted[0])], self.root)
        self.assertTrue(grants.grant(granted[0][:8])[0])
        self.write("tests/test_t.py", self.skipped(("test_b",)))
        self.assertNotEqual(list(self.fingerprints().values()), granted)

    def test_a_write_and_the_commit_give_the_same_identity(self):
        path = os.path.join(self.root, "tests", "test_t.py")
        new = self.skipped(("test_b",))
        d = gate.on_pre_tool_call(tool_name="write_file", args={"path": path, "content": new}, task_id="t1")
        self.assertEqual(d["action"], "block")
        waiting = grants.pending()
        self.assertEqual(len(waiting), 1)
        self.write("tests/test_t.py", new)
        self.assertEqual(list(self.fingerprints().values())[0][:8], waiting[0]["id"][:8])

    def test_a_patch_with_little_context_names_the_test_from_the_file(self):
        # the patch's context does not reach `def test_b`: the file says which test the call is in
        head, _, tail = self.text.rpartition("value_11 = 11")
        self.text = head + "value_11 = 99" + tail  # test_b's last lines differ from test_a's
        self.write("tests/test_t.py", self.text)
        self.commit("test_b differs")
        path = os.path.join(self.root, "tests", "test_t.py")
        call = "        %s('later')%s" % (SKIP_CALL, MARK)
        patch = ("*** Begin Patch\n*** Update File: %s\n@@\n         value_11 = 99\n+%s\n         assert True\n"
                 "*** End Patch\n" % (path, call))
        d = gate.on_pre_tool_call(tool_name="patch", args={"mode": "patch", "patch": patch}, task_id="t1")
        self.assertEqual(d["action"], "block")
        waiting = grants.pending()
        self.assertEqual(len(waiting), 1)
        self.write("tests/test_t.py", self.skipped(("test_b",)))
        self.assertEqual(list(self.fingerprints().values())[0][:8], waiting[0]["id"][:8])


class AWriteAcrossRepositories(GitRepoCase):
    def test_each_finding_waits_in_its_own_repository(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        files = [os.path.join(self.root, "tests", "test_one.py"), os.path.join(other, "tests", "test_two.py")]
        patch = "*** Begin Patch\n"
        for n, path in enumerate(files):
            patch += "*** Add File: %s\n+%s%s\n+def test_%d():\n+    assert True\n" % (path, SKIP, MARK, n)
        patch += "*** End Patch\n"
        d = gate.on_pre_tool_call(tool_name="patch", args={"mode": "patch", "patch": patch}, task_id="t1")
        self.assertEqual(d["action"], "block")
        where = {e["location"].split("/")[-1]: e["repo"] for e in grants.pending()}
        tag = grants.repo_tag
        self.assertEqual(tag(where["test_one.py"]), tag(self.root))
        self.assertEqual(tag(where["test_two.py"]), tag(other))
        self.assertNotEqual(tag(self.root), tag(other))


class GrantsAcrossWorktrees(GitRepoCase):
    def test_a_worktree_shares_its_clone_s_grants_and_another_clone_does_not(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        tree = os.path.join(self.tmp, "tree")
        self.git("worktree", "add", "-q", "-b", "other", tree)
        clone = os.path.join(self.tmp, "clone")
        self.git("clone", "-q", self.root, clone, cwd=self.tmp)
        f = detector.finding("test-skipped", "tests/test_a.py", 3, allowed=True, content=SKIP + MARK,
                             following="def test_a():")
        grants.record_pending([f], self.root)
        self.assertTrue(grants.grant(f.short_id)[0])
        self.assertTrue(grants.is_granted(f.fingerprint, tree))
        self.assertFalse(grants.is_granted(f.fingerprint, clone))
        self.assertGreaterEqual(len(grants.repo_tag(self.root)), 16)


class ReviewFailures(PipelineCase):
    def setUp(self):
        super().setUp()
        self.write("app/calc.py", "def add(a, b):\n    return a + b\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", "feature")
        self.write("app/calc.py", "def add(a, b):\n    return a + b + 1\n")

    def test_no_answer_and_no_error_could_not_run(self):
        llm = FakeLlm()
        llm.complete_structured = lambda **kw: None
        r = review.run_review("", ctx=FakeCtx(llm), where=self.root)
        self.assertEqual(r["verdict"], "COULD NOT RUN")
        self.assertTrue(r["error"])

    def test_an_infinite_line_is_no_line(self):
        llm = FakeLlm(parsed=answer([finding("HIGH", "app/calc.py", "return a + b + 1", line=float("inf"))],
                                    "CONCERNS"))
        r = review.run_review("", ctx=FakeCtx(llm), where=self.root)
        self.assertEqual([f["line"] for f in r["findings"]], [0])

    def test_a_dated_reviewer_id_is_the_author_s_model(self):
        cfg = {"model": {"provider": "mainprov", "default": "claude-sonnet-4-5"}}
        ctx = FakeCtx(FakeLlm(parsed=answer()))
        with mock.patch.object(review, "hermes_config", return_value=cfg), \
                mock.patch.object(review, "choose_model",
                                  return_value=review.Choice(None, "claude-sonnet-4-5-20250929", "setting")):
            r = review.run_review("", ctx=ctx, where=self.root)
        self.assertIs(r["model"]["same_as_author"], True)


class CachedReviewOnAPullRequest(PipelineCase):
    def setUp(self):
        super().setUp()
        self.write("app/calc.py", "def add(a, b):\n    return a + b\n")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "feature")
        self.write("app/calc.py", "def add(a, b):\n    return a + b + 1\n")
        self.commit("change")
        self.head = self.git("rev-parse", "HEAD").strip()

    def test_a_reused_review_is_saved_under_the_pull_request(self):
        llm = FakeLlm(parsed=answer([finding("HIGH", "app/calc.py", "return a + b + 1", "Off by one", 2)], "BLOCK"))
        ctx = FakeCtx(llm)
        first = review.run_review("", ctx=ctx, where=self.root)
        self.assertEqual(first["target"]["kind"], "worktree")
        v = {"number": 7, "name": "acme/widgets", "head_oid": self.head, "head": "feature", "base": "main",
             "how": "local", "merge_base": self.base, "verdict": "CLEAN", "blockers": [], "marked": [],
             "errors": []}
        again = review.run_review("7", ctx=ctx, where=self.root, pr_view=v)
        self.assertEqual((again["cached"], len(llm.calls)), (True, 1))
        self.assertTrue(board.saved_review("acme/widgets", 7, self.head))
        saved = review.load("acme/widgets", "pr", "7", head=self.head)
        self.assertEqual((saved["slug"], saved["target"]["kind"]), ("acme/widgets", "pr"))


if __name__ == "__main__":
    unittest.main()
