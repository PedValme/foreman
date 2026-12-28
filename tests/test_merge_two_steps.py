"""A merge in Desktop: the check first, then a card held to one commit, answered once. What was confirmed
is what is merged, or nothing."""
import json
import os
import threading
import time
import types
import unittest
from unittest import mock

from test_board import BoardCase, FakeCtx, KEYS, clean_diff, diff_adding_skip, pr_item, pr_view
from foreman import board, commands, panel_api, pipeline, review, running

OID, OTHER = "f" * 40, "e" * 40


class Window(FakeCtx):
    def session_viewers(self):
        return [{"kind": "desktop"}]


class MergeCase(BoardCase):
    def setUp(self):
        super().setUp()
        self._grace = (running.GRACE_SECONDS, running.SLOW_GRACE_SECONDS)
        running.GRACE_SECONDS = running.SLOW_GRACE_SECONDS = 60
        for held in (running._cards, running._jobs, board._merging):
            held.clear()
        board.bind(Window())
        self.github()
        self.pr()

    def tearDown(self):
        running.GRACE_SECONDS, running.SLOW_GRACE_SECONDS = self._grace
        for held in (running._cards, running._jobs, board._merging):
            held.clear()
        super().tearDown()

    def pr(self, number=7, **changes):
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][:3] != ("pr", "view", str(number))]
        view = pr_view(number, head=changes.pop("head", OID))
        view.update(changes)
        self.gh.add(["pr", "view", str(number)], view)
        self.gh.add(["pr", "diff", str(number)], clean_diff())

    def slash(self, text):
        return commands.handle_slash(text, session_key=KEYS[0], platform="local")

    def cards(self):
        return [r for r in panel_api.read_commands(running._dir()) if r["state"] == "confirm"]

    def merges(self):
        return [a["command"] for _name, a in board._CTX.dispatched]


class TwoSteps(MergeCase):
    # ─── the card ────────────────────────────────────────────────────────────

    def test_the_first_step_merges_nothing_and_shows_the_exact_commit(self):
        out = self.slash("merge 7 --rebase")
        self.assertEqual((self.merges(), board._CTX.asked), ([], []))
        [card] = self.cards()
        self.assertIn("/foreman merge 7 --confirm " + card["id"], out)
        self.assertEqual({k: card["card"][k] for k in ("number", "head", "method", "base", "title", "unreviewed")},
                         {"number": 7, "head": OID, "method": "rebase", "base": "main", "title": "Change things", "unreviewed": ""})
        self.assertFalse(card["read"])

    def test_confirming_merges_that_commit_once(self):
        self.slash("merge 7")
        [card] = self.cards()
        out = self.slash("merge 7 --confirm " + card["id"])
        self.assertIn("merged PR #7", out)
        self.assertEqual(self.merges(), ["gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch --match-head-commit " + OID])
        self.assertEqual(self.cards(), [])
        self.assertIn("no longer open", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual(len(self.merges()), 1)

    def test_a_push_in_between_merges_nothing(self):
        self.slash("merge 7")
        [card] = self.cards()
        self.pr(head=OTHER)
        out = self.slash("merge 7 --confirm " + card["id"])
        self.assertIn("its head is now eeeeeee, not the fffffff you confirmed", out)
        self.assertEqual(self.merges(), [])

    def test_everything_is_checked_again(self):
        for change, said in (({"isDraft": True}, "it is a draft"), ({"mergeable": "CONFLICTING"}, "conflicts"),
                             ({"state": "MERGED"}, "nothing to merge")):
            with self.subTest(change=change):
                self.pr()
                self.slash("merge 7")
                [card] = self.cards()
                self.pr(**change)
                self.assertIn(said, " ".join(self.slash("merge 7 --confirm " + card["id"]).split()))
        self.assertEqual(self.merges(), [])

    def test_another_base_is_not_what_was_confirmed(self):
        self.git("branch", "feature-a")
        self.pr(baseRefName="feature-a")
        self.slash("merge 7")
        [card] = self.cards()
        self.assertEqual(card["card"]["base"], "feature-a")
        self.pr(baseRefName="main")  # GitHub retargets it when the branch below it is merged and deleted
        self.assertIn("it now goes into main, not into the feature-a you confirmed", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual(self.merges(), [])

    def test_nor_when_it_changes_while_the_confirmed_merge_works(self):
        self.slash("merge 7")
        [card] = self.cards()
        real = board._merge_queue

        def slow(*args):
            self.pr(baseRefName="other")
            return real(*args)
        board._merge_queue = slow
        try:
            self.assertIn("it now goes into other", self.slash("merge 7 --confirm " + card["id"]))
        finally:
            board._merge_queue = real
        self.assertEqual(self.merges(), [])

    def test_nor_when_only_the_missing_review_is_asked_about(self):
        pipeline.SETTINGS_OVERRIDE = {"auto_review": "merge"}

        def pick(_choices):
            self.pr(baseRefName="other")
            return "merge"
        board.bind(FakeCtx(choice=pick))
        self.assertIn("it now goes into other", self.slash("merge 7 --yes"))
        self.assertEqual(self.merges(), [])

    def test_a_merge_typed_instead_leaves_no_card(self):
        self.slash("merge 7")
        self.assertIn("merged PR #7", self.slash("merge 7 --yes --head " + OID[:12]))
        self.assertEqual((self.cards(), running._cards), ([], {}))

    def test_an_answer_after_the_merge_began_says_so(self):
        self.slash("merge 7")
        [card] = self.cards()
        self.assertIsNotNone(running.take_card(card["id"], KEYS))
        board._merging.add((board._same_place(self.root), 7))
        self.assertIn("already under way", self.slash("merge 7 --cancel " + card["id"]))

    def test_what_to_type_next_names_the_repository_that_was_named(self):
        self.slash("merge 7 --repo acme/widgets")
        [card] = self.cards()
        self.pr(head=OTHER)
        self.assertIn("`/foreman merge 7 --repo acme/widgets`", self.slash("merge 7 --confirm " + card["id"]))

    def test_a_card_that_expired_says_that_nothing_was_merged(self):
        self.slash("merge 7")
        [card] = self.cards()
        running._cards[card["id"]].asked -= running.CHOICE_SECONDS + 1
        record = next(r for r in running.records() if r["id"] == card["id"])
        record["finished"] -= running.CHOICE_SECONDS + 1
        record["started"] -= running.CHOICE_SECONDS + 1
        running._save(record)
        [shown] = panel_api.read_commands(running._dir())
        self.assertEqual((shown["state"], shown["card"], shown["read"]), ("done", None, False))
        self.assertIn("merged nothing", shown["headline"])
        self.assertIn("merged nothing", running.cmd_result(card["id"], KEYS))

    def test_nor_in_a_terminal_while_the_question_waits(self):
        def pick(_choices):
            self.pr(baseRefName="other")
            return "merge"
        board.bind(FakeCtx(choice=pick))
        self.assertIn("it now goes into other", self.slash("merge 7"))
        self.assertEqual(self.merges(), [])

    def test_a_test_switched_off_in_between_is_refused(self):
        self.slash("merge 7")
        [card] = self.cards()
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][:3] != ("pr", "diff", "7")]
        self.gh.add(["pr", "diff", "7"], diff_adding_skip())
        self.assertIn("it is BLOCKED", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual(self.merges(), [])

    def test_ci_that_broke_in_between_is_asked_again(self):
        def ci(conclusion):
            self.pr(statusCheckRollup=[{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": conclusion}])
        ci("SUCCESS")
        self.slash("merge 7")
        [card] = self.cards()
        ci("FAILURE")
        self.slash("merge 7 --confirm " + card["id"])
        self.assertEqual(self.merges(), [])
        [again] = self.cards()
        self.assertIn("CI failing", again["card"]["ci"])
        self.assertIn("merged PR #7", self.slash("merge 7 --confirm " + again["id"]))  # known and confirmed: CI never decides

    def test_cancel(self):
        self.slash("merge 7")
        [card] = self.cards()
        self.assertIn("cancelled", self.slash("merge 7 --cancel " + card["id"]))
        self.assertIn("no longer open", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual((self.merges(), self.cards()), ([], []))

    def test_a_card_is_not_another_pull_requests_nor_an_older_ones(self):
        self.pr(8)
        self.slash("merge 7")
        [old] = self.cards()
        self.assertIn("for another pull request, so this answer merged nothing", self.slash("merge 8 --confirm " + old["id"]))
        self.assertEqual([c["id"] for c in self.cards()], [old["id"]])  # still there to answer
        self.slash("merge 7")
        [first] = self.cards()
        self.slash("merge 7 --rebase")
        [second] = self.cards()  # one pull request, one decision
        self.assertIn("no longer open", self.slash("merge 7 --confirm " + first["id"]))
        running._cards[second["id"]].asked -= running.CHOICE_SECONDS + 1
        self.assertIn("no longer open", self.slash("merge 7 --confirm " + second["id"]))
        self.assertEqual(self.merges(), [])

    def test_a_forgotten_card_confirms_nothing(self):
        self.slash("merge 7")
        [card] = self.cards()
        running._cards.clear()  # a reload; the record on disk stays
        self.assertIn("no longer open", self.slash("merge 7 --confirm " + card["id"]))
        self.assertEqual((self.merges(), self.cards()), ([], []))

    # ─── the review that could not run ───────────────────────────────────────

    def test_without_a_review_only_a_card_that_said_so_merges(self):
        pipeline.SETTINGS_OVERRIDE = {"auto_review": "merge"}  # no model here: the review cannot run
        out = self.slash("merge 7 --yes")
        self.assertEqual(self.merges(), [])
        self.assertNotIn("--yes --head", out)
        [card] = self.cards()
        self.assertEqual((card["card"]["review"]["state"], card["card"]["review"]["first"]), ("none", True))
        typed = "merge 7 --confirm " + card["id"]
        self.assertIn("/foreman " + typed, out)  # the way through where the panel is off
        self.assertIn("merged PR #7", self.slash(typed))

    def test_a_card_that_said_reviewed_does_not_cover_a_review_that_is_gone_later(self):
        pipeline.SETTINGS_OVERRIDE = {"auto_review": "merge"}
        with mock.patch.object(review, "on_file", return_value={"verdict": "PASS", "findings": [], "head": OID}):
            self.slash("merge 7")
        [card] = self.cards()
        self.assertEqual(card["card"]["review"]["state"], "passed")
        self.slash("merge 7 --confirm " + card["id"])
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.cards()[0]["card"]["review"]["state"], "none")

    # ─── typed, on any surface ───────────────────────────────────────────────

    def test_a_typed_merge_can_be_held_to_a_commit(self):
        self.assertIn("not the eeeeeee you confirmed", self.slash("merge 7 --yes --head " + OTHER[:7]))
        self.assertEqual(self.merges(), [])
        self.assertIn("merged PR #7", self.slash("merge 7 --yes --head " + OID[:12]))
        for bad in ("--head", "--head zzzzzzz", "--head fff", "--head --yes"):
            self.assertIn("Usage", self.slash("merge 7 " + bad))

    def test_github_is_asked_again_while_it_does_not_know(self):
        answers = ["UNKNOWN", "UNKNOWN", "MERGEABLE"]
        real = board.GH_RUNNER

        def gh(args, cwd, timeout):
            if args[:3] == ["pr", "view", "7"] and args[4] != "state":
                view = pr_view(7)
                view["mergeable"] = answers.pop(0) if len(answers) > 1 else answers[0]
                return 0, json.dumps(view), ""
            return real(args, cwd, timeout)
        board.GH_RUNNER = gh
        self.assertIn("merged PR #7", self.slash("merge 7 --yes"))
        answers[:] = ["UNKNOWN"]
        self.assertIn("still working out", " ".join(self.slash("merge 7 --yes").split()))

    def test_a_merge_queue_is_refused(self):
        self.gh.add(["api", "repos/acme/widgets/rules/branches/main"], [{"type": "pull_request"}, {"type": "merge_queue"}])
        self.assertIn("merges through a queue", " ".join(self.slash("merge 7 --yes").split()))
        self.assertEqual(self.merges(), [])

    UNKNOWN = "could not check whether main has a merge queue"

    def rules(self, answer=None):
        """What GitHub says of the base branch's rules; nothing (the call fails) without ``answer``."""
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][0] != "api"]
        if answer is not None:
            self.gh.add(["api", "repos/acme/widgets/rules/branches/main"], answer)

    def test_a_queue_github_does_not_tell_of_is_said_on_the_card(self):
        for answer in (None, {"message": "Not Found"}):
            with self.subTest(answer=answer):
                self.rules(answer)
                out = self.slash("merge 7")
                [card] = self.cards()
                self.assertIn(self.UNKNOWN, card["card"]["late"])
                self.assertIn("GitHub may merge this later, on its own", out)
        self.assertNotIn(self.UNKNOWN, " ".join(self.slash("merge 7 --confirm " + card["id"]).split()))  # said already
        self.assertEqual(len(self.merges()), 1)

    def test_and_in_the_question_a_terminal_or_a_phone_asks(self):
        class Phone(FakeCtx):
            def session_viewers(self):
                return [{"kind": "mobile"}]
        for ctx in (FakeCtx(choice="cancel"), Phone(choice="cancel")):
            board.bind(ctx)
            self.slash("merge 7")
            self.assertIn(self.UNKNOWN, ctx.asked[0][0])

    def test_and_in_the_reply_where_nothing_is_asked(self):
        out = " ".join(self.slash("merge 7 --yes").split())
        self.assertIn(self.UNKNOWN, out)
        self.assertIn("merged PR #7", out)
        self.gh.after = "OPEN"  # it was only armed
        out = " ".join(self.slash("merge 7 --yes").split())
        self.assertIn(self.UNKNOWN, out)
        self.assertNotIn("merged PR #7", out)

    def test_and_where_nobody_can_answer_and_the_command_is_typed_again(self):
        self.rules()
        board.bind(FakeCtx(choice=None))
        out = " ".join(self.slash("merge 7").split())
        self.assertIn(self.UNKNOWN, out)
        self.assertIn("--yes", out)
        self.assertEqual(self.merges(), [])

    def test_a_base_without_a_queue_says_nothing_of_it(self):
        self.rules([{"type": "pull_request"}])
        self.assertNotIn("merge queue", self.slash("merge 7"))
        self.assertEqual(self.cards()[0]["card"]["late"], "")
        self.assertNotIn("merge queue", self.slash("merge 7 --yes"))

    def test_one_merge_of_a_pull_request_at_a_time(self):
        board._merging.add((board._same_place(self.root), 7))
        self.assertIn("already working on the merge", self.slash("merge 7 --yes"))
        self.assertEqual(self.merges(), [])
        board._merging.clear()
        self.slash("merge 7")
        [card] = self.cards()
        board._merging.add((board._same_place(self.root), 7))
        self.assertIn("already working", self.slash("merge 7 --confirm " + card["id"]))
        board._merging.clear()
        self.assertIn("merged PR #7", self.slash("merge 7 --confirm " + card["id"]))  # "wait" did not spend the card
        self.assertEqual(board._merging, set())

    def test_the_turn_is_given_back_when_a_merge_breaks(self):
        real, board.pr_verdict = board.pr_verdict, lambda *a: 1 / 0
        try:
            with self.assertLogs("foreman", "WARNING"):
                self.assertIn("ZeroDivisionError", self.slash("merge 7 --yes"))
        finally:
            board.pr_verdict = real
        self.assertEqual(board._merging, set())

    def test_a_card_nobody_can_answer_does_not_hide_a_later_result(self):
        self.slash("merge 7")
        [card] = self.cards()
        record = next(r for r in running.records() if r["id"] == card["id"])
        record["background"] = True
        running._save(record)
        self.assertIn("Merge PR #7", running.cmd_result("", KEYS))
        running._cards.clear()
        self.assertIn("no command", running.cmd_result("", KEYS))

    def test_without_a_number(self):
        def listing(*prs):
            self.gh.responses[:] = [r for r in self.gh.responses if r[0][:2] != ("pr", "list")]
            self.gh.add(["pr", "list"], list(prs))
        seven, eight, mine = pr_item(7, "Seven", "a"), pr_item(8, "Eight", "b"), pr_item(7, "Mine", "main")
        listing(seven)
        self.slash("merge")
        self.assertEqual([c["card"]["number"] for c in self.cards()], [7])
        listing(mine, eight)  # the branch's own
        self.assertIn("PR #7", self.slash("merge --rebase"))
        listing(seven, eight)
        out = self.slash("merge")
        self.assertIn("/foreman merge 8   Eight", out)
        listing(dict(mine, isCrossRepository=True), eight)  # a fork's own main is not this branch
        self.assertIn("several pull requests", self.slash("merge"))
        listing()
        self.assertIn("no open pull request", self.slash("merge"))
        listing(seven)
        self.assertIn("Usage", self.slash("merge --yes"))  # never confirmed for one it chose itself
        self.assertEqual(self.merges(), [])

    def test_the_pane_can_name_the_chats_repository_though_nobody_used_it_yet(self):
        with open(board._store_path(), encoding="utf-8") as fh:
            store = json.load(fh)
        store["recent"] = []
        with open(board._store_path(), "w", encoding="utf-8") as fh:
            json.dump(store, fh)
        self.slash("merge 7 --repo acme/widgets")
        self.assertEqual(len(self.cards()), 1)

    def test_a_worktree_of_a_known_repository_is_the_chats_own(self):
        tree = os.path.join(self.tmp, "tree")
        self.git("worktree", "add", "-q", "-b", "side", tree)
        board.remember(self.root)
        root, problem = board.known_repository("acme/widgets", tree)
        self.assertEqual((root, problem), (tree, None))
        self.assertEqual(board.known_repository(tree, tree), (tree, None))
        os.symlink(self.root, os.path.join(self.tmp, "link"), target_is_directory=True) if os.name != "nt" else None
        if os.name != "nt":
            board.remember(os.path.join(self.tmp, "link"))
        self.assertIsNone(board.known_repository("acme/widgets")[1])  # one repository remembered two ways

    def test_a_phone_asks_in_place_unless_a_desktop_shows_the_chat_too(self):
        class Phone(FakeCtx):
            kinds = ["mobile"]

            def session_viewers(self):
                return [{"kind": k} for k in self.kinds]
        board.bind(Phone(choice="merge"))
        self.assertIn("merged PR #7", self.slash("merge 7"))
        self.assertEqual((len(board._CTX.asked), self.cards()), (1, []))
        board.bind(Phone(choice="merge"))
        board._CTX.kinds = ["mobile", "desktop"]
        self.slash("merge 7")
        self.assertEqual((board._CTX.asked, len(self.cards()), self.merges()), ([], 1, []))

    def test_a_phone_is_told_that_a_slow_command_works(self):
        class Phone(FakeCtx):
            kind = "mobile"

            def session_viewers(self):
                return [{"kind": self.kind}]

            def post_message(self, text):
                posted.append(text)
                told.set()
                return types.SimpleNamespace(edit=edited.append)
        posted, edited, told, real = [], [], threading.Event(), board.pr_verdict

        def slow(*args):
            told.wait(wait)
            return real(*args)
        seconds, running.PHONE_SECONDS, board.pr_verdict = running.PHONE_SECONDS, 0.05, slow
        try:
            wait = 30
            board.bind(Phone(choice="merge"))
            self.assertIn("merged PR #7", self.slash("merge 7"))
            self.assertEqual(len(posted), 1)
            self.assertIn("`/foreman merge 7` is working", posted[0])
            self.assertEqual(len(edited), 1)  # the same notice says how it ended
            self.assertIn("`/foreman merge 7` ended", edited[0])
            self.assertIn("merged PR #7", self.slash("result"))  # a phone that lost the reply can still read it
            wait = 0.5  # nobody is told in a terminal
            told.clear()
            board.bind(Phone(choice="merge"))
            board._CTX.kind = "tui"
            self.slash("merge 7")
            self.assertEqual(len(posted), 1)
        finally:
            running.PHONE_SECONDS, board.pr_verdict = seconds, real

    def test_a_question_comes_instead_of_the_notice(self):
        posted = []

        class Phone(FakeCtx):
            def session_viewers(self):
                return [{"kind": "mobile"}]

            def post_message(self, text):
                posted.append(text)

            def _ask(self, question, choices):  # what FakeCtx.ask_choice is
                time.sleep(3)  # the person thinks for longer than the notice waits
                return super()._ask(question, choices)
        board.bind(Phone(choice="cancel"))
        seconds, running.PHONE_SECONDS = running.PHONE_SECONDS, 2.5
        real, board.pr_verdict = board.pr_verdict, lambda *a: dict(verdict)
        verdict = real(self.root, 7)
        try:
            self.assertIn("cancelled", self.slash("merge 7"))
        finally:
            running.PHONE_SECONDS, board.pr_verdict = seconds, real
        self.assertEqual(posted, [])

    def test_after_an_answer_a_slow_command_says_so_again(self):
        posted, told = [], threading.Event()
        notice = running._Notice(lambda text: (posted.append(text), told.set()), "/foreman merge")
        seconds, running.PHONE_SECONDS = running.PHONE_SECONDS, 0.3
        token = running._NOTICE.set(notice)
        try:
            notice.wait()
            self.assertEqual(running.asker(lambda q, c: time.sleep(1) or "cart")("Which?", []), "cart")
            self.assertEqual(posted, [])  # not while the person decides
            self.assertTrue(told.wait(30))
        finally:
            running._NOTICE.reset(token)
            running.PHONE_SECONDS = seconds
            notice.end("done")
        self.assertEqual(len(posted), 1)

    def test_a_terminal_still_asks_in_place(self):
        board.bind(FakeCtx(choice="merge"))
        self.assertIn("merged PR #7", self.slash("merge 7"))
        self.assertEqual(self.cards(), [])


if __name__ == "__main__":
    unittest.main()
