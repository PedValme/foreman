"""What changes while a look at GitHub is on its way, and what is not known when it is over (``foreman/reconcile.py``)."""
import os
import unittest
from unittest import mock

from test_reconcile import SHOP, LookCase, pull
from foreman import board, detector, grants, inbox, pipeline, reconcile


class Races(LookCase):
    def test_a_server_that_answered_before_is_told_when_its_login_ends(self):
        self.git("remote", "set-url", "origin", "https://ghe.test/%s.git" % SHOP)
        self.look()
        self.assertTrue(self.box()["certain"])
        self.hub.fail = board.GhError("gh has no login for ghe.test", True)
        self.later()
        self.look()
        self.assertEqual((self.box()["total"], self.box()["certain"]), (0, False))

    def test_a_branch_recorded_again_meanwhile_is_not_given_up(self):
        card = self.card("feat/x", root=os.path.join(self.tmp, "removed"), head="a" * 40)
        real = reconcile._inspect

        def meanwhile(*args):
            def again(data, meta):
                next(i for i in data["items"] if i["id"] == card).update(root=self.root, head="b" * 40)
            pipeline._mutate(again)
            return real(*args)
        with mock.patch.object(reconcile, "_gone", return_value=True), mock.patch.object(reconcile, "_inspect", meanwhile):
            self.look()
        self.assertNotEqual(self.view(card)[0], inbox.HISTORY)
        self.later()
        with mock.patch.object(reconcile, "_gone", return_value=True):
            self.look()
        self.assertEqual(self.view(card), (inbox.HISTORY, "gone"))

    def scanned(self, before, after):
        """A pull request with a marked skip: ``before`` answers it before the scan, ``after`` between the scan and its writing."""
        skipped = "import pytest\n" + "@pytest.mark." + "skip  # " + detector.MARKER + "\ndef test_x(): assert True\n"
        head = self.branch(text=skipped, path="tests/test_x.py")
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base)]
        found = detector.scan_range(detector.Repo(self.root), self.base, head, scope="pull request", base_label="main").findings
        grants.record_pending([f for f in found if f.allowed], self.root)
        short = next(iter(grants.pending()))["id"]
        real = reconcile._inspect

        def meanwhile(*args):
            out = real(*args)
            after(short)
            pipeline.event_in_repo(self.root, "The person answered")
            return out
        before(short)
        with mock.patch.object(reconcile, "_inspect", meanwhile):
            self.look()
        return self.cards()[self.pr(1)]

    def test_an_exception_taken_back_meanwhile_leaves_nothing_ready(self):
        card = self.scanned(lambda i: grants.grant(i, self.root), lambda i: grants.deny(i, self.root))
        self.assertNotIn("evidence", card)

    def test_and_one_allowed_meanwhile_is_read_again(self):
        card = self.scanned(lambda i: None, lambda i: grants.grant(i, self.root))
        self.assertNotIn("evidence", card)

    def test_without_the_file_of_what_github_said_a_zero_is_not_certain(self):
        self.look()
        self.assertTrue(self.box()["certain"])
        with open(os.path.join(grants.store_dir(), pipeline.META_FILE), "w", encoding="utf-8") as fh:
            fh.write("{")
        self.assertEqual((self.box()["total"], self.box()["certain"]), (0, False))

    def test_a_draft_that_becomes_ready_is_news(self):
        head = self.branch()
        self.hub.repos[SHOP] = [pull(1, head=head, base_oid=self.base, draft=True)]
        self.look()
        self.hub.repos[SHOP][0]["isDraft"] = False
        self.later()
        self.look()
        self.assertEqual((self.box()["total"], self.box()["news"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
