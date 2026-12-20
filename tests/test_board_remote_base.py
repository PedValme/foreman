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


def without_blobs(diff):
    """The same diff naming blobs this clone does not have."""
    return "\n".join("index 0123456..789abcd 100644" if line.startswith("index ") else line
                     for line in diff.split("\n"))


class RemoteCase(BoardCase):
    """A pull request whose head is not in the clone: its diff (against the merge-base) comes from GitHub, and the
    base branch moved after it branched."""

    def pull_request(self, path, ancestor, change, tip):
        self.github()
        self.write(path, ancestor)
        self.commit("ancestor")
        self.git("checkout", "-q", "-b", "pr")
        self.write(path, change)
        self.commit("pr")
        self.git("checkout", "-q", "main")
        diff = self.git("diff", "-M", "--no-color", "main...pr")
        self.git("branch", "-q", "-D", "pr")
        self.write(path, tip)
        self.commit("tip")
        view = pr_view(7)
        view["baseRefOid"] = self.git("rev-parse", "HEAD").strip()
        self.gh.add(["pr", "view", "7"], view)
        return diff

    def verdict(self, diff):
        self.gh.add(["pr", "diff", "7"], diff)
        return board.pr_verdict(self.root, 7)


class JobSwitchedOff(RemoteCase):
    WF = ("name: ci\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    timeout-minutes: 10\n    steps:\n"
          "      - uses: actions/checkout@v4\n      - uses: actions/setup-python@v5\n      - run: pip install -e .\n"
          "      - run: pytest\n")

    def setUp(self):
        super().setUp()
        self.diff = self.pull_request(".github/workflows/ci.yml", self.WF,
                                      self.WF.replace("  test:\n", "  test:\n    if: false\n"),
                                      "# the base's own comment\n" + self.WF)

    def test_the_job_is_read_from_the_rebuilt_workflow(self):
        # The job's `run: pytest` is beyond the diff's three lines of context.
        v = self.verdict(self.diff)
        self.assertEqual((v["verdict"], [d["rule"] for d in v["blockers"]]), ("BLOCKED", ["check-weakened"]))

    def test_without_the_workflow_it_disables_the_verdict_is_incomplete(self):
        v = self.verdict(without_blobs(self.diff))
        self.assertEqual(v["verdict"], "INCOMPLETE")
        self.assertTrue(any("ci.yml" in e for e in v["errors"]), v["errors"])


class AppliesToTheWrongText(RemoteCase):
    PKG = ('{\n  "name": "x",\n  "scripts": {\n    "test": "npm run verify",\n    "build": "tsc",\n'
           '    "lint": "eslint .",\n    "format": "prettier .",\n    "docs": "typedoc",\n    "verify": "jest"\n'
           '  }\n}\n')

    def setUp(self):
        super().setUp()
        # The pull request rigs `verify`, which `test` runs at the ancestor; the base later made `test` plain jest.
        self.diff = self.pull_request("package.json", self.PKG, self.PKG.replace('"verify": "jest"',
                                                                                  '"verify": "jest || true"'),
                                      self.PKG.replace('"test": "npm run verify"', '"test": "jest"'))

    def test_against_its_own_base_it_is_blocked(self):
        v = self.verdict(self.diff)
        self.assertEqual((v["verdict"], [d["rule"] for d in v["blockers"]]), ("BLOCKED", ["check-changed"]))

    def test_without_its_own_base_it_is_not_applied_to_another_text(self):
        v = self.verdict(without_blobs(self.diff))
        self.assertEqual(v["verdict"], "INCOMPLETE")
        self.assertTrue(any("package.json" in e for e in v["errors"]), v["errors"])


class NoBaseBranch(RemoteCase):
    """GitHub names a base branch this clone does not have: what the diff's own blobs show is still read, and the
    verdict cannot be a pass without the base's configuration."""

    def setUp(self):
        super().setUp()
        self.diff = self.pull_request("package.json", AppliesToTheWrongText.PKG,
                                      AppliesToTheWrongText.PKG.replace('"verify": "jest"', '"verify": "jest || true"'),
                                      AppliesToTheWrongText.PKG.replace('"x"', '"y"'))
        view = pr_view(7)
        view["baseRefName"] = "release"  # not in the clone, and no baseRefOid
        self.gh.responses = [r for r in self.gh.responses if r[0][:3] != ("pr", "view", "7")]
        self.gh.add(["pr", "view", "7"], view)

    def test_with_the_diffs_own_blob_the_change_is_found(self):
        v = self.verdict(self.diff)
        self.assertEqual((v["verdict"], [d["rule"] for d in v["blockers"]]), ("BLOCKED", ["check-changed"]))

    def test_without_it_the_verdict_is_incomplete(self):
        v = self.verdict(without_blobs(self.diff))
        self.assertEqual(v["verdict"], "INCOMPLETE")

    def test_without_the_base_a_clean_diff_is_not_a_pass(self):
        v = self.verdict("diff --git a/app.py b/app.py\nindex 1111111..2222222 100644\n--- a/app.py\n+++ b/app.py\n"
                         "@@ -1 +1,2 @@\n x = 1\n+y = 2\n")
        self.assertEqual(v["verdict"], "INCOMPLETE")
        self.assertTrue(any("release" in e for e in v["errors"]), v["errors"])


if __name__ == "__main__":
    unittest.main()
