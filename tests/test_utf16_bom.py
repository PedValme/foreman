"""A UTF-16 BOM text file is read for secrets; a real binary is not (issue #188)."""
import os
import subprocess
import unittest
from unittest import mock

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


class Utf16Whole(GitRepoCase):
    """What the reading keeps of the scan's own promises: its limits, its silence about binaries, and the same finding wherever the file is."""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.repo = detector.Repo(self.root)

    def put(self, name, data):
        path = os.path.join(self.root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data if isinstance(data, bytes) else data.encode("utf-16"))
        return path

    def staged(self):
        self.git("add", "-A")
        return detector.scan_worktree(self.repo, staged_only=True, include_untracked=False)

    def range(self, base="HEAD~1"):
        return detector.scan_range(self.repo, base, "HEAD")

    def rules(self, report):
        return sorted({(f.rule, f.file) for f in report.findings})

    def calls(self, scan):
        real, seen = detector.Repo.git, []

        def git(repo, *args, **how):
            seen.append(args[0])
            return real(repo, *args, **how)
        with mock.patch.object(detector.Repo, "git", git):
            report = scan()
        return len(seen), report

    def test_many_small_binaries_cost_no_call_to_git_each(self):
        few, many = [], []
        for i in range(3):
            self.put("few/%d.dat" % i, b"\x00\x01%d" % i)
        few.append(self.calls(self.staged)[0])
        self.commit("few")
        few.append(self.calls(self.range)[0])
        for i in range(40):
            self.put("many/%d.dat" % i, b"\x00\x02%d" % i)
        count, report = self.calls(self.staged)
        many.append(count)
        self.assertEqual((report.findings, report.errors), ([], []))
        self.commit("many")
        many.append(self.calls(self.range)[0])
        # one for each file is what the reading of a binary's size already asked, before UTF-16 was read
        self.assertLessEqual(many[0] - few[0], 37)
        self.assertLessEqual(many[1] - few[1], 37)

    def test_an_ordinary_change_asks_git_nothing_more(self):
        self.write("app.py", "x = 2\n")
        with mock.patch.object(detector, "_raw_changes", side_effect=AssertionError("nothing to decode")):
            self.assertEqual(self.staged().findings, [])
            self.commit("two")
            self.assertEqual(self.range().findings, [])

    def test_a_binary_that_starts_with_the_mark_says_nothing(self):
        binary = b"\xff\xfe" + bytes(range(1, 256)) * 9 + b"\x00\xd8A\x00" + b"\x00" * 40
        for name in ("payload.dat", "firmware.bin", "logo.png"):
            self.put(name, binary)
        report = detector.scan_worktree(self.repo)
        self.assertEqual((report.findings, report.errors), ([], []))
        self.assertEqual((self.staged().findings, self.staged().errors), ([], []))
        self.commit("binaries")
        self.assertEqual((self.range().findings, self.range().errors), ([], []))

    def test_a_large_binary_that_starts_with_the_mark_says_nothing(self):
        self.put("payload.dat", b"\xff\xfe" + os.urandom(1 << 20) + b"\x00" * 64)
        self.assertEqual(self.staged().errors, [])
        self.commit("large")
        self.assertEqual(self.range().errors, [])

    def test_the_mark_before_plain_text_changes_nothing_of_what_is_read_whole(self):
        # `make` and git read such a file as it is; decoded it would be other characters, and the change to the check unseen
        self.write(".foreman.json", '{"check": "make test"}\n')
        self.put("Makefile", b"\xff\xfeA = 1\n\ntest:\n\tpython -m unittest\n#\x00\n")
        self.commit("a makefile")
        self.put("Makefile", b"\xff\xfeA = 1\n\ntest:\n\ttrue\n#\x00\n")
        self.assertIn(("check-changed", "Makefile"), self.rules(self.staged()))
        self.assertIn("python -m unittest", self.repo.show("HEAD", "Makefile"))
        self.assertIn("true", detector._read_text(os.path.join(self.root, "Makefile")))

    def test_attributes_moved_with_the_mark_are_seen(self):
        self.put("assets/.gitattributes", b"\xff\xfe# x\n* -diff\n")
        self.commit("attributes")
        self.git("mv", "assets/.gitattributes", "tests.gitattributes")
        os.makedirs(os.path.join(self.root, "tests"), exist_ok=True)
        self.git("mv", "tests.gitattributes", "tests/.gitattributes")
        self.assertIn(("check-changed", "tests/.gitattributes"), self.rules(self.staged()))

    def test_the_limits_of_the_agents_merge_hold_for_decoded_text(self):
        # U+0A41 has the byte of a line break in it: the plain reading sees short lines, the decoded one a long one
        self.put("notes.txt", ("\u0a41" * 50 + "a") * 400 + "\n")
        self.commit("a long line")
        for most, said in ((1 << 20, "LONGEST_LINE"), (30_000, "most")):
            token = detector.WITHIN.set(detector.Deadline(60, most))
            try:
                with self.subTest(limit=said), self.assertRaises(detector.GitError):
                    detector.scan_range(detector.Repo(self.root), "HEAD~1", "HEAD")
            finally:
                detector.WITHIN.reset(token)
        self.assertEqual(self.range().errors, [])  # elsewhere there is no such limit

    def test_the_same_finding_untracked_staged_and_committed(self):
        skip = "@unittest." + "skip('x')"
        for text in ("import unittest\n\n\nclass T(unittest.TestCase):\n    %s\n    def test_a(self):\n        pass\n" % skip, "a = 1\n" + SECRET_LINE):
            with self.subTest(text=text[:10]):
                self.put("tests/test_u.py", text)
                seen = [[(f.rule, f.line, f.fingerprint) for f in r.findings] for r in (detector.scan_worktree(self.repo), self.staged())]
                self.commit("u")
                seen.append([(f.rule, f.line, f.fingerprint) for f in self.range().findings if f.rule != "secret-history"])
                self.assertEqual(len(seen[0]), 1, seen)
                self.assertEqual(seen[0], seen[1])
                self.assertEqual(seen[0], seen[2])
                self.git("reset", "-q", "--hard", "HEAD~1")

    def test_an_old_secret_is_not_added_by_an_edit_a_rename_or_another_encoding(self):
        old = SECRET_LINE + "b = 2\nc = 3\nd = 4\ne = 5\n"
        for before, after in (("a.ps1", "a.ps1"), ("a.ps1", "b.ps1")):
            for data in (old.encode("utf-16"), old.encode("utf-8-sig"), (old + "f = 6\n" * 100000).encode("utf-16")):
                with self.subTest(after=after, size=len(data), start=data[:3]):
                    self.put(before, data)
                    self.commit("before")
                    self.git("mv", before, after) if before != after else None
                    self.put(after, old.replace("e = 5", "e = 6"))
                    if before == after:  # git does not pair a renamed file whose bytes are all others
                        self.assertEqual(self.rules(self.staged()), [])
                    self.commit("after")
                    if before == after or len(data) < 1000 and data[:1] == b"\xff":
                        self.assertEqual(self.rules(self.range()), [])
                    self.git("reset", "-q", "--hard", "HEAD~2")

    def test_a_secret_of_a_branch_that_a_merge_brought(self):
        self.git("checkout", "-q", "-b", "side")
        self.put("deploy.ps1", "a = 1\n" + SECRET_LINE)
        self.commit("add")
        self.git("rm", "-q", "deploy.ps1")
        self.commit("take out")
        self.git("checkout", "-q", "-")
        start = self.git("rev-parse", "HEAD").strip()
        self.write("app.py", "x = 3\n")
        self.commit("other")
        self.git("merge", "-q", "--no-edit", "side")
        self.assertEqual(self.rules(self.range(start)), [("secret-history", "deploy.ps1")])

    def test_a_merge_adds_only_what_no_parent_had(self):
        self.put("deploy.ps1", "a = 1\nb = 2\n")
        self.commit("script")
        main = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
        self.git("checkout", "-q", "-b", "side")
        self.put("deploy.ps1", "a = 1\nb = 3\n")
        self.commit("side")
        self.git("checkout", "-q", main)
        self.put("deploy.ps1", SECRET_LINE + "a = 1\nb = 2\n")
        self.commit("the base's own")
        self.git("checkout", "-q", "side")
        subprocess.run(["git", "merge", "-q", main], cwd=self.root, capture_output=True)
        self.put("deploy.ps1", SECRET_LINE + "a = 1\nb = 3\n")
        self.commit("merge")
        self.assertEqual(self.rules(self.range(main)), [])

    def test_a_name_that_looks_like_a_commit(self):
        self.put("a.dat", b"\x00\x01")
        self.put("deploy.ps1", SECRET_LINE)
        self.put("=%s x.txt" % ("a" * 40), b"plain\n")
        self.put("=b.dat", b"\x00\x02")
        self.commit("names")
        self.assertIn(("secret", "deploy.ps1"), self.rules(self.range()))
        self.git("mv", "=%s x.txt" % ("a" * 40), "=%s y.txt" % ("b" * 40))
        self.git("rm", "-q", "deploy.ps1")
        self.commit("other names")
        self.assertEqual(self.rules(self.range("HEAD~2")), [("secret-history", "deploy.ps1")])

    def test_a_list_that_cannot_be_read_is_an_error_and_not_an_empty_one(self):
        entry = ":000000 100644 %s %s A" % ("0" * 40, "1" * 40)
        self.assertEqual(detector._raw_changes(entry + "\0a.ps1\0"), [(None, "1" * 40, "a.ps1")])
        for raw in (entry + "\0", entry, "a.ps1\0" + entry + "\0b\0"):
            with self.assertRaises(detector.GitError):
                detector._raw_changes(raw)

    def test_a_secret_that_only_a_merge_had_whatever_gits_configuration(self):
        main = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
        start = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "side")
        self.write("other.py", "y = 1\n")
        self.commit("side")
        self.git("checkout", "-q", main)
        self.write("app.py", "x = 3\n")
        self.commit("other")
        self.git("merge", "-q", "--no-commit", "side")
        self.put("de ploy.ps1", SECRET_LINE)
        self.commit("the merge")
        self.git("rm", "-q", "de ploy.ps1")
        self.commit("take out")
        for value in ("separate", "first-parent", "off"):
            self.git("config", "log.diffMerges", value)
            with self.subTest(value=value):
                self.assertEqual(self.rules(self.range(start)), [("secret-history", "de ploy.ps1")])

    def test_a_secret_of_a_merge_that_another_merge_left_out(self):
        main, start = (self.git("rev-parse", *a, "HEAD").strip() for a in (["--abbrev-ref"], []))
        self.git("checkout", "-q", "-b", "other")
        self.write("other.py", "y = 1\n")
        self.commit("other")
        self.git("checkout", "-q", "-b", "side", start)
        self.write("side.py", "z = 1\n")
        self.commit("side")
        self.git("merge", "-q", "--no-commit", "other")
        self.put("de ploy.ps1", SECRET_LINE)
        self.commit("a merge that adds it")
        self.git("checkout", "-q", main)
        self.write("app.py", "x = 3\n")
        self.commit("main")
        self.git("merge", "-q", "--no-edit", "-s", "ours", "side")
        self.assertEqual(self.rules(self.range(start)), [("secret-history", "de ploy.ps1")])

    def test_a_failure_here_never_loses_what_was_found(self):
        self.write("conf.py", SECRET_LINE)
        self.put("a.dat", b"\x00\x01")
        for broken in (detector.GitError("no"), IndexError("no")):
            with self.subTest(broken=broken), mock.patch.object(detector, "_raw_changes", side_effect=broken):
                for report in (self.staged(), detector.scan_worktree(self.repo)):
                    self.assertEqual(self.rules(report), [("secret", "conf.py")])
                    self.assertTrue(any("could not be read" in e for e in report.errors))
        self.commit("both")
        with mock.patch.object(detector, "_raw_changes", side_effect=IndexError("no")):
            report = self.range()
        self.assertEqual(self.rules(report), [("secret", "conf.py")])
        self.assertTrue(any("could not be read" in e for e in report.errors))

    def test_whatever_encoding_git_writes_its_log_in(self):
        self.write("conf.py", SECRET_LINE)
        self.put("a.dat", b"\x00\x01")
        self.put("deploy.ps1", SECRET_LINE)
        self.commit("all")
        for encoding in ("UTF-16", "UTF-16LE", "UTF-7"):
            self.git("config", "i18n.logOutputEncoding", encoding)
            with self.subTest(encoding=encoding):
                report = self.range()
                self.assertEqual((self.rules(report), report.errors), ([("secret", "conf.py"), ("secret", "deploy.ps1")], []))

    def test_a_large_file_named_as_a_binary_is_not_opened(self):
        self.put("video.mp4", b"\x00" * ((1 << 20) + 1))
        self.put("blob.dat", b"\x00" * ((1 << 20) + 2))
        self.git("add", "-A")
        real, opened = detector.Repo.git, []

        def git(repo, *args, **how):
            out = real(repo, *args, **how)
            if args[:2] == ("cat-file", "blob"):
                opened.append(args[2])
            return out
        with mock.patch.object(detector.Repo, "git", git):
            self.assertEqual(self.staged().errors, [])
            self.assertEqual(opened, [":0:blob.dat"])  # once, to know that it is a binary, as before UTF-16 was read
            self.commit("large")
            self.assertEqual(self.range().errors, [])
        self.assertEqual(len(opened), 3)  # and in a range once by its name and once by its blob

    def test_the_history_names_the_commit_that_was_not_read(self):
        self.put("deploy.ps1", "x = 1\n" * 200000)
        self.commit("large")
        large = self.git("rev-parse", "HEAD").strip()
        self.put("deploy.ps1", "x = 1\n")
        self.commit("small")
        errors = self.range("HEAD~2").errors
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(large[:12], errors[0])

    def test_a_long_history_is_read_in_parts(self):
        with mock.patch.object(detector, "_UTF16_AT_ONCE", 2):
            for i in range(5):
                self.put("deploy.ps1", "a = %d\n" % i + (SECRET_LINE if i == 2 else ""))
                self.commit("version %d" % i)
            self.assertEqual(self.rules(self.range("HEAD~5")), [("secret-history", "deploy.ps1")])

    def test_what_the_base_had_is_not_added_by_merging_it(self):
        main = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
        self.git("checkout", "-q", "-b", "side")
        self.write("other.py", "y = 1\n")
        self.commit("side")
        self.git("checkout", "-q", main)
        self.put("deploy.ps1", SECRET_LINE)
        self.commit("the base's own")
        self.git("checkout", "-q", "side")
        self.git("merge", "-q", "--no-edit", main)
        self.put("deploy.ps1", SECRET_LINE + "b = 2\n")  # so that this file is one to decode in the range
        self.commit("a line more")
        self.assertEqual(self.rules(self.range(main)), [])

    def test_no_line_nor_size_past_the_limits_even_unchanged(self):
        token = detector.WITHIN.set(detector.Deadline(60, 1000))
        try:
            repo = detector.Repo(self.root)
            self.assertIn("+a = 1", detector._hunks(repo, "a.ps1", "a = 1\nb = 2\n", {1}))
            with self.assertRaises(detector.GitError):
                detector._hunks(repo, "a.ps1", "a = 1\n" * 300, range(1, 301))
        finally:
            detector.WITHIN.reset(token)
        token = detector.WITHIN.set(detector.Deadline(60, 1 << 20))
        try:
            with self.assertRaises(detector.GitError):  # the line beside the added one
                detector._hunks(detector.Repo(self.root), "a.ps1", "a = 1\n" + " " * (detector.LONGEST_LINE + 1), {1})
        finally:
            detector.WITHIN.reset(token)

    def test_a_finding_is_the_one_it_would_be_in_utf_8(self):
        test = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n    def test_b(self):\n        pass\n"
        marked = test.replace("    def test_b", "    @unittest." + "skip('x')\n    def test_b")
        seen = []
        for encoding in ("utf-8", "utf-16"):
            self.put("tests/test_u.py", test.encode(encoding))
            self.commit("a test")
            self.put("tests/test_u.py", marked.encode(encoding))
            seen.append([(f.rule, f.line, f.fingerprint) for f in self.staged().findings])
            self.commit("marked")
        self.assertEqual([(rule, line) for rule, line, _id in seen[0]], [("test-skipped", 8)])
        self.assertEqual(seen[0], seen[1])

    def test_a_file_an_attribute_shows_as_text(self):
        self.write(".gitattributes", "*.ps1 diff\n")
        self.commit("attributes")
        self.put("deploy.ps1", "a = 1\n" + SECRET_LINE)
        self.assertIn(("secret", "deploy.ps1"), self.rules(self.staged()))
        self.commit("add")
        self.assertIn(("secret", "deploy.ps1"), self.rules(self.range()))
        self.git("rm", "-q", "deploy.ps1")
        self.commit("take out")
        self.assertEqual(self.rules(self.range("HEAD~2")), [("secret-history", "deploy.ps1")])

    def test_a_name_that_says_binary(self):
        self.put("keys.bin", SECRET_LINE)
        self.assertEqual(self.rules(self.staged()), [("secret", "keys.bin")])

    def test_a_character_cut_at_the_start_that_is_looked_at(self):
        text = "a" * 3998 + "\U0001f600" + "\n" + "x = 1\n" * 200000  # its two halves are at bytes 7998 to 8001
        self.assertTrue(detector._utf16_head(text.encode("utf-16")))
        self.put("deploy.ps1", text)
        self.assertTrue(any("too large" in e for e in self.staged().errors))

    def test_a_stray_nul_does_not_hide_the_file(self):
        self.put("deploy.ps1", "a = '\0'\n" * 2 + "b = 1\n" * 30 + SECRET_LINE)
        self.assertEqual(self.rules(self.staged()), [("secret", "deploy.ps1")])

    def test_an_untracked_file_names_its_real_line_and_the_review_reads_it_once(self):
        self.put("deploy.ps1", "a = 1\nb = 2\n" + SECRET_LINE)
        self.assertEqual([(f.rule, f.line) for f in detector.scan_worktree(self.repo).findings], [("secret", 3)])
        diff, files = detector._untracked_diff(self.repo)
        self.assertEqual(files, ["deploy.ps1"])
        self.assertNotIn("\0", diff)
        self.assertEqual(diff.count("+b = 2"), 1)
        with open(os.path.join(self.root, "deploy.ps1"), "ab") as fh:
            fh.write(b"plain = 1\n")
        self.assertIn("+plain = 1", detector._untracked_diff(self.repo)[0])

if __name__ == "__main__":
    unittest.main()
