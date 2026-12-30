"""A UTF-16 BOM text file is read for secrets; a real binary is not (issue #188)."""
import os
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector
from test_gate import terminal

# A made-up token in a known format (ghp_ + 36 chars), as the issue describes.
TOKEN = "ghp_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5"
SECRET_LINE = "token = '" + TOKEN + "'\n"


def write_utf16(path, text, bom=b"\xff\xfe"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(text.encode("utf-16"))  # writes BOM + UTF-16 LE content


def write_utf16_be(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\xfe\xff" + text.encode("utf-16-be"))


class Utf16BomSecrets(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def says(self, command):
        d = terminal(command, self.root) or {}
        return d.get("action", "pass"), d.get("message", "")

    def test_untracked_utf16_bom_with_secret_is_refused(self):
        write_utf16(os.path.join(self.root, "deploy.ps1"), SECRET_LINE)
        action, message = self.says("git add deploy.ps1 && git commit -m x")
        self.assertEqual(action, "block")
        self.assertIn("[secret]", message)
        self.assertIn("deploy.ps1", message)

    def test_staged_utf16_bom_with_secret_is_refused(self):
        # staged (index) case: file is added to index, scanned via --cached diff
        write_utf16(os.path.join(self.root, "deploy.ps1"), SECRET_LINE)
        self.git("add", "deploy.ps1")
        report = detector.scan_worktree(detector.Repo(self.root), staged_only=True, include_untracked=False)
        secrets = [f for f in report.findings if f.rule == "secret"]
        self.assertTrue(secrets, report.findings)
        self.assertTrue(any("deploy.ps1" in f.file for f in secrets))

    def test_committed_on_branch_utf16_bom_with_secret_is_refused(self):
        write_utf16(os.path.join(self.root, "deploy.ps1"), SECRET_LINE)
        self.commit("add script")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        secrets = [f for f in report.findings if f.rule == "secret"]
        self.assertTrue(secrets, report.findings)
        self.assertTrue(any("deploy.ps1" in f.file for f in secrets))

    def test_untracked_utf16_be_bom_with_secret_is_refused(self):
        write_utf16_be(os.path.join(self.root, "deploy.ps1"), SECRET_LINE)
        action, message = self.says("git add deploy.ps1 && git commit -m x")
        self.assertEqual(action, "block")
        self.assertIn("[secret]", message)

    def test_real_binary_is_still_not_a_finding(self):
        # an image-like binary (contains NULs, no BOM) must remain silent
        path = os.path.join(self.root, "logo.png")
        with open(path, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128 + b"not a token")
        action, message = self.says("git add logo.png && git commit -m x")
        self.assertEqual(action, "pass")
        # archive-like binary
        path2 = os.path.join(self.root, "data.zip")
        with open(path2, "wb") as fh:
            fh.write(b"PK\x03\x04" + b"\x00" * 200)
        action2, _ = self.says("git add data.zip && git commit -m x")
        self.assertEqual(action2, "pass")

    def test_utf16_bom_clean_file_is_not_a_finding(self):
        write_utf16(os.path.join(self.root, "notes.txt"), "just a note\nhello\n")
        action, _ = self.says("git add notes.txt && git commit -m x")
        self.assertEqual(action, "pass")



class Utf16ReviewFollowUp(GitRepoCase):
    """What the review of #191 named: a last line with no break, a file another tool appended ASCII to, the
    history of a file, and what was not read."""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def says(self, command):
        d = terminal(command, self.root) or {}
        return d.get("action", "pass"), d.get("message", "")

    def test_last_line_without_a_break_is_added(self):
        # the old last line has no break, so a line pairing can glue the removed and the added one together
        path = os.path.join(self.root, "deploy.ps1")
        with open(path, "wb") as fh:
            fh.write("x = 1".encode("utf-16"))
        self.commit("script without a break")
        with open(path, "wb") as fh:
            fh.write(SECRET_LINE.rstrip("\n").encode("utf-16"))
        self.commit("the token")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        secrets = [f for f in report.findings if f.rule == "secret"]
        self.assertTrue(secrets, (report.findings, report.errors))

    def test_ascii_line_appended_to_a_utf16_file_is_found(self):
        # another tool appends a plain ASCII line to a UTF-16 file: the decoded reading alone would miss it
        path = os.path.join(self.root, "deploy.ps1")
        write_utf16(path, "note = 'hello'\n")
        self.commit("utf16 script")
        with open(path, "ab") as fh:
            fh.write(SECRET_LINE.encode("ascii"))
        self.git("add", "deploy.ps1")
        report = detector.scan_worktree(detector.Repo(self.root), staged_only=True, include_untracked=False)
        secrets = [f for f in report.findings if f.rule == "secret"]
        self.assertTrue(secrets, (report.findings, report.errors))

    def test_secret_added_then_removed_in_the_history_is_found(self):
        path = os.path.join(self.root, "deploy.ps1")
        write_utf16(path, SECRET_LINE)
        self.commit("add the token")
        self.git("rm", "-q", "deploy.ps1")
        self.commit("take it out")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~2", "HEAD")
        history = [f for f in report.findings if f.rule == "secret-history"]
        self.assertTrue(history, (report.findings, report.errors))

    def test_a_utf16_file_too_large_to_read_is_reported(self):
        path = os.path.join(self.root, "payload.dat")
        with open(path, "wb") as fh:
            fh.write(("x = 1\n" * 200000).encode("utf-16"))  # over the 1 MB a scan reads
        self.git("add", "payload.dat")
        report = detector.scan_worktree(detector.Repo(self.root), staged_only=True, include_untracked=False)
        self.assertTrue(any("too large" in e for e in report.errors), report.errors)

    def test_a_binary_starting_with_the_same_two_bytes_is_not_read(self):
        # UTF-32LE starts FF FE too; a real binary that does must stay binary
        path = os.path.join(self.root, "payload.dat")
        with open(path, "wb") as fh:
            fh.write(b"\xff\xfe\x00\x00" + b"\x00\x01\x02\x03" * 64 + TOKEN.encode())
        action, message = self.says("git add payload.dat && git commit -m x")
        self.assertEqual(action, "pass", message)


if __name__ == "__main__":
    unittest.main()


class Utf16SecondReview(GitRepoCase):
    """What the second review of #191 named: the untracked file `main` refuses, `Repo.show` for other files, a large
    UTF-16 file under a text name, the history that says nothing, and the line a finding names."""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def says(self, command):
        d = terminal(command, self.root) or {}
        return d.get("action", "pass"), d.get("message", "")

    def large_utf16(self, name="deploy.ps1", lines=200000):
        path = os.path.join(self.root, *name.split("/"))
        with open(path, "wb") as fh:
            fh.write(("x = 1\n" * lines).encode("utf-16"))  # over the 1 MB a scan reads
        return path

    def test_untracked_utf16_head_with_a_plain_ascii_line_is_refused(self):
        # `main` reports this one: it reads the file as plain text and finds the token in the ASCII line
        payload = SECRET_LINE.encode("ascii")
        if len(payload) % 2:
            payload += b"\n"  # an even number of bytes, so decoding it as UTF-16 does not fail either
        with open(os.path.join(self.root, "deploy.ps1"), "wb") as fh:
            fh.write(b"\xff\xfe" + payload)
        action, message = self.says("git add deploy.ps1 && git commit -m x")
        self.assertEqual(action, "block", message)
        self.assertIn("[secret]", message)

    def test_show_reads_other_files_as_main_did(self):
        self.write("notes.txt", "  padded\n")
        self.commit("notes")
        self.assertEqual(detector.Repo(self.root).show("HEAD", "notes.txt"), "padded")

    def test_show_answers_nothing_for_a_line_past_the_limit(self):
        self.write("long.txt", "a" * (detector.LONGEST_LINE + 1) + "\n")
        self.commit("long")
        token = detector.WITHIN.set(detector.Deadline(60, 1 << 20))
        try:
            self.assertIsNone(detector.Repo(self.root).show("HEAD", "long.txt"))
        finally:
            detector.WITHIN.reset(token)

    def test_a_large_utf16_file_under_a_text_name_is_reported_when_staged(self):
        self.large_utf16()
        self.git("add", "deploy.ps1")
        report = detector.scan_worktree(detector.Repo(self.root), staged_only=True, include_untracked=False)
        self.assertTrue(any("too large" in e and "deploy.ps1" in e for e in report.errors), report.errors)

    def test_a_large_utf16_file_under_a_text_name_is_reported_when_committed(self):
        self.large_utf16()
        self.commit("a large script")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        self.assertTrue(any("too large" in e and "deploy.ps1" in e for e in report.errors), report.errors)

    def test_a_utf16_version_too_large_in_the_history_is_reported(self):
        self.large_utf16()
        self.commit("a large script")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        self.assertTrue(any("history is too large" in e for e in report.errors), report.errors)

    def test_a_utf16_version_that_does_not_decode_in_the_history_is_reported(self):
        path = os.path.join(self.root, "deploy.ps1")
        with open(path, "wb") as fh:
            fh.write(b"\xff\xfe" + "x = 1\n".encode("utf-16-le") + b"\x00")  # an odd number of bytes
        self.commit("a broken script")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        self.assertTrue(any("history could not be decoded" in e for e in report.errors), report.errors)

    def test_a_finding_names_the_line_the_secret_is_on(self):
        # the file is already there, so only its last line is added: a hunk that numbers the added lines from 1
        # names line 1 of a file the token is on line 5 of
        path = os.path.join(self.root, "deploy.ps1")
        write_utf16(path, "a = 1\nb = 2\nc = 3\nd = 4\n")
        self.commit("a script")
        with open(path, "ab") as fh:
            fh.write(SECRET_LINE.encode("utf-16-le"))  # appended to the UTF-16 text, no second BOM
        self.commit("the token")
        report = detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
        secrets = [f for f in report.findings if f.rule == "secret"]
        self.assertTrue(secrets, (report.findings, report.errors))
        self.assertEqual([f.line for f in secrets], [5])
