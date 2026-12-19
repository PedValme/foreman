"""A pull request's verdict from GitHub's diff when its base branch moved on: the diff is against the merge-base, so
it is applied to that base's own file (named on the diff's `index` line), and when the clone lacks it the verdict is
INCOMPLETE, never a pass."""
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path  # noqa: F401
from foreman import board
from test_board import BoardCase, pr_view

PKG = '{\n  "name": "x",\n  "version": "1.0.0",\n  "scripts": {\n    "test": "jest"\n  }\n}\n'


class MovedBase(BoardCase):
    def setUp(self):
        super().setUp()
        self.github()
        self.write("package.json", PKG)
        self.commit("package")
        self.git("checkout", "-q", "-b", "pr")
        self.write("package.json", PKG.replace('"jest"', '"jest || true"'))
        self.commit("green")
        self.git("checkout", "-q", "main")
        self.diff = self.git("diff", "-M", "--no-color", "main...pr")  # GitHub's: against the merge-base
        self.git("branch", "-q", "-D", "pr")  # the head is not in the clone: the verdict is read from the diff
        self.write("package.json", PKG.replace('"1.0.0",\n', '"1.0.0",\n  "description": "shop",\n'))
        self.commit("describe")
        view = pr_view(7)
        view["baseRefOid"] = self.git("rev-parse", "HEAD").strip()
        self.gh.add(["pr", "view", "7"], view)

    def test_the_diff_is_read_against_its_own_base(self):
        self.gh.add(["pr", "diff", "7"], self.diff)
        v = board.pr_verdict(self.root, 7)
        self.assertEqual(v["how"], "remote")
        self.assertEqual((v["verdict"], [d["rule"] for d in v["blockers"]]), ("BLOCKED", ["check-changed"]))

    def test_without_that_base_the_verdict_is_incomplete(self):
        unknown = "\n".join("index 0123456..789abcd 100644" if line.startswith("index ") else line
                            for line in self.diff.split("\n"))
        self.gh.add(["pr", "diff", "7"], unknown)
        v = board.pr_verdict(self.root, 7)
        self.assertEqual(v["verdict"], "INCOMPLETE")
        self.assertTrue(any("package.json" in e and "does not apply" in e for e in v["errors"]), v["errors"])


if __name__ == "__main__":
    unittest.main()
