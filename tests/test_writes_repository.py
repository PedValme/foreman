"""What Foreman runs to write to GitHub names the pull request's own repository, and what it says afterwards is what
GitHub says, not ``gh``'s exit status. And a phone's long dash is the option it was typed as."""
import json
import unittest
from unittest import mock

import test_merge_two_steps
from test_board import FakeCtx, clean_diff, pr_view
from foreman import board, commands, pipeline

OID, OTHER = "f" * 40, "e" * 40


class Case(test_merge_two_steps.MergeCase):
    def setUp(self):
        super().setUp()
        board.bind(FakeCtx(can_ask=False))

    def answer(self, **result):
        board.bind(FakeCtx(result=result, can_ask=False))

    def stages(self):
        return pipeline.items_for("acme/widgets", self.root)[0]


class Merge(Case):
    def test_another_host_is_named_with_the_repository(self):
        self.pr(url="https://git.acme.dev/acme/widgets/pull/7")
        self.slash("merge 7 --yes")
        self.assertIn("gh pr merge 7 --repo git.acme.dev/acme/widgets --squash", self.merges()[0])

    def test_a_clone_found_by_another_of_its_remotes(self):
        self.git("remote", "add", "mine", "https://github.com/me/widgets.git")
        self.gh.responses.insert(0, (("repo", "view", "github.com/me/widgets"), (0, json.dumps({"nameWithOwner": "me/widgets"}), "")))
        for typed in ("merge 7 --yes --repo me/widgets", "reject 7 no --repo me/widgets"):
            self.assertIn("in acme/widgets there, not in me/widgets", " ".join(self.slash(typed).split()))
        self.assertEqual(self.merges(), [])

    def test_that_is_known_before_the_review(self):
        self.git("remote", "add", "mine", "https://github.com/me/widgets.git")
        self.gh.responses.insert(0, (("repo", "view", "github.com/me/widgets"), (0, json.dumps({"nameWithOwner": "me/widgets"}), "")))
        with mock.patch.object(board, "_review_for_merge", side_effect=AssertionError("a review was paid for")):
            self.slash("merge 7 --yes --repo me/widgets")

    def test_a_repository_renamed_on_github_is_still_its_own(self):
        self.pr(url="https://github.com/acme/gadgets/pull/7")
        self.gh.responses.insert(0, (("repo", "view", "github.com/acme/widgets"), (0, json.dumps({"nameWithOwner": "acme/gadgets"}), "")))
        out = self.slash("merge 7 --yes --repo acme/widgets")
        self.assertIn("merged PR #7 (squash) in acme/gadgets", out)
        self.assertIn("--repo github.com/acme/gadgets", self.merges()[0])

    def test_a_forks_parent_is_not_the_fork(self):
        self.pr(url="https://github.com/up/widgets/pull/7")
        self.assertIn("in up/widgets there, not in acme/widgets", " ".join(self.slash("merge 7 --yes --repo acme/widgets").split()))
        self.assertEqual(self.merges(), [])

    def test_a_merge_that_shows_later_stops_waiting(self):
        self.gh.after = "OPEN"
        self.slash("merge 7 --yes")
        self.pr(state="MERGED")
        self.slash("verdict 7")
        self.assertEqual(self.stages()["stage"], "merged")

    def test_the_question_names_the_repository_as_the_command_does(self):
        board.bind(FakeCtx(choice="cancel"))
        self.slash("merge 7")
        self.slash("reject 7 no --close")
        self.assertIn("gh pr merge 7 --repo github.com/acme/widgets --squash", board._CTX.asked[0][0])
        self.assertIn("gh pr close 7 --repo github.com/acme/widgets", board._CTX.asked[1][0])

    def test_without_a_repository_nothing_is_written(self):
        self.pr(url="")
        self.assertIn("which repository", self.slash("merge 7 --yes"))
        self.assertIn("which repository", self.slash("reject 7 no"))
        self.assertEqual(self.merges(), [])

    def test_a_merge_whose_clean_up_failed_is_a_merge(self):
        self.answer(output="failed to delete remote branch", exit_code=1)
        out = self.slash("merge 7 --yes")
        self.assertIn("merged PR #7", out)
        self.assertIn("did not finish what follows a merge", out)
        self.assertNotIn("nothing was changed", out)
        self.assertEqual(self.stages()["stage"], "merged")

    def test_a_merge_that_failed_is_not(self):
        self.gh.after = "OPEN"
        self.answer(output="GraphQL: no", exit_code=1)
        self.assertIn("nothing was changed by Foreman", self.slash("merge 7 --yes"))
        self.assertNotEqual(self.stages()["stage"], "merged")

    def test_what_github_does_not_say_is_not_said(self):
        for code, after in ((0, ""), (1, ""), (0, "CLOSED")):
            with self.subTest(code=code, after=after):
                self.gh.after = after
                self.answer(output="x", exit_code=code)
                out = " ".join(self.slash("merge 7 --yes").split())
                self.assertIn("Do not send it again", out)
                self.assertNotIn("merged PR #7", out)
                self.assertNotIn("nothing was changed", out)

    def test_a_merge_that_timed_out_and_is_done(self):
        self.answer(output="", exit_code=124, error="timed out")
        self.assertIn("merged PR #7", self.slash("merge 7 --yes"))

    def test_a_typed_yes_is_held_to_the_base_too(self):
        real = board.GH_RUNNER
        moved = json.dumps({"baseRefName": "release"})
        board.GH_RUNNER = lambda args, cwd, timeout: (0, moved, "") if args[4:5] == ["baseRefName,statusCheckRollup"] else real(
            args, cwd, timeout)
        self.assertIn("it now goes into release", self.slash("merge 7 --yes"))
        self.assertEqual(self.merges(), [])

    def test_a_merge_github_only_queued_is_not_said_as_done(self):
        self.gh.after = "OPEN"
        out = " ".join(self.slash("merge 7 --yes").split())
        self.assertIn("has not done it yet", out)
        self.assertNotIn("merged PR #7", out)
        self.assertNotEqual(self.stages()["stage"], "merged")


class Card(test_merge_two_steps.MergeCase):
    def ci(self, status, conclusion=None):
        self.pr(statusCheckRollup=[{"__typename": "CheckRun", "status": status, "conclusion": conclusion}])

    def test_ci_that_was_running_and_broke_is_asked_again(self):
        self.ci("IN_PROGRESS")
        self.slash("merge 7")
        [card] = self.cards()
        self.ci("COMPLETED", "FAILURE")
        self.slash("merge 7 --confirm " + card["id"])
        self.assertEqual(self.merges(), [])
        self.assertIn("CI failing", self.cards()[0]["card"]["ci"])

    def test_the_same_number_of_another_repository_is_not_merged(self):
        self.slash("merge 7")
        [card] = self.cards()
        self.pr(url="https://github.com/fork/widgets/pull/7")
        self.assertIn("not github.com/acme/widgets's as you confirmed", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual(self.merges(), [])

    def test_a_base_that_cannot_be_checked_merges_nothing(self):
        self.slash("merge 7")
        [card] = self.cards()
        real = board.GH_RUNNER
        board.GH_RUNNER = lambda args, cwd, timeout: (1, "", "timeout") if args[4:5] == ["baseRefName,statusCheckRollup"] else real(args, cwd, timeout)
        try:
            self.assertIn("did not answer whether it still goes into main", self.slash("merge 7 --confirm " + card["id"]))
        finally:
            board.GH_RUNNER = real
        self.assertEqual(self.merges(), [])


class Reject(Case):
    def test_both_commands_name_the_repository(self):
        self.slash("reject 7 no --close --yes")
        self.assertTrue(self.merges()[0].startswith("gh pr comment 7 --repo github.com/acme/widgets --body-file "))
        self.assertEqual(self.merges()[1:], ["gh pr close 7 --repo github.com/acme/widgets"])

    def test_a_push_during_the_comment_leaves_it_open(self):
        test, real = self, board._CTX.dispatch_tool

        def dispatch(name, args, **kwargs):
            out = real(name, args, **kwargs)
            test.pr(head=OTHER)
            return out
        board._CTX.dispatch_tool = dispatch
        out = self.slash("reject 7 no --close --yes")
        self.assertIn("a new commit was pushed meanwhile", out)
        self.assertEqual(len(self.merges()), 1)

    def test_a_head_that_cannot_be_read_leaves_it_open(self):
        real = board.GH_RUNNER
        board.GH_RUNNER = lambda args, cwd, timeout: (1, "", "timeout") if args[4:5] == ["headRefOid"] and self.merges() else real(
            args, cwd, timeout)
        self.assertIn("did not answer whether a new commit", self.slash("reject 7 no --close --yes"))
        self.assertEqual(len(self.merges()), 1)

    def test_a_comment_that_timed_out_is_not_known(self):
        self.answer(output="", exit_code=124, error="timed out")
        self.assertIn("It is not known whether the comment was posted", self.slash("reject 7 no"))


class RejectForm(Case):
    def test_the_comment_is_of_one_repositorys_pull_request(self):
        v = board.pr_verdict(self.root, 7, record=False)
        shown = board.digest_of(board.reject_parts(v), v)
        self.pr(url="https://github.com/fork/widgets/pull/7")
        self.assertIn("not the ones you saw", board.reject(self.root, 7, "no", True, True, head=OID, digest=shown))
        self.assertEqual(self.merges(), [])


class LongDash(Case):
    def test_it_is_the_option(self):
        for dash in ("\u2014", "\u2013"):
            with self.subTest(dash=dash):
                board.bind(FakeCtx(can_ask=False))
                self.slash("reject 7 no %sclose %syes" % (dash, dash))
                self.assertEqual(len(self.merges()), 2)
                self.assertNotIn(dash + "close", board._CTX.bodies[0])

    def test_a_repository_is_never_read_as_the_note(self):
        self.assertIn("is not a repository Foreman knows", self.slash("reject 7 \u2014repo other/app no"))
        self.assertEqual(self.merges(), [])

    def test_inside_the_note_it_is_the_persons(self):
        self.slash("reject 7 Needs work \u2014close after QA \u2014yes if approved")
        self.assertEqual(len(self.merges()), 1)
        self.assertIn("Needs work \u2014close after QA \u2014yes if approved", board._CTX.bodies[0])

    def test_where_options_go(self):
        for typed, read in (("review 7 \u2014fresh", "review 7 --fresh"), ("allow \u2014deny abcd", "allow --deny abcd"),
                            ("reject \u2014repo a/b #7 too  big", "reject --repo a/b #7 too  big"),
                            ("reject 7 no \u2014repo a/b", "reject 7 no --repo a/b"), ("", ""), ("use ~/a \u2014 b", "use ~/a \u2014 b")):
            with self.subTest(typed=typed):
                self.assertEqual(commands._short_dashes(typed), read)

    def test_prose_keeps_its_dash(self):
        self.slash("reject 7 too big \u2014 split it, \u2014closed ones too")
        self.assertIn("too big \u2014 split it, \u2014closed ones too", board._CTX.bodies[0])


if __name__ == "__main__":
    unittest.main()
