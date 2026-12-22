"""Past the number of untracked files Foreman reads, the verdict says that it did not read them all."""
import os
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import commands, detector
from test_gate import terminal

TOKEN = "K = '" + "gh" + "p_" + "aB3dE5fG7h" * 3 + "Zx9Kq2'\n"


class PastTheLimit(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")
        patch = mock.patch.object(detector, "_MAX_UNTRACKED_FILES", 3)
        patch.start()
        self.addCleanup(patch.stop)
        for name in "abc":
            self.write(name + ".txt", "words\n")

    def test_at_the_limit_nothing_changes(self):
        self.assertIsNone(terminal("git add c.txt && git commit -m x", self.root))
        self.assertEqual(commands.verdict(self.root)["verdict"], "CLEAN")

    def test_one_more_is_not_clean(self):
        self.write("z_last.py", TOKEN)
        for command in ("git add -A && git commit -m x", "git add z_*.py && git commit -m x", 'git add "$F" && git commit -m x',
                        "git add app.py && git add . -N && git commit -m x", "git add Not_There.py && git commit -m x",
                        "echo z_last.py | xargs git add app.py && git commit -m x"):
            d = terminal(command, self.root)
            self.assertEqual(d["action"], "approve", command)
            self.assertIn("there are 4 untracked files and only the first 3 were read", d["message"])
        self.assertEqual(commands.verdict(self.root)["verdict"], "INCOMPLETE")

    def test_the_files_the_add_names_are_read_first(self):
        self.write("z_last.py", TOKEN)
        self.write("sub/z_deep.py", TOKEN)
        for command in ("git add z_last.py && git commit -m x", "git add app.py ./z_last.py && git commit -m x",
                        "git add app.py && git add -- z_last.py && git commit -m x", "cd sub && git add z_deep.py && git commit -m x",
                        "git -C sub add z_deep.py && git commit -m x", "git add sub && git commit -m x",
                        "git add '%s/z_last.py' && git commit -m x" % self.root):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("[secret]", d["message"], command)
        d = terminal("git add 'sub\\z_deep.py' && git commit -m x", self.root)  # a folder and a file on Windows only
        self.assertEqual(d["action"], "block" if os.name == "nt" else "approve")
        self.write("app.py", "x = 2\n")
        for command in ("git add app.py && git commit -m x", "git add -u && git commit -m x", "git add a.txt app.py && git commit -m x"):
            self.assertIsNone(terminal(command, self.root), command)

    def test_what_is_staged_is_read_whole(self):
        self.write("d.txt", "words\n")
        self.write("y_clean.py", "x = 2\n")
        self.git("add", "y_clean.py")
        self.assertIsNone(terminal("git commit -m x", self.root))
        self.write("z_last.py", TOKEN)
        self.git("add", "z_last.py")
        d = terminal("git commit -m x", self.root)
        self.assertEqual(d["action"], "block")
        self.assertIn("[secret] z_last.py", d["message"])

    def test_a_blocker_that_was_read_still_refuses(self):
        self.write("a.txt", TOKEN)
        self.write("d.txt", "words\n")
        self.assertEqual(terminal("git add -A && git commit -m x", self.root)["action"], "block")


if __name__ == "__main__":
    unittest.main()
