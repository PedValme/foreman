"""A command about two repositories: what a person answered in one says nothing about the other, and each one's change
on the line gets its own findings and its own status."""
import os
import re
import time
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector, gate, grants, pipeline

SKIP = "@pytest.mark." + "skip"
MARKED = "import pytest\n\n\n%s  # %s: flaky on CI\ndef test_x():\n    assert True\n" % (SKIP, detector.MARKER)
WHAT = "this commit"


class TwoRepositories(GitRepoCase):
    """The same marked skip staged in ``a`` and in ``b``."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.root, os.path.join(self.tmp, "second")
        self.git("config", "user.name", "Foreman Test")
        for root in (self.a, self.b):
            if root is self.b:
                self.git("clone", "-q", self.a, self.b)
                for key, value in (("user.name", "Foreman Test"), ("user.email", "test@example.invalid"),
                                   ("core.hooksPath", os.path.join(self.tmp, "no-hooks"))):
                    self.git("config", key, value, cwd=self.b)
            else:
                self.write("app.py", "x = 1\n")
                self.write("tests/test_x.py", "def test_x():\n    assert True\n")
                self.commit("base")
        for root in (self.a, self.b):
            self.git("checkout", "-q", "-b", "feature", cwd=root)  # on the base branch a clean pass is no change to follow
            self.stage(root, MARKED)

    def stage(self, root, text):
        with open(os.path.join(root, "tests", "test_x.py"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        self.git("add", "-A", cwd=root)

    def action(self, root, **more):
        return gate.Action("commit", root, ["-m", "x"], located=True, **more)

    def merged(self, *roots):
        """What ``gate_command`` puts together from one commit in each of ``roots``."""
        total = gate.Outcome()
        for root in roots:
            o = gate.evaluate(self.action(root))
            total.findings += o.findings
            total.repos += o.repos
        self.assertTrue(total.findings)
        return total

    def answer(self, allowed=(), denied=()):
        for root in (self.a, self.b):
            gate.split_marked(gate.evaluate(self.action(root)).findings, root)
        for roots, do in ((allowed, grants.grant), (denied, grants.deny)):
            for root in roots:
                [entry] = [e for e in grants.pending() if e["repo"] == root]
                self.assertTrue(do(entry["key"])[0])

    def stage_of(self, root):
        return pipeline.stage_of(pipeline.items_for(root=root)[0], "gate")

    def named(self, root):
        """How a message names ``root``, on Windows too: there the temporary folder has a short name and a long one."""
        return os.path.join(os.path.basename(self.tmp), os.path.basename(root))

    def orders(self):
        return (self.a, self.b), (self.b, self.a)

    def test_allowed_in_one_and_denied_in_the_other_is_refused_in_both_orders(self):
        self.answer(allowed=[self.a], denied=[self.b])
        for roots in self.orders():
            with self.subTest(first=os.path.basename(roots[0])):
                d = gate.directive(WHAT, self.merged(*roots))
                self.assertEqual((d or {}).get("action"), "block")
                self.assertIn("the user did not allow", d["message"])
                self.assertIn(self.named(self.b), d["message"])
                self.assertNotIn(self.named(self.a), d["message"])

    def test_allowed_in_one_still_waits_in_the_other(self):
        self.answer(allowed=[self.a])
        for roots in self.orders():
            d = gate.directive(WHAT, self.merged(*roots))
            self.assertEqual((d or {}).get("action"), "block")
            self.assertIn(self.named(self.b), d["message"])
            self.assertNotIn(self.named(self.a), d["message"])

    def test_allowed_in_both_passes(self):
        self.answer(allowed=[self.a, self.b])
        self.assertIsNone(gate.directive(WHAT, self.merged(self.a, self.b)))

    def test_both_are_shown_each_with_an_id_that_allow_takes(self):
        d = gate.directive(WHAT, self.merged(self.a, self.b))
        self.assertIn(self.named(self.a), d["message"])
        self.assertIn(self.named(self.b), d["message"])
        ids = re.findall(r"; id ([0-9a-f:]+)\)", d["message"])
        self.assertEqual(len(set(ids)), 2)
        self.assertTrue(all(grants.grant(i)[0] for i in ids))
        self.assertIsNone(gate.directive(WHAT, self.merged(self.a, self.b)))

    def test_a_denied_ones_id_is_taken_too(self):
        self.answer(denied=[self.a])
        d = gate.directive(WHAT, self.merged(self.a, self.b))
        for wanted in re.findall(r"id ([0-9a-f:]*[0-9a-f])[:)]", d["message"]):
            ok, entry = grants.grant(wanted)
            self.assertTrue(ok, entry)
        self.assertIsNone(gate.directive(WHAT, self.merged(self.a, self.b)))

    def test_one_repository_reads_as_ever(self):
        d = gate.directive(WHAT, self.merged(self.a))
        self.assertNotIn(self.named(self.a), d["message"])
        self.assertRegex(d["message"], r"; id [0-9a-f]{8}\)")

    def test_a_finding_of_no_known_repository_matches_no_answer(self):
        plain = detector.finding("test-skipped", "tests/test_x.py", 4, allowed=True, content=SKIP)
        grants.record_pending([plain], "")
        self.assertTrue(grants.grant(plain.short_id)[0])
        for repos in ([], [self.a], [self.a, self.b]):
            d = gate.directive(WHAT, gate.Outcome(findings=[plain], repos=repos))
            self.assertEqual((d or {}).get("action"), "block")

    def test_a_command_it_cannot_read_whole(self):
        self.answer(allowed=[self.a], denied=[self.b])
        for roots in self.orders():
            actions = [self.action(root, unread="Foreman cannot read it.") for root in roots]
            d = gate._unread(actions, actions, WHAT, time.monotonic() + 30)
            self.assertEqual(d["action"], "block")
            self.assertIn(self.named(self.b), d["message"])
            self.assertEqual((self.stage_of(self.a)["status"], self.stage_of(self.b)["status"]), ("pending", "fail"))
        self.answer(allowed=[])
        self.assertTrue(grants.grant([k for k in grants._load()["denied"]][0])[0])
        actions = [self.action(root, unread="Foreman cannot read it.") for root in (self.a, self.b)]
        self.assertEqual(gate._unread(actions, actions, WHAT, time.monotonic() + 30)["action"], "approve")

    def test_what_it_could_not_inspect_there_is_not_clean(self):
        self.answer(allowed=[self.a, self.b])
        piped = gate.Action("commit", self.b, ["-F", "-"], located=True)  # a message from a pipe: nobody reads it
        actions = [self.action(self.a, unread="Foreman cannot read it."), piped]
        self.assertEqual(gate._unread(actions, actions[:1], WHAT, time.monotonic() + 30)["action"], "approve")
        self.assertEqual(self.stage_of(self.b)["status"], "pending")
        self.assertIn("INCOMPLETE", self.stage_of(self.b)["detail"])

    def test_each_change_on_the_line_gets_its_own_status(self):
        self.answer(allowed=[self.a], denied=[self.b])
        for roots in self.orders():
            o = self.merged(*roots)
            gate._pipeline_gate(o, WHAT, gate.directive(WHAT, o), time.monotonic() + 30)
            self.assertEqual((self.stage_of(self.a)["status"], self.stage_of(self.a)["detail"]), ("pass", "CLEAN"))
            self.assertEqual((self.stage_of(self.b)["status"], self.stage_of(self.b)["detail"]),
                             ("fail", "1 blocker(s): test-skipped"))

    def test_what_one_could_not_read_is_not_the_others(self):
        self.answer(allowed=[self.a, self.b])
        o = self.merged(self.a, self.b)
        o.errors = ["x"]
        o.parts = [gate.Outcome(repos=o.repos[:1]), gate.Outcome(repos=o.repos[1:], errors=["x"])]
        gate._pipeline_gate(o, WHAT, gate.directive(WHAT, o), time.monotonic() + 30)
        self.assertEqual((self.stage_of(self.a)["status"], self.stage_of(self.b)["status"]), ("pass", "pending"))


if __name__ == "__main__":
    unittest.main()
