"""Names that git would read as a pattern, on UTF-16 files (test_utf16_bom.py has the rest)."""
import os
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
import test_utf16_bom as utf16  # the module, so that its tests do not run here too


@unittest.skipIf(os.name == "nt", "names Windows does not take")
class Names(GitRepoCase):
    put, staged, range, rules = (vars(utf16.Utf16Whole)[n] for n in ("put", "staged", "range", "rules"))

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.repo = utf16.detector.Repo(self.root)

    def test_names_that_git_would_read_as_a_pattern(self):
        for name in (":deploy.ps1", ":(x).ps1", "a[1].ps1", "*.ps1"):
            self.put(name, utf16.SECRET_LINE)
        self.assertEqual(len(self.rules(self.staged())), 4)
        self.commit("add")
        self.git("rm", "-q", "-r", "--", ".")
        self.write("app.py", "x = 1\n")
        self.commit("take out")
        self.assertEqual(len(self.rules(self.range("HEAD~2"))), 4)
