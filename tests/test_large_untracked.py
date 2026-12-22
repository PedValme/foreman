"""An untracked file too large to read at every turn: read when `git add` names it, and never called clean unread."""
import os
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import commands, detector, review
from test_gate import terminal

TOKEN = "K = '" + "gh" + "p_" + "aB3dE5fG7h" * 3 + "Zx9Kq2'\n"
FILLER = "# a line of data\n" * 40000  # about 660 KB


class LargeUntracked(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def says(self, command):
        d = terminal(command, self.root) or {}
        return d.get("action", "pass"), d.get("message", "")

    def test_a_file_the_add_names_is_read_whole(self):
        self.write("data.py", FILLER + TOKEN)
        action, message = self.says("git add data.py && git commit -m x")
        self.assertEqual(action, "block")
        self.assertIn("[secret] data.py", message)
        self.write("data.py", FILLER)
        self.assertEqual(self.says("git add data.py && git commit -m x")[0], "pass")

    def test_a_folder_and_one_long_line(self):
        self.write("sub/data.json", '{"id": 1},' * 70000 + TOKEN)
        self.assertEqual(self.says("git add sub && git commit -m x")[0], "block")

    def test_one_that_was_not_read_is_not_clean(self):
        self.write("data.py", FILLER + TOKEN)
        for command in ("git add -A && git commit -m x", "git add *.py && git commit -m x"):
            self.assertEqual(self.says(command)[0], "block", command)  # it fits in what one scan reads
        with mock.patch.object(detector, "_MAX_LARGE_BYTES", 600 * 1024):
            for command in ("git add -A && git commit -m x", "git add *.py && git commit -m x"):
                action, message = self.says(command)
                self.assertEqual(action, "approve", command)
                self.assertIn("too large to read here (alone or together): data.py", message)
            self.assertEqual(commands.verdict(self.root)["verdict"], "INCOMPLETE")

    def test_several_large_files_do_not_hide_a_small_one(self):
        # found in the review: they used up the time, and the secret beside them became a question
        for name in "bcd":
            self.write("n/%s.txt" % name, FILLER)
        self.write("n/z.py", TOKEN)
        with mock.patch.object(detector, "_MAX_ADDED_BYTES", 1024 * 1024):
            action, message = self.says("git add n && git commit -m x")
            self.assertEqual(action, "block")
            self.assertIn("[secret] n/z.py", message)
            os.remove(os.path.join(self.root, "n", "z.py"))
            action, message = self.says("git add n && git commit -m x")
            self.assertEqual(action, "approve")
            self.assertIn("n/c.txt, n/d.txt", message)
            self.assertNotIn("n/b.txt", message)

    def test_one_the_commit_leaves_out_does_not_count(self):
        self.write("big.log", FILLER)
        self.write("app.py", "x = 2\n")
        for command in ("git add app.py && git commit -m x", "git add -u && git commit -m x", "git commit -am x"):
            self.assertEqual(self.says(command)[0], "pass", command)

    def test_a_large_binary_is_left_out_as_before(self):
        with open(os.path.join(self.root, "model.dat"), "wb") as fh:
            fh.write(b"\0\1" * 400000)
        self.assertEqual(self.says("git add -A && git commit -m x")[0], "pass")
        self.assertEqual(commands.verdict(self.root)["verdict"], "CLEAN")

    def test_past_the_limit_of_a_named_file_a_person_is_asked(self):
        self.write("data.py", FILLER + TOKEN)
        with mock.patch.object(detector, "_MAX_ADDED_BYTES", 600 * 1024):
            self.assertEqual(self.says("git add data.py && git commit -m x")[0], "approve")

    def test_the_review_still_says_what_it_left_out(self):
        self.write("data.py", FILLER)
        _diff, _label, omitted = review.worktree_diff(detector.Repo(self.root))
        self.assertIn("data.py", omitted)


if __name__ == "__main__":
    unittest.main()
