"""What the detector reads of files only a POSIX file system makes: links, FIFOs and names git quotes (a quote, a
backslash or a tab in a name). An untracked link is read as git would store it, its own text, never through to its
target; a SARIF report must be a regular file inside the repository."""
import json
import os
import threading
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector

SKIP = "@pytest.mark." + "skip"
GHP = "gh" + "p_"
POSIX = os.name == "posix" and hasattr(os, "mkfifo")
SARIF = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "scanner"}}, "results": []}]}


def scan(root):
    """scan_worktree in a thread, so a read that blocks fails the test instead of hanging it."""
    out = {}
    worker = threading.Thread(target=lambda: out.update(report=detector.scan_worktree(detector.Repo(root))),
                              daemon=True)
    worker.start()
    worker.join(30)
    if "report" not in out:
        raise AssertionError("the scan did not return: a read blocked")
    return out["report"]


@unittest.skipIf(not POSIX, "links, FIFOs and these names need a POSIX file system")  # fabrica:permitido: platform-only test, Windows cannot create these files
class Links(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def test_an_untracked_link_is_read_as_its_own_text(self):
        outside = os.path.join(self.tmp, "outside.py")
        with open(outside, "w") as fh:
            fh.write("K = '" + GHP + "a" * 36 + "'\n")
        os.symlink(outside, os.path.join(self.root, "linked.py"))
        self.assertEqual(scan(self.root).findings, [])  # the target outside is not read, nor published
        os.symlink(GHP + "b" * 36, os.path.join(self.root, "named.txt"))  # what git would store: the link's text
        self.assertEqual([(f.rule, f.file) for f in scan(self.root).findings], [("secret", "named.txt")])

    def test_an_untracked_fifo_is_not_opened(self):
        os.mkfifo(os.path.join(self.root, "pipe.py"))
        self.assertEqual(scan(self.root).findings, [])


@unittest.skipIf(not POSIX, "links, FIFOs and these names need a POSIX file system")  # fabrica:permitido: platform-only test, Windows cannot create these files
class Reports(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write(".foreman.json", json.dumps({"sarif": "reports/scan.sarif"}))
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.write("app.py", "x = 2\n")
        os.makedirs(os.path.join(self.root, "reports"))
        self.report = os.path.join(self.root, "reports", "scan.sarif")

    def test_a_report_linked_out_of_the_repository_is_an_error(self):
        outside = os.path.join(self.tmp, "scan.sarif")
        with open(outside, "w") as fh:
            json.dump(SARIF, fh)
        os.symlink(outside, self.report)
        errors = scan(self.root).errors
        self.assertEqual(len(errors), 1)
        self.assertIn("leaves the repository", errors[0])

    def test_a_report_linked_inside_the_repository_is_read(self):
        self.write("build/scan.sarif", json.dumps(SARIF))
        os.symlink(os.path.join(self.root, "build", "scan.sarif"), self.report)
        self.assertEqual(scan(self.root).errors, [])

    def test_a_fifo_is_an_error_not_a_hang(self):
        os.mkfifo(self.report)
        errors = scan(self.root).errors
        self.assertEqual(len(errors), 1)
        self.assertIn("not a regular file", errors[0])
        given = os.path.join(self.tmp, "given.sarif")
        os.mkfifo(given)
        out = {}
        worker = threading.Thread(target=lambda: out.update(r=detector.sarif_findings(
            detector.Repo(self.root), "HEAD", explicit=[given])), daemon=True)
        worker.start()
        worker.join(30)
        self.assertIn("r", out, "reading a FIFO given on the command line blocked")
        self.assertTrue(any("not a regular file" in e for e in out["r"][2]), out["r"][2])


@unittest.skipIf(not POSIX, "links, FIFOs and these names need a POSIX file system")  # fabrica:permitido: platform-only test, Windows cannot create these files
class QuotedNames(GitRepoCase):
    def test_a_file_shown_as_binary_under_a_quoted_name_is_read(self):
        # git quotes a name with a quote in it, also with core.quotePath off: the entry was dropped unread.
        name = 'tests/test_"cart".py'
        self.write(name, "def test_a():\n    assert True\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write(name, "x = '\0'\n" + SKIP + "\ndef test_a():\n    assert True\n")  # a NUL: git shows it as binary
        self.assertIn("Binary files", self.git("diff"))
        self.assertEqual([(f.rule, f.file) for f in scan(self.root).blockers], [("test-skipped", name)])
        self.commit("off")
        report = detector.scan_range(detector.Repo(self.root), base)
        self.assertEqual([(f.rule, f.file) for f in report.blockers], [("test-skipped", name)])


if __name__ == "__main__":
    unittest.main()
