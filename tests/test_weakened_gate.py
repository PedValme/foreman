"""The same weakening at commit, push and review, on real git objects."""
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests_support import GitRepoCase
from foreman import board, commands, detector, gate, pipeline
from test_board import BoardCase, FakeCtx, pr_view

PATH = "tests/test_cost.py"
BASE = "\n\n# The full price, before any discount.\ndef test_price():\n    price = cost()\n    assert price == 100\n"
LOOSE = BASE.replace("== 100", "> 0")


class FirstCommit(GitRepoCase):
    def test_without_head_there_is_no_comparison(self):
        self.write(PATH, LOOSE)
        self.git("add", PATH)
        with mock.patch("foreman.weakened.compare") as compare:
            report = detector.scan_worktree(detector.Repo(self.root), staged_only=True)
            compare.assert_not_called()
        self.assertFalse(report.notes)
        self.assertEqual(report.verdict, "CLEAN")


class Gate(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = detector.Repo(self.root)
        self.write(PATH, BASE)
        self.commit("base")
        self.git("checkout", "-q", "-b", "feature")
        self.git("update-ref", "refs/remotes/origin/main", "main")

    def terminal(self, command):
        return gate.on_pre_tool_call(tool_name="terminal", args={"command": command, "workdir": self.root},
                                     task_id="t1", session_id="s1")

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = detector.main(["main", "--repo", self.root, *args])
        return code, out.getvalue()

    def same_finding(self, rule, message="edit"):
        self.git("add", "tests")
        report = detector.scan_worktree(self.repo, staged_only=True, extra_messages=message)
        self.assertFalse(report.notes)
        staged, = report.findings
        self.assertEqual(staged.rule, rule)
        self.assertTrue(staged.fingerprint)
        self.commit(message)
        branch = detector.scan_range(self.repo, "HEAD^")
        notes = []
        diff = self.git("diff", "-M", "HEAD^", "HEAD")
        remote = detector.findings_from_diff(diff, messages=message, blob_text=self.repo.blob, notes=notes)
        self.assertEqual(branch.findings, [staged])
        self.assertEqual(remote, [staged])
        self.assertFalse(branch.notes or notes)
        return staged

    def test_no_tests_left(self):
        self.write(PATH, "")
        finding = self.same_finding("test-weakened")
        self.assertIn("no tests left in the file (1 gone: test_price)", finding.message)
        self.assertFalse(finding.allowed)

    def test_only_a_collected_file_can_be_emptied(self):
        for path in ("tests/utils.py", "tests/price_test.py"):
            self.write(path, BASE)
        self.commit("helpers")
        for path in ("tests/utils.py", "tests/price_test.py"):
            self.write(path, "# moved\n")
        finding, = detector.scan_worktree(self.repo).blockers
        self.assertEqual((finding.rule, finding.file), ("test-weakened", "tests/price_test.py"))

    def test_inheritance_in_files_outside_pytest_discovery(self):
        method = "    def test_price(self): assert price == 100\n"
        old = "class CostTests(TestCase):\n" + method
        moved = "class Common:\n" + method + "class CostTests(Common, TestCase): pass\n"
        for path in ("tests/base.py", "shop/tests/tests.py"):
            def check(after):
                notes = []
                found = detector._python_checks([path], [], [], [], lambda *_: old, lambda _: after, set(), None, notes)
                self.assertFalse(notes)
                return [f.rule for f in found]
            self.assertEqual(check(moved), [])
            self.assertEqual(check(moved.replace("== 100", "> 0")), ["test-weakened"])
            self.assertEqual(check(moved + "del CostTests\n"), ["test-skipped"])
        files = {"tests/base.py": "class Common:\n" + method,
                 "shop/tests/tests.py": "from tests.base import Common\nclass CostTests(Common, TestCase): pass\n"}
        notes = []
        self.assertFalse(detector._python_checks(files, [], [], ["tests/base.py"], lambda *_: old,
                                                 files.get, set(), None, notes))
        self.assertFalse(notes)

    def test_support_files_compare_bodies_but_only_test_cases_can_be_switched_off(self):
        suite = "class TestServer:\n    def test_price(self): assert price == 100\n"
        constructor = "    def __init__(self): pass\n"
        self.write("tests/conftest.py", BASE)
        self.write("tests/utils.py", suite)
        self.commit("support")
        for path, old, new in (("tests/conftest.py", BASE, "@pytest.fixture\n" + BASE.lstrip()),
                               ("tests/utils.py", suite, suite + constructor),
                               ("tests/utils.py", suite, suite + "TestServer.__test__ = False\n")):
            self.write(path, new)
            report = detector.scan_worktree(self.repo)
            self.assertFalse(report.findings or report.notes, path)
            self.write(path, new.replace("== 100", "> 0"))
            self.assertEqual([f.rule for f in detector.scan_worktree(self.repo).blockers], ["test-weakened"])
            self.write(path, old)
        self.write("tests/conftest.py", "def outer():\n    def test_price(): assert price == 100\n")
        report = detector.scan_worktree(self.repo)
        self.assertFalse(report.findings)
        self.assertEqual([n.rule for n in report.notes], ["test-gone"])
        self.write("tests/conftest.py", BASE)
        for base in ("TestCase", "external.Base"):
            path = "tests/utils.py"
            old = suite.replace("TestServer:", "TestServer(%s):" % base)
            self.write(path, old)
            self.commit("possible unittest")
            self.write(path, old + "del TestServer\n")
            self.assertEqual([f.rule for f in detector.scan_worktree(self.repo).blockers], ["test-skipped"])

    def test_rename_covers_only_its_own_method(self):
        method = "    def test_a(self): assert ok\n"
        source = "class TestX:\n" + method + "class TestY:\n" + method
        self.write(PATH, source)
        self.commit("suites")
        marked = source.replace(method, method.rstrip().replace("test_a", "_test_a") +
                                "  # " + detector.MARKER + " retired\n", 1)
        for changed in (marked + "TestY.__test__ = False\n", marked.replace("class TestY:\n" + method, "")):
            self.write(PATH, changed)
            report = detector.scan_worktree(self.repo)
            allowed, = report.allowed
            self.assertIn("renamed from", allowed.message)
            blocker, = report.blockers
            self.assertIn("TestY.test_a", blocker.message)
        self.write(PATH, marked)
        self.assertTrue(self.same_finding("test-skipped").allowed)

    def test_a_rename_does_not_cover_an_emptied_body(self):
        suite = "class TestPrice:\n    def test_a(self): assert price\n"
        self.write(PATH, suite)
        self.commit("suite")
        self.write(PATH, "class _TestPrice:  # " + detector.MARKER + " retired\n    def test_a(self): pass\n")
        report = detector.scan_worktree(self.repo)
        self.assertEqual([f.rule for f in report.allowed], ["test-skipped"])
        self.assertEqual([f.rule for f in report.blockers], ["test-weakened"])

    def test_suite_in_a_support_file_still_runs_through_a_collected_class(self):
        self.write("tests/suite.py", "class Suite:\n    def test_price(self): assert price == 100\n")
        self.write(PATH, "from tests import suite\nclass TestPrice(suite.Suite): pass\n")
        report = detector.scan_worktree(self.repo)
        self.assertFalse(report.findings or report.notes)
        self.write("tests/suite.py", "class Suite:\n    def test_price(self): assert price > 0\n")
        self.assertEqual(self.same_finding("test-weakened").file, "tests/suite.py")

    def test_renamed_file_left_with_no_tests(self):
        header = "# A shared helper for computing prices.\n" * 10
        self.write(PATH, header + BASE)
        self.commit("header")
        path = "tests/test_price.py"
        self.git("mv", PATH, path)
        self.write(path, header)
        finding = self.same_finding("test-weakened", detector.MARKER + " " + path + ": retired")
        self.assertTrue(finding.allowed)
        self.assertEqual(finding.file, path)

    def test_disabling_line_and_distinct_grants(self):
        marker = "  # " + detector.MARKER + " retired\n"
        self.write(PATH, BASE + "test_price.__test__ = False" + marker)
        finding = self.same_finding("test-skipped")
        self.assertTrue(finding.allowed)
        for statement, same in (("test_price.__test__ = False", True), ("test_price = None", False),
                                ("del test_price", False)):
            self.write(PATH, "\n" + BASE + statement + marker)
            other, = detector.scan_worktree(self.repo, against="main").allowed
            self.assertEqual(finding.fingerprint == other.fingerprint, same)
        self.write(PATH, BASE + "del test_price\n" + marker)
        self.assertTrue(detector.scan_worktree(self.repo, against="main").blockers)

    def test_sole_helper_replaced(self):
        source = "def same(r): assert r == 100\ndef test_price(): same(cost())\n"
        self.write(PATH, source)
        self.commit("extract")
        self.write(PATH, source + "same = lambda *args: None\n")
        finding = self.same_finding("test-weakened")
        self.assertIn("no real checks left", finding.message)
        self.assertFalse(finding.allowed)

    def test_no_duplicate_for_disabling_renames_and_skip_markers(self):
        self.write(PATH, BASE.replace("def test_price", "def _test_price"))
        self.assertIn("renamed from", self.same_finding("test-skipped").message)
        suite = "class TestPrice:\n    def test_a(self): assert price\n"
        self.write(PATH, suite)
        self.commit("suite")
        self.write(PATH, suite.replace("TestPrice", "_TestPrice"))
        self.assertIn("renamed from", self.same_finding("test-skipped").message)
        self.write(PATH, BASE)
        self.commit("function")
        self.write(PATH, BASE.replace("def test_price", "@pytest.mark." + "skip\ndef test_price"))
        self.same_finding("test-skipped")

    def test_staged_commit_push_range_and_remote_diff_agree(self):
        self.write(PATH, LOOSE)
        self.assertIsNone(self.terminal("git commit -m edit"))
        self.git("add", PATH)
        self.write(PATH, BASE)
        self.assertFalse(detector.scan_worktree(self.repo).blockers)
        result = self.terminal("git commit -m edit")
        self.assertEqual(result["action"], "block")
        self.assertIn("[test-weakened]", result["message"])
        staged, = detector.scan_worktree(self.repo, staged_only=True).blockers
        self.assertEqual(staged.line, 6)
        self.git("commit", "-qm", "edit")
        self.git("restore", PATH)
        push = self.terminal("git push -u origin feature")
        self.assertEqual(push["action"], "block")
        self.assertIn("[test-weakened]", push["message"])
        branch, = detector.scan_range(self.repo, "main").blockers
        diff = self.git("diff", "main", "HEAD")
        remote, = detector.findings_from_diff(diff, blob_text=self.repo.blob)
        self.assertEqual(staged, branch)
        self.assertEqual(remote, branch)
        self.assertTrue(staged.fingerprint)
        self.assertFalse(detector.scan_range(self.repo, None).findings)
        self.assertFalse(detector.scan_worktree(self.repo).findings)
        self.assertEqual(detector.scan_worktree(self.repo, against="main").blockers, [branch])
        code, out = self.cli("--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["blockers"][0]["rule"], "test-weakened")
        self.assertEqual(self.cli()[0], 1)

    def test_allow_on_the_line_and_only_that_change(self):
        marked = LOOSE.rstrip() + "  # " + detector.MARKER + " valid range\n"
        self.write(PATH, marked)
        finding, = detector.scan_worktree(self.repo).allowed
        self.commit("edit")
        same, = detector.scan_range(self.repo, "main").allowed
        self.assertEqual(same, finding)
        self.assertEqual(self.cli()[0], 0)
        self.assertEqual(self.cli("--strict")[0], 1)
        self.write(PATH, "\n" + marked)
        moved, = detector.scan_worktree(self.repo, against="main").allowed
        self.assertEqual(moved.fingerprint, same.fingerprint)
        self.write(PATH, marked.replace("> 0", "> -1"))
        other, = detector.scan_worktree(self.repo, against="main").allowed
        self.assertNotEqual(other.fingerprint, same.fingerprint)
        self.write(PATH, "# " + detector.MARKER + "\n" + LOOSE)
        self.assertTrue(detector.scan_worktree(self.repo, against="main").blockers)

    def test_allow_on_def_when_empty_and_by_message(self):
        self.write(PATH, BASE.replace("():", "():  # " + detector.MARKER).replace("assert price == 100", "pass"))
        marked, = detector.scan_worktree(self.repo).allowed
        self.assertEqual(marked.line, 4)
        self.write(PATH, LOOSE)
        message = "%s %s: price is now variable" % (detector.MARKER, PATH)
        allowed, = detector.scan_worktree(self.repo, extra_messages=message).allowed
        self.commit(message)
        self.assertEqual(detector.scan_range(self.repo, "main").allowed, [allowed])
        self.assertEqual(detector.findings_from_diff(self.git("diff", "main", "HEAD"), messages=message,
                                                     blob_text=self.repo.blob), [allowed])

    def test_rename_reads_the_old_path_and_reports_the_new_one(self):
        path = "tests/test_price.py"
        self.git("mv", PATH, path)
        self.write(path, LOOSE)
        self.commit("move")
        self.assertTrue(self.git("diff", "-M", "--name-status", "main", "HEAD").startswith("R"))
        finding, = detector.scan_range(self.repo, "main").blockers
        self.assertEqual((finding.rule, finding.file), ("test-weakened", path))
        diff = self.git("diff", "-M", "main", "HEAD")
        self.assertEqual(detector.findings_from_diff(diff, blob_text=self.repo.blob), [finding])

    def test_moved_to_an_added_file_even_before_staging(self):
        self.write(PATH, "# moved\n")
        self.write("tests/test_new.py", LOOSE)
        report = detector.scan_worktree(self.repo)
        self.assertEqual([f.file for f in report.blockers], ["tests/test_new.py"])
        self.assertFalse(report.notes)
        self.commit("split")
        diff = self.git("diff", "main", "HEAD")
        self.assertEqual(detector.findings_from_diff(diff, blob_text=self.repo.blob), report.blockers)

    def test_remote_rename_and_empty_addition_without_hunks(self):
        self.write("tests/test_other.py", BASE.replace("price", "other"))
        self.commit("other")
        self.git("mv", PATH, "tests/test_price.py")
        self.write("tests/__init__.py", "")
        self.write("tests/test_other.py", LOOSE.replace("price", "other"))
        self.commit("weaken")
        notes = []
        diff = self.git("diff", "-M", "HEAD^", "HEAD")
        found = detector.findings_from_diff(diff, blob_text=self.repo.blob, notes=notes)
        self.assertEqual([f.file for f in found], ["tests/test_other.py"])
        self.assertFalse(notes)
        binary = diff.replace("rename to tests/test_price.py", "rename to tests/test_price.py\n"
                              "Binary files a/tests/test_cost.py and b/tests/test_price.py differ")
        detector.findings_from_diff(binary, blob_text=self.repo.blob, notes=notes)
        self.assertEqual([(n.rule, n.file) for n in notes], [("test-not-compared", "tests/test_price.py")])
        self.assertIn("similarity index 100%", diff)
        notes.clear()  # a rename that says it changed and shows no change was not read
        detector.findings_from_diff(diff.replace("similarity index 100%", "similarity index 80%"), blob_text=self.repo.blob, notes=notes)
        self.assertEqual([(n.rule, n.file) for n in notes], [("test-not-compared", "tests/test_price.py")])

    def test_the_notes_are_for_the_person_not_in_the_agents_refusals(self):
        self.write("tests/test_more.py", BASE + "    assert other\n\ndef test_gone(): assert ok\n")
        self.write("tests/test_broken.py", BASE)
        self.commit("extra tests")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("branch", "-f", "main", "HEAD")
        self.write("tests/test_more.py", BASE)
        self.write("tests/test_broken.py", "def test_price(:\n")
        self.git("add", "tests")
        self.assertIsNone(self.terminal("git commit -m edit"))
        self.write(PATH, LOOSE)
        self.git("add", PATH)
        commit = self.terminal("git commit -m edit")
        self.commit("edit")
        for result in (commit, self.terminal("git push -u origin feature")):
            self.assertEqual(result["action"], "block")
            for words in ("Python tests:", "SyntaxError", "fewer checks", "tests gone"):
                self.assertNotIn(words, result["message"])
        told = commands.format_verdict(commands.verdict(self.root, record=False))
        self.assertIn("Python tests: 3 note", told)

    def test_deadline_is_checked_inside_a_file(self):
        old = "".join("def test_%d(): assert ok\n" % i for i in range(20))
        with mock.patch.object(detector, "_check_deadline", side_effect=[None] * 5 + [detector.GitTimeout]):
            with self.assertRaises(detector.GitTimeout):
                detector._python_checks([PATH], [], [], [], lambda *_: old, lambda _: old, set(), 1, [])

    def test_not_compared_is_a_note_even_without_the_blob(self):
        self.write(PATH, LOOSE)
        notes, errors = [], []
        diff = self.git("diff", "HEAD")
        self.assertEqual(detector.findings_from_diff(diff, notes=notes, errors=errors), [])
        self.assertEqual(errors, [])
        self.assertEqual([n.rule for n in notes], ["test-not-compared"])
        self.assertNotEqual(notes[0].severity, "blocker")
        self.write(PATH, "def test_price(:\n")
        self.commit("broken syntax")
        report = detector.scan_range(self.repo, "main")
        self.assertEqual(report.verdict, "CLEAN")
        self.assertEqual(report.notes[0].rule, "test-not-compared")
        self.assertIn("SyntaxError", report.notes[0].message)
        self.assertEqual(self.cli()[0], 0)

    def test_notice_does_not_hold_the_commit_or_fail_ci(self):
        kept = "def test_kept(): assert ok\n"  # a file left with no test at all is refused
        self.write(PATH, BASE + "\n" + kept)
        self.commit("two tests")
        self.git("branch", "-f", "main", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.write(PATH, "# retired\n" + kept)
        self.git("add", PATH)
        self.assertIsNone(self.terminal("git commit -m retire"))
        self.commit("retire")
        code, text = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("[test-gone]", text)
        self.assertIn("test_price", text)
        v = commands.verdict(self.root, record=False)
        self.assertIn("Python tests", commands.format_verdict(v))
        self.assertNotIn("SARIF", pipeline.gate_from_verdict(v)[1])
        self.assertEqual(pipeline.gate_from_verdict(v)[0], "pass")
        pr = {"number": 7, "repo": self.root, "head_oid": self.git("rev-parse", "HEAD").strip()}
        self.assertTrue(board.inspect_here(self.repo, pr, "main", "main", record=False))
        self.assertEqual(pr["verdict"], "CLEAN")
        self.assertIn("test_price", board.sarif_notes(pr))

    def test_new_files_deletions_and_other_languages_are_not_parsed(self):
        self.git("rm", "-q", PATH)
        for name in ("test_new.py", "tests/fixtures/test_sample.py", "tests/cost.js", "app.py"):
            self.write(name, "invalid source\n")
        with mock.patch("foreman.weakened.compare") as compare:
            report = detector.scan_worktree(self.repo)
            compare.assert_not_called()
        self.assertEqual([f.rule for f in report.blockers], ["test-deleted"])
        self.assertFalse(report.notes)

    def test_unreadable_is_a_notice_and_a_deadline_still_stops_the_scan(self):
        self.write(PATH, LOOSE)
        with mock.patch.object(detector, "_MAX_UNTRACKED_BYTES", 2):
            report = detector.scan_worktree(self.repo)
        self.assertEqual([n.rule for n in report.notes], ["test-not-compared"])
        self.assertFalse(report.errors)
        diff = self.git("diff", "HEAD")
        with mock.patch.object(self.repo, "blob", side_effect=OSError):
            notes = []
            self.assertFalse(detector.findings_from_diff(diff, blob_text=self.repo.blob, notes=notes))
            self.assertEqual([n.rule for n in notes], ["test-not-compared"])
        with self.assertRaises(detector.GitTimeout):
            detector.findings_from_diff(diff, blob_text=self.repo.blob, deadline=0)

    def test_cli_error_is_still_distinct_from_a_blocker(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(detector.main(["missing-revision", "--repo", self.root]), 2)


class Notices(BoardCase):
    def test_remote_pr_and_merge_question_show_the_loss(self):
        self.github()
        self.write(PATH, BASE + "    assert in_stock()\n")
        self.commit("two checks")
        self.write(PATH, BASE)
        self.gh.add(["pr", "view", "7"], pr_view(7))
        self.gh.add(["pr", "diff", "7"], self.git("diff", "HEAD"))
        board.bind(FakeCtx(choice="cancel"))
        text = self.run_cmd("verdict 7")
        self.assertIn("test_price", text)
        self.assertIn("Python tests", text)
        self.assertNotIn("SARIF", text)
        self.run_cmd("merge 7")
        question = board._CTX.asked[0][0]
        self.assertIn("fewer checks: test_price", question)
        self.assertEqual(board._CTX.dispatched, [])

    def test_both_sources_keep_their_own_count(self):
        sarif = {"rule": "sarif:stale", "location": "r", "message": "stale"}
        note = {"rule": "test-gone", "location": PATH, "message": "tests gone: test_price"}
        text = board.sarif_notes({"sarif_notes": [sarif, sarif, note]})
        self.assertIn("SARIF: 2 note(s), not blocking", text)
        self.assertIn("Python tests: 1 note(s), not blocking", text)
        self.assertIn(note["message"], text)
