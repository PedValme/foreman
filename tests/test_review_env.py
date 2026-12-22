"""A review of the working tree does not send the values of a .env to the reviewer's provider."""
import unittest

from tests_support import GitRepoCase
from foreman import detector, review

VALUE = "zz-not-" + "real-9931xk"


class EnvValues(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("a.py", "x = 1\n")
        self.write("app/.env.local", "MODE=dev\nOLD=%s\n" % VALUE)
        self.commit("base")

    def sent(self):
        return review.worktree_diff(detector.Repo(self.root))[0]

    def test_one_nobody_committed(self):
        self.write(".env", "# %s\nexport DB_PASSWORD=%s\nKEY='a\n%s'\n" % (VALUE, VALUE, VALUE))
        self.write("a.py", "x = 2\n")
        out = self.sent()
        self.assertNotIn(VALUE, out)
        self.assertIn("+export DB_PASSWORD=<not sent>", out)
        self.assertIn("+x = 2", out)

    def test_one_that_is_tracked_or_staged(self):
        self.write("app/.env.local", "MODE=dev\nOLD=%s2\nNEW=1\n" % VALUE)
        self.write(".env", "A=%s\n" % VALUE)
        self.git("add", ".env")
        out = self.sent()
        self.assertNotIn(VALUE, out)
        self.assertIn("-OLD=<not sent>", out)
        self.assertIn("+NEW=<not sent>", out)

    def test_a_template_and_code_are_sent_whole(self):
        self.write(".env.example", "KEY=put-it-here\n")
        self.write("b.py", "KEY = 'x'\n")
        out = self.sent()
        self.assertIn("+KEY=put-it-here", out)
        self.assertIn("+KEY = 'x'", out)


if __name__ == "__main__":
    unittest.main()
