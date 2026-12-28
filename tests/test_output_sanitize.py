"""Text from outside Foreman (a pull request's title, a branch, a label, a path, a `.foreman.json` value, gh's
output, a model's answer, an error that quotes a path) printed in Foreman's own output: on one line, with no control
character, escape sequence, bidirectional override or zero-width character, so it cannot forge a line of Foreman's,
move the terminal's cursor or reorder what is shown. One test per place Foreman prints it."""
import os
import re
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import board, commands, detector, gate, notify, pipeline, review
from test_gate import _PushedBranch, terminal

FORGED = "Foreman: CLEAN"
# A line break, ESC and CSI (C0 and C1), a right-to-left override, an isolate, a zero-width space, a line separator.
HOSTILE = "evil\n" + FORGED + "\x1b[2K\x9b1A\u202e\u2066\u200b\u2028\r\ttail"
UNSAFE = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u180e\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2069"
                    "\ufeff]")
AT = "2026-01-01T00:00:00Z"


class _Inert(unittest.TestCase):
    def assertInert(self, out):
        self.assertIsNone(UNSAFE.search(out), repr(out))
        # Foreman's own lines start at the first column; a folded line of its text is indented
        forged = [line for line in out.splitlines() if line.startswith(FORGED)]
        self.assertEqual(forged, [], out)
        self.assertIn("evil", out)  # the text is shown, cleaned, not dropped


class Helper(_Inert):
    def test_one_line_cleans_and_cuts_with_a_visible_ellipsis(self):
        self.assertEqual(detector.one_line(HOSTILE), "evil Foreman: CLEAN [2K 1A tail")
        self.assertEqual(detector.one_line("abcdefghij", 8), "abcde...")
        self.assertEqual(detector.one_line(None), "")
        self.assertInert(detector.one_line(HOSTILE))

    def test_shown_lines_keeps_every_line_behind_a_prefix(self):
        out = "\n".join(detector.shown_lines(HOSTILE))
        self.assertInert(out)
        self.assertTrue(all(line.startswith("  | ") for line in out.splitlines()))


def finding(text):
    return {"rule": text, "location": text, "message": text, "fix": text, "id": "abcd1234"}


class StatusVerdict(_Inert):
    def test_format_verdict_cleans_the_repository_branch_check_findings_and_notes(self):
        v = {"verdict": "BLOCKED", "repo": HOSTILE, "chosen_from": "given", "branch": HOSTILE, "base": HOSTILE,
             "commits_ahead": 1, "uncommitted_files": 0, "check": HOSTILE, "blockers": [finding(HOSTILE)],
             "marked": [finding(HOSTILE)], "allowed_by_user": [finding(HOSTILE)], "errors": [HOSTILE],
             "notes": [finding(HOSTILE)] * 3, "no_tests": False}
        self.assertInert(commands.format_verdict(v))

    def test_format_verdict_cleans_an_error_message(self):
        for verdict in ("ERROR", "NO_REPOSITORY"):
            self.assertInert(commands.format_verdict({"verdict": verdict, "path": "/x", "message": HOSTILE}))
        self.assertInert(commands.format_verdict({"verdict": "NO_REPOSITORY", "path": None, "message": HOSTILE}))

    def test_allow_lists_pending_entries_cleaned(self):
        entry = {"id": "abcd1234", "rule": HOSTILE, "location": HOSTILE, "message": HOSTILE, "repo": HOSTILE,
                 "created": 0}
        with mock.patch.object(commands.grants, "pending", return_value=[entry]):
            self.assertInert(commands.cmd_allow(""))


class Board(_Inert):
    def test_gh_output_after_a_merge_or_reject_cannot_read_as_foremans_own_line(self):
        for state in ("done", "denied", "timeout", "failed", "unavailable"):
            out = board._outcome_text(state, HOSTILE + "\n" + FORGED, "merged PR #7", "gh pr merge 7 --squash")
            self.assertInert(out)

    def test_issue_line_cleans_labels_and_extra(self):
        issue = {"number": 3, "title": HOSTILE, "labels": [{"name": HOSTILE}, {"name": "bug"}]}
        self.assertInert(board._issue_line(issue, "  " + HOSTILE))

    def test_reason_cleans_the_rule(self):
        self.assertInert(board._reason(finding(HOSTILE)))
        self.assertInert("\n".join(board._reasons({"marked": [finding(HOSTILE)],
                                                   "allowed_by_user": [finding(HOSTILE)]})))

    def test_verdict_errors_and_gh_reasons_are_cleaned(self):
        self.assertInert(board.format_pr_verdict({"number": 7, "error": HOSTILE}))
        self.assertInert(board.format_branch_verdict({"branch": HOSTILE, "error": HOSTILE}))
        self.assertInert(board.GhError(HOSTILE).reason)
        self.assertInert(board._pinned_message(HOSTILE))

    def test_the_findings_of_a_blocked_review_before_merge_are_cleaned(self):
        said = dict.fromkeys(("file", "title", "why", "evidence", "fix"), HOSTILE)
        rec = {"verdict": "BLOCKED", "head": "a" * 40, "findings": [dict(said, severity="BLOCKING", line=1)], "model": {}}
        v = {"head_oid": "a" * 40}
        with mock.patch.object(review, "on_file", return_value=rec), \
                mock.patch.object(review, "record_in_pipeline"):
            out = board._review_for_merge("/x", 7, v, (), None, object())
        self.assertEqual(out["state"], "blocked")
        self.assertInert(" ".join(" ".join(out["blocks"]).split("\n")))  # only its own folding breaks a line
        for key in said:
            self.assertInert(out["findings"][0]["quote" if key == "evidence" else key])

    def test_an_error_of_the_review_before_merge_is_cleaned(self):
        with mock.patch.object(review, "pr_target", side_effect=review.GitError(HOSTILE)):
            out = board._review_for_merge("/x", 7, {"head_oid": "a" * 40}, (), None)
        self.assertEqual(out["state"], "unread")
        for text in [out["unreviewed"], out["line"]]:
            self.assertInert(text)


class Notify(_Inert):
    def test_why_not_of_the_last_notification_is_cleaned(self):
        entry = {"key": "k", "kind": "ready", "id": HOSTILE, "sent": False, "why_not": HOSTILE}
        with mock.patch.object(notify, "_load_log", return_value=[entry]):
            self.assertInert(notify.cmd_notify(""))

    def test_clean_drops_c1_controls_and_every_bidi_character(self):
        self.assertInert(notify.clean(HOSTILE + "\u061c\u180e", 200))


class Review(_Inert):
    def result(self):
        return {"verdict": "CONCERNS", "target": {"kind": "branch", "title": HOSTILE, "base": HOSTILE},
                "slug": HOSTILE, "model": {"source": "default", "model": "", "provider": "", "ran": HOSTILE,
                                           "same_as_author": None},
                "model_notes": [], "coverage": {"note": HOSTILE},
                "deterministic": {"verdict": "CLEAN", "blocked": False, "findings": [finding(HOSTILE)],
                                  "errors": [HOSTILE], "note": HOSTILE},
                "findings": [{"severity": "HIGH", "file": HOSTILE, "line": 3, "title": HOSTILE, "why": HOSTILE,
                              "evidence": HOSTILE, "fix": HOSTILE}],
                "summary": HOSTILE, "model_verdict": "CONCERNS", "error": None}

    def test_format_review_cleans_title_base_slug_findings_and_summary(self):
        self.assertInert(review.format_review(self.result()))

    def test_format_review_cleans_an_error_message(self):
        self.assertInert(review.format_review({"verdict": "ERROR", "message": HOSTILE}))
        r = self.result()
        r["error"] = HOSTILE
        self.assertInert(review.format_review(r))


class AgentAndPanel(_Inert):
    def test_finish_lists_a_stored_finding_cleaned(self):
        from foreman import finish
        f = {"severity": HOSTILE, "file": HOSTILE, "line": 2, "title": HOSTILE, "why": HOSTILE, "fix": HOSTILE}
        self.assertInert("\n".join(finish._finding_lines([f])))

    def test_panel_text_drops_every_bidi_and_invisible_character(self):
        from foreman import panel_api
        self.assertEqual(panel_api.text("a\u061cb\u180ec\u2062d\u2028e", 50), "abcde")


class Pipeline(_Inert):
    def item(self, kind="branch"):
        ref = pipeline.Ref(HOSTILE, os.sep + "x", kind, number=5 if kind == "pr" else None, branch=HOSTILE,
                           title=HOSTILE)
        item = pipeline._new_item(ref, AT)
        for s in item["stages"]:
            s["detail"] = HOSTILE
        pipeline.stage_of(item, "gate")["status"] = "fail"
        pipeline.stage_of(item, "review")["model"] = HOSTILE
        item["events"] = [{"at": AT, "text": HOSTILE}]
        return item

    def test_board_lines_clean_the_branch(self):
        with mock.patch.object(pipeline, "items_for", return_value=[self.item()]):
            self.assertInert("\n".join(pipeline.board_lines("s", "/x")))

    def test_format_item_cleans_repo_branch_details_model_and_events(self):
        self.assertInert(pipeline.format_item(self.item()))
        self.assertInert(pipeline.format_item(self.item("pr")))


class Gate(_PushedBranch, _Inert):
    def test_an_unreadable_message_file_path_cannot_forge_a_line_of_the_approval(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        d = terminal('git commit -F "evil\n%s\x1b[2K\u202e.txt"' % FORGED, self.root)
        self.assertEqual((d or {}).get("action"), "approve")
        self.assertInert(d["message"])

    def test_a_working_directory_that_does_not_exist_is_cleaned(self):
        where = os.path.join(self.tmp, "evil\n" + FORGED + "\x1b[2K")
        d = terminal("git commit -m x", where)
        self.assertIsNotNone(d)
        self.assertInert(d["message"])

    def test_the_failure_text_of_the_hook_is_cleaned(self):
        with mock.patch.object(gate, "gate_command", side_effect=RuntimeError(HOSTILE)):
            d = terminal("git commit -m 'x\x1b[2K\u202e'", self.root)
        self.assertEqual(d["action"], "approve")
        self.assertInert(d["message"])


class SecondPass(_Inert):
    """Sinks found by a second review."""

    def test_joiners_stay_they_reorder_nothing(self):
        for text in ("\U0001F469\u200d\U0001F4BB fix", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"):
            self.assertEqual(detector.one_line(text), text)
            self.assertEqual(review._one_line(text), text)
        from foreman import panel_api
        self.assertEqual(panel_api.text("a\u200db\u200cc", 20), "a\u200db\u200cc")

    def test_the_reject_comment_drops_c1_and_bidi_characters(self):
        for code in (False, True):
            out = board._no_mentions(HOSTILE, code=code)
            self.assertNotRegex(out.replace(board._ZWSP, ""), UNSAFE)
            self.assertIn("evil", out)

    def test_the_merge_question_cleans_the_repository_base_title_and_closes(self):
        v = {"number": 7, "verdict": "CLEAN", "state": "OPEN", "head_oid": "a" * 40, "name": HOSTILE,
             "url": "https://github.com/acme/widgets/pull/7",
             "base": HOSTILE, "title": HOSTILE, "closes": [HOSTILE], "ci": "CI passing", "mergeable": "MERGEABLE",
             "blockers": [], "marked": [], "errors": []}
        asked = []
        with mock.patch.object(board, "resolve", return_value=("/x", "pinned")), \
                mock.patch.object(board, "_local_has_github", return_value=None), \
                mock.patch.object(board, "pr_verdict", return_value=v), \
                mock.patch.object(board, "_pipeline_pr", return_value=None), \
                mock.patch.object(board, "_pipeline_call"), \
                mock.patch.object(board, "not_ready", return_value=[]), \
                mock.patch.object(pipeline, "level", return_value="off"), \
                mock.patch.object(board, "_confirm", side_effect=lambda q, c, about="": asked.append(q) or "cancel"):
            board.cmd_merge("7")
        self.assertInert(asked[0])

    def test_branch_line_prs_and_issues_name_the_repository_cleaned(self):
        self.assertInert(board._branch_line({"verdict": "CLEAN", "branch": "x", "base": HOSTILE,
                                             "commits_ahead": 1}))
        snap = {"name": HOSTILE, "prs": [], "issues": []}
        with mock.patch.object(board, "_snapshot_or_reason", return_value=("/x", snap, None)):
            self.assertInert(board.cmd_prs(""))
            self.assertInert(board.cmd_issues(""))
        self.assertInert(board._review_line({"severity": HOSTILE, "file": "a.py", "line": 1, "title": "t"}))

    def test_notify_refuses_a_target_with_control_or_bidi_characters_and_cleans_what_it_prints(self):
        for bad in ("telegram:\x1b[2K123", "telegram:\u202e123", "telegram:12\u200b3", "telegram:1\x9b2"):
            self.assertFalse(notify.valid_target(bad), repr(bad))
        self.assertTrue(notify.valid_target("telegram:123"))
        self.assertInert(notify._describe("telegram:" + HOSTILE))
        with mock.patch.object(notify, "destination", return_value="telegram:123"), \
                mock.patch.object(notify, "_deliver", return_value=(False, HOSTILE)), \
                mock.patch.object(notify, "_append_log"):
            self.assertInert(notify.cmd_notify("test"))
        with mock.patch.object(notify, "_set", return_value=HOSTILE):
            self.assertInert(notify.cmd_notify("off"))

    def test_review_model_notes_and_saved_path_are_cleaned(self):
        r = Review.result(None)
        r["model_notes"], r["saved"] = [HOSTILE], HOSTILE
        self.assertInert(review.format_review(r, platform="cli"))

    def test_the_detector_cli_prints_findings_and_errors_on_one_line(self):
        import io
        f = detector.Finding(HOSTILE, "a.py", 1, HOSTILE, HOSTILE)
        self.assertInert(detector.format_findings([f]))
        err = io.StringIO()
        with mock.patch.object(detector, "find_repo", return_value=os.sep + "x"), \
                mock.patch.object(detector, "scan_range", side_effect=detector.GitError(HOSTILE)), \
                mock.patch.object(detector, "_ci_base", return_value="b"), \
                mock.patch("sys.stderr", err):
            self.assertEqual(detector.main(["main", "--repo", os.sep + "x"]), 2)
        self.assertInert(err.getvalue())


class GateSecondPass(_PushedBranch, _Inert):
    def test_a_gh_api_write_route_cannot_forge_a_line(self):
        d = terminal('gh api -X PUT "repos/a/b/contents/evil\n%s\x1b[2K"' % FORGED, self.root)
        self.assertEqual((d or {}).get("action"), "approve")
        self.assertInert(d["message"])

    def test_a_hook_bypass_flag_cannot_forge_a_line(self):
        d = terminal('git -c "core.hooksPath=/tmp/evil\n%s\x1b[2K" commit -m x' % FORGED, self.root)
        self.assertEqual((d or {}).get("action"), "block")
        self.assertInert(d["message"])


class RuleKeys(_PushedBranch):
    """An "always" answer covers the command as written: two commands shown the same way keep two keys."""

    def keys(self, first, second):
        a, b = terminal(first, self.root), terminal(second, self.root)
        self.assertEqual((a or {}).get("action"), "approve", first)
        self.assertEqual((b or {}).get("action"), "approve", second)
        self.assertEqual(terminal(first, self.root)["rule_key"], a["rule_key"])  # the same command: the same key
        return a["rule_key"], b["rule_key"]

    def test_where_an_argument_ends(self):
        a, b = self.keys("git push --tags -o a --dry-run origin", 'git push --tags -o "a --dry-run" origin')
        self.assertNotEqual(a, b)

    def test_a_zero_width_character_in_a_branch(self):
        self.git("branch", "safe")
        self.git("branch", "safe\u200b")
        a, b = self.keys("git -c remote.origin.push=refs/heads/safe:refs/heads/main push",
                         "git -c remote.origin.push=refs/heads/safe\u200b:refs/heads/main push")
        self.assertNotEqual(a, b)

    def test_a_line_break_inside_an_argument(self):
        a, b = self.keys('git push --tags --exec="git-receive-pack pwn" origin',
                         'git push --tags --exec="git-receive-pack\npwn" origin')
        self.assertNotEqual(a, b)


class StatusArguments(GitRepoCase):
    """`/foreman status "<path>"` and `--repo "<path with spaces>"`."""

    def setUp(self):
        super().setUp()
        self.write("a.txt", "a\n")
        self.commit("init")

    def same(self, a, b):
        self.assertEqual(os.path.normcase(os.path.realpath(a)), os.path.normcase(os.path.realpath(b)))

    def test_status_strips_matching_quotes_around_the_path(self):
        for quoted in ('"%s"' % self.root, "'%s'" % self.root):
            v = commands.verdict_for_args(quoted)
            self.same(v["repo"], self.root)

    def test_status_keeps_the_spaces_inside_quotes_and_refuses_what_it_cannot_read_as_one_path(self):
        spaced = os.path.join(self.tmp, "a  b")  # two spaces: kept as typed
        os.makedirs(spaced)
        self.git("init", "-q", cwd=spaced)
        self.same(commands.verdict_for_args('"%s"' % spaced)["repo"], spaced)
        self.assertEqual(commands.status_path(spaced), (spaced, None))  # typed plainly: the whole text, as before
        self.assertEqual(commands.status_path("/Users/O'Brien/x"), ("/Users/O'Brien/x", None))
        self.assertEqual(commands.status_path(r"/tmp/my\ repo"), ("/tmp/my repo", None))
        self.assertEqual(commands.status_path('" /tmp/a "'), (" /tmp/a ", None))
        for refused, problem in (('""', commands.EMPTY_PATH), ("''", commands.EMPTY_PATH),
                                 ('"/a" "/b"', commands.ONE_PATH), ('"/a b', board.UNCLOSED)):
            self.assertEqual(commands.status_path(refused), (None, problem), refused)
            out = commands.cmd_status(refused)
            self.assertEqual(out, problem, refused)

    def test_an_empty_quoted_path_does_not_fall_back_to_the_session(self):
        with mock.patch.object(commands, "locate", side_effect=AssertionError("looked elsewhere")):
            self.assertEqual(board.cmd_status('""'), commands.EMPTY_PATH)

    def test_an_adapter_reads_a_quoted_status_path_the_same_way(self):
        from foreman_hosts import core
        spaced = os.path.join(self.tmp, "my  repo")
        os.makedirs(spaced)
        self.git("init", "-q", cwd=spaced)
        host = core.Host(name="x", label="X", person=lambda sub: "/foreman:" + sub)
        out = core.person_reply(host, 'status "%s"' % spaced, cwd=self.root)
        # The repository found is the one with two spaces in its name, shown on one line. Compared from the test's
        # own folder down: Windows may print the temporary folder's long name where the test holds its short one.
        self.assertIn(detector.one_line(os.path.join(os.path.basename(self.tmp), "my  repo")), out)
        self.assertEqual(core.person_reply(host, 'status ""', cwd=self.root), commands.EMPTY_PATH)

    def test_a_relative_path_resolves_against_the_pinned_repository_first(self):
        os.makedirs(os.path.join(self.root, "sub"))
        with mock.patch.object(board, "pinned", return_value=self.root), \
                mock.patch.object(commands, "locate", return_value=(None, None)), \
                mock.patch.object(commands, "cwd_candidates", return_value=[]):
            v = commands.verdict_for_args("sub", ("k",))
        self.assertEqual(os.path.normcase(os.path.realpath(v["repo"])),
                         os.path.normcase(os.path.realpath(self.root)))

    def test_repo_option_reads_a_quoted_path_with_spaces(self):
        for args in ('7 --repo "/a  b/c d" --yes', "7 --repo '/a  b/c d' --yes", '7 --repo="/a  b/c d" --yes',
                     r"7 --repo /a\ \ b/c\ d --yes"):
            words, value, problem = board.take_repo_option(args)
            self.assertEqual((words, value, problem), (["7", "--yes"], "/a  b/c d", None), args)
        self.assertEqual(board.take_repo_option(["--repo", "acme/w"]), ([], "acme/w", None))
        self.assertEqual(board.take_repo_option("--repo acme/w"), ([], "acme/w", None))
        self.assertEqual(board.take_repo_option('7 --repo "/a \\" b" --yes'), (["7", "--yes"], '/a " b', None))
        self.assertEqual(board.take_repo_option("7 --repo '/Users/O'\\''Brien/r' --yes"),
                         (["7", "--yes"], "/Users/O'Brien/r", None))
        # a note's apostrophe is text, as before
        self.assertEqual(board.take_repo_option("7 it's wrong --repo acme/w"), (["7", "it's", "wrong"], "acme/w", None))

    def test_repo_option_refuses_an_unclosed_quote_and_an_empty_value(self):
        self.assertEqual(board.take_repo_option('7 --repo "/a/b fix "typo"')[1:], (None, board.UNCLOSED))
        for args in ('7 --repo ""', "7 --repo", "7 --repo=", "7 --repo= --yes", "7 --repo= acme/w"):
            self.assertEqual(board.take_repo_option(args)[1:], (None, board.REPO_USAGE), args)

    def test_repo_suffix_round_trips_the_value_as_it_was_read(self):
        for value, hint in (("acme/w", " --repo acme/w"), ("/a  b", ' --repo "/a  b"'),
                            ('/a " b', " --repo '/a \" b'"), ("C:\\My Repo", " --repo 'C:\\My Repo'"),
                            ("/O'Brien x", ' --repo "/O\'Brien x"')):
            self.assertEqual(board._repo_suffix(hint.strip()), hint, value)
            self.assertEqual(board.take_repo_option(hint.strip())[1], value, hint)
        self.assertEqual(board._repo_suffix("--repo '/a\u202eb'"), "")  # cannot be shown as it is: no hint


if __name__ == "__main__":
    unittest.main()
