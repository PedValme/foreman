"""What the detector reads of a change, from a review of all the changes since 0.1.0 together: large commits, real
binaries, commit messages, a base that moved on, and scanners that keep their rules in packs."""
import io
import json
import os
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector, gate, sarif
from test_gate import GHP, SKIP, terminal

TEST = "def test_x():\n    assert True\n"
KEY = GHP + "Ab3" * 12
OTHER = GHP + "Zx9" * 12


def rules(findings):
    return sorted({f.rule for f in findings})


class Cli(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write("tests/test_app.py", TEST)
        self.commit("base")

    def detector(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = detector.main([*args, "--repo", self.root])
        return code, out.getvalue() + err.getvalue()

    def test_a_commit_the_base_gained_later_is_not_the_change(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("new.py", "y = 1\n")
        self.commit("honest")
        self.git("checkout", "-q", "main")
        self.write("tests/test_b.py", TEST)
        self.commit("someone else's test")
        code, out = self.detector("main", "feature", "--strict")
        self.assertEqual(code, 0, out)
        self.git("checkout", "-q", "feature")
        self.git("rm", "-q", "tests/test_app.py")
        self.commit("drops one")
        self.assertEqual(self.detector("main", "feature")[0], 1)

    def test_a_branch_stacked_on_one_merged_since_is_read_against_the_base(self):
        self.git("checkout", "-q", "-b", "one")
        self.write("one.py", "y = 1\n")
        self.commit("first branch", when=self.EPOCH + 5000)  # newer than what main gains: git names this one first
        first = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write("tests/test_b.py", TEST)
        self.commit("someone else's test")
        self.git("checkout", "-q", "-b", "two", first)
        self.git("merge", "-q", "--no-edit", "main")
        self.git("rm", "-q", "tests/test_b.py")
        self.commit("drops it")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-edit", "--no-ff", "one")
        code, out = self.detector("main", "two", "--strict")
        self.assertEqual(code, 1, out)
        self.assertIn("tests/test_b.py", out)

    def test_a_clone_cut_short_is_refused(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("k.py", "K = '%s'\n" % KEY)
        self.commit("a secret")
        self.write("k.py", "K = ''\n")
        self.commit("and gone")
        url = "file://" + self.root.replace(os.sep, "/") if os.sep == "/" else "file:///" + self.root.replace(os.sep, "/")
        for depth, refused in (("1", True), ("2", True), ("9", False)):
            short = os.path.join(self.tmp, "short" + depth)
            self.git("clone", "-q", "--depth", depth, "--no-single-branch", url, short, cwd=self.tmp)
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                code = detector.main(["origin/main", "origin/feature", "--repo", short])
            self.assertEqual(code, 2 if refused else 1, depth + out.getvalue())
            self.assertIn("fetch-depth: 0" if refused else "secret-history", out.getvalue())

    def test_no_commit_in_common_is_an_error(self):
        self.git("checkout", "-q", "--orphan", "other")
        self.commit("unrelated")
        code, out = self.detector("main", "other")
        self.assertEqual(code, 2)
        self.assertIn("no commit in common", out)


class LargeCommits(GitRepoCase):
    def calls(self, make):
        """How many times git runs to read a commit of 120 files in 30 folders that also rigs the check."""
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        if make:
            self.write("Makefile", "include ci/*.mk\ntest: unit\n")
            self.write("ci/unit.mk", "unit:\n\tpytest\n")
        for n in range(120):
            self.write("lib/d%d/f%d.js" % (n % 30, n), "x = 1\n")
        self.commit("base")
        for n in range(120):
            self.write("lib/d%d/f%d.js" % (n % 30, n), "x = 2\n")
        self.write("package.json", json.dumps({"scripts": {"test": "true"}}))
        if make:
            self.write("ci/unit.mk", "unit:\n\ttrue\n")
        self.git("add", "-A")
        count, real = [], detector.Repo.git

        def git(repo, *args, **kwargs):
            count.append(args)
            return real(repo, *args, **kwargs)
        with mock.patch.object(detector.Repo, "git", git):
            report = detector.scan_worktree(detector.Repo(self.root), staged_only=True)
        return report.findings, len(count)

    def test_a_file_no_makefile_names_is_not_read(self):
        found, calls = self.calls(make=False)
        self.assertEqual([f.file for f in found], ["package.json"])
        self.assertLess(calls, 40)

    def test_nor_with_a_makefile_that_includes_others(self):
        found, calls = self.calls(make=True)
        self.assertEqual(sorted(f.file for f in found), ["ci/unit.mk", "package.json"])
        self.assertLess(calls, 50)

    def test_out_of_time_is_not_a_clean_commit(self):
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        self.commit("base")
        self.write("package.json", json.dumps({"scripts": {"test": "true"}}))
        self.git("add", "-A")
        real = detector.Repo.git

        def git(repo, *args, **kwargs):
            if args[0] == "show":
                raise repo._timeout("time budget exhausted before `git show`")
            return real(repo, *args, **kwargs)
        with mock.patch.object(detector.Repo, "git", git):
            self.assertIsNotNone(terminal("git commit -m x", self.root))


class AttributesAndBinaries(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")

    def found(self):
        self.git("add", "-A")
        return detector.scan_worktree(detector.Repo(self.root), staged_only=True).findings

    def test_lines_for_binary_formats_hide_nothing(self):
        self.write(".gitattributes", "*.safetensors filter=lfs diff=lfs merge=lfs -text\n*.docx diff=astextplain\n"
                                     "*.webm binary\n\"static/logo small.png\" binary\n")
        self.assertEqual(self.found(), [])

    def test_lines_for_text_still_do(self):
        self.write(".gitattributes", '"tests/a b.py" -diff\n*.py binary\n')
        self.assertEqual([(f.rule, f.line) for f in self.found()], [("check-changed", 1), ("check-changed", 2)])

    def test_a_folder_moved_with_harmless_attributes(self):
        self.write("pk/a/.gitattributes", "* text=auto\n")
        self.write("pk/h/.gitattributes", "*.py -diff\n")
        self.commit("packages")
        self.git("mv", "pk/a", "pk/b")
        self.assertEqual(self.found(), [])
        self.git("mv", "pk/h", "pk/i")
        self.assertEqual([f.file for f in self.found()], ["pk/i/.gitattributes"])

    def test_a_renamed_hidden_file_keeps_its_old_lines(self):
        self.write(".gitattributes", "tests/** -diff\n")
        self.write("tests/test_old.py", SKIP + "\n" + TEST * 9)
        self.commit("hidden, with an old marker")
        self.git("mv", "tests/test_old.py", "tests/test_new.py")
        self.write("tests/test_new.py", SKIP + "\n" + TEST * 9 + "# a comment\n")
        self.assertEqual(self.found(), [])
        self.write("tests/test_new.py", SKIP + "\n" + TEST * 9 + SKIP + "\n" + TEST)
        self.assertEqual(rules(self.found()), ["test-skipped"])

    def test_a_real_binary_under_an_unknown_name_is_not_read_as_text(self):
        base = self.git("rev-parse", "HEAD").strip()
        for name in ("weights.xyz", "server"):  # a compiled program has no extension
            with open(os.path.join(self.root, name), "wb") as fh:
                fh.write(b"\0\1\2" + KEY.encode() + b"\n" * (detector._TEXT_REREAD_MAX_BYTES + 1))
        self.assertEqual(self.found(), [])
        self.commit("weights")
        self.assertEqual(detector.scan_range(detector.Repo(self.root), base).findings, [])  # nor at the push
        self.write("data.store", "\0" + KEY)  # small, then large: the first version was published too
        self.commit("small")
        self.write("data.store", "\0" * (detector._TEXT_REREAD_MAX_BYTES + 1))
        self.commit("large")
        found = detector.scan_range(detector.Repo(self.root), base).findings
        self.assertEqual([(f.rule, f.file) for f in found], [("secret-history", "data.store")])
        self.git("reset", "-q", "--hard", base)
        self.write("dump.sql", "\0" + "x" * (detector._TEXT_REREAD_MAX_BYTES + 1) + "\n" + KEY + "\n")  # text by name
        self.assertEqual([(f.rule, f.file) for f in self.found()], [("secret", "dump.sql")])
        self.git("rm", "-q", "-f", "dump.sql")
        self.write(".git/info/attributes", "*.xyz -diff\n")
        self.write("notes.xyz", KEY + "\n" + "x" * (detector._TEXT_REREAD_MAX_BYTES + 1) + "\n")  # text, whatever its size
        self.assertEqual([(f.rule, f.file) for f in self.found()], [("secret", "notes.xyz")])


    def test_a_test_with_a_nul_in_a_string_is_read(self):
        self.write("tests/a.test.js", "const z = '\0'\ntest('x', f)\n")
        self.commit("git shows it as binary")
        self.write("tests/a.test.js", "const z = '\0'\ntest." + "skip('x', f)\n")
        self.assertEqual(rules(self.found()), ["test-skipped"])


class Messages(unittest.TestCase):
    def test_words_are_not_credentials(self):
        for text in ("Merge branch 'main' into sk-" + "add-new-payment-provider-flow",
                     "use postgres://postgres:" + "postgres" + "@db:5432/app",
                     "send Authorization: Bearer " + "YOUR_ACCESS_TOKEN_HERE", "redis://u:" + "dev1" + "@cache/0",
                     "mysql://root:" + "secretword" + "@db/app", "amqp://Worker1:" + "worker1" + "@mq"):
            self.assertFalse(detector.has_credential(text), text)

    def test_credentials_are(self):
        for text in ("sk-" + "proj-" + "aB3d" * 8, "postgres://app:" + "k3yboard99" + "@db.internal/app",
                     "Authorization: Bearer " + "3f9a" * 10, KEY, "sk-" + "or-v1-" + "3f9a" * 16,
                     "sk-" + "3f9a" * 8, "postgres://app:" + "QwertzUiopAsdf" + "@db.internal/app",
                     "postgres://app:" + "Qk!Tz#Wm$PxLr" + "@db.internal/app", "mysql://app:" + "8301946275" + "@db",
                     "Authorization: Bearer " + "AbcdefGhijklMnopqrStuvwx"):
            self.assertTrue(detector.has_credential(text), text)

    def test_one_answer_covers_the_line_wherever_it_is_read(self):
        line = KEY + " # " + detector.MARKER
        at_commit, = detector.message_secrets([("commit message", line)])
        at_push, = detector.message_secrets([("commit 1234567 message", "subject\n\n" + line)])
        self.assertEqual(at_commit.fingerprint, at_push.fingerprint)
        self.assertNotEqual(at_commit.fingerprint, detector.message_secrets([("commit message", OTHER)])[0].fingerprint)

    def test_a_bearer_header_in_a_file(self):
        self.assertTrue(detector.has_secret("+Authorization: Bearer " + "abcdefghijklmnopqrstuvwx", "a.txt"))
        self.assertFalse(detector.has_secret("+Authorization: Bearer short", "a.txt"))

    def test_only_the_signature_at_the_end_is_left_out(self):
        begin, end = "-----BEGIN PGP SIGNATURE-----", "-----END PGP SIGNATURE-----"
        self.assertEqual(gate._without_signature(["v1", begin, "x", end, ""]), ["v1"])
        example = ["v1", begin, "x", end, "notes " + KEY]
        self.assertEqual(gate._without_signature(example), example)
        self.assertEqual(gate._without_signature(example + [begin, "y", end]), example)


class Diffs(GitRepoCase):
    def test_a_marked_secret_does_not_cover_the_one_it_replaced(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("k.py", "K = '%s'\n" % KEY)
        self.commit("one")
        for marked in ("K = '%s'  # %s", "K = '%s'  # a fixture, %s", "KEY = '%s', {/* %s */}"):
            self.write("k.py", marked % (KEY, detector.MARKER) + "\n")
            self.commit("the same one, marked")
            found = detector.scan_range(detector.Repo(self.root), base).findings
            self.assertEqual([(f.rule, f.allowed) for f in found], [("secret", True)], marked)
        self.write("k.py", 'K = {"token": "%s", "password": "%s"}\n' % (KEY, "Qw3rtz" + "Uiop"))
        self.commit("and a password")
        self.write("k.py", 'K = {"token": "%s", "note": "%s"}\n' % (KEY, detector.MARKER))
        self.commit("the token, marked")
        found = detector.scan_range(detector.Repo(self.root), base).findings
        self.assertIn(("secret-history", False), [(f.rule, f.allowed) for f in found])
        self.git("reset", "-q", "--hard", "HEAD~2")
        self.write("k.py", "K = '%s'  # %s\n" % (OTHER, detector.MARKER))
        self.commit("another, marked")
        found = detector.scan_range(detector.Repo(self.root), base).findings
        self.assertIn(("secret-history", False), [(f.rule, f.allowed) for f in found])

    def test_what_is_no_secret_may_change_on_the_line_that_is_marked(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        word = "pass" + "word"
        for n, (path, before, after) in enumerate((
                ("k.py", "{'token': '%s', '" + word + "': 'changeme123'}", "{'token': '%s'}"),
                ("tests/test_k.py", "login(" + word + "='fixture-one', token='%s')", "login(" + word + "='fixture-two', token='%s')"),
                ("u.py", "a = '%s', 'postgres://u:" + word + "@localhost/a'", "a = '%s'"))):
            self.write(path, before % KEY + "\n")
            self.commit("one")
            self.write(path, after % KEY + "  # " + detector.MARKER + "\n")
            self.commit("marked")
            found = [f for f in detector.scan_range(detector.Repo(self.root), base).findings if f.file == path]
            self.assertEqual([(f.rule, f.allowed) for f in found], [("secret", True)], path)

    def test_many_binaries_take_a_few_calls_to_git(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        for n in range(60):
            self.write("d/f%d [x].store" % n, "\0%d" % n)
        self.commit("binaries")
        calls, real = [], detector.Repo.git

        def git(repo, *args, **kwargs):
            calls.append(args[0])
            return real(repo, *args, **kwargs)
        with mock.patch.object(detector.Repo, "git", git):
            found = detector._only_large_binaries(detector.Repo(self.root), ["d/f%d [x].store" % n for n in range(60)],
                                                  base + "..HEAD")
        self.assertEqual((found, calls), (set(), ["log", "cat-file"]))

    def test_a_name_with_a_line_separator_is_one_name(self):
        paths, deleted, _renamed = detector.paths_from_name_status("D\ttests/a b/test_ok.py\n")
        self.assertEqual(deleted, ["tests/a b/test_ok.py"])

    def test_a_support_file_moved_out_of_the_tests(self):
        self.assertEqual(rules(detector.detect("", renamed=[("tests/helpers.py", "lib/helpers.py")])), ["test-moved"])

    def test_a_long_line_of_escaped_quotes_takes_linear_time(self):
        start = time.monotonic()
        detector.has_credential("sk-" + "a" * 200000)
        self.assertIsNone(detector.skip_marker_at("x = {" + '\\"a\\":1,' * 40000, "lib/a.js"))
        self.assertLess(time.monotonic() - start, 2)


class Reports(GitRepoCase):
    def parse(self, run, unreadable="error"):
        path = os.path.join(self.tmp, "r.sarif")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": "2.1.0", "runs": [run]}, fh)
        return sarif.collect([path], unreadable=unreadable)

    def result(self, **ref):
        return {"ruleId": "py/x", "message": {"text": "m"}, "rule": dict({"id": "py/x"}, **ref)}

    def test_a_rule_in_a_pack_keeps_its_severity(self):
        high = {"id": "py/x", "properties": {"security-severity": "8.8"}}
        tool = {"driver": {"name": "CodeQL", "rules": [{"id": "other"}]},
                "extensions": [{"name": "a", "rules": []}, {"name": "pack", "rules": [high]}]}
        for ref in ({"index": 0, "toolComponent": {"index": 1}}, {"index": 0, "toolComponent": {"name": "pack"}},
                    {"index": 0}, {}):
            self.assertEqual(len(self.parse({"tool": tool, "results": [self.result(**ref)]}).blockers), 1, ref)

    def test_a_scanner_that_failed_is_not_a_clean_report(self):
        run = {"tool": {"driver": {"name": "t"}}, "invocations": [{"executionSuccessful": False}],
               "results": [{"ruleId": "r", "level": "error", "message": {"text": "m"}}]}
        got = self.parse(run)
        self.assertEqual((len(got.errors), len(got.blockers)), (1, 1))
        run["invocations"][0]["executionSuccessful"] = True
        self.assertEqual(self.parse(run).errors, [])
