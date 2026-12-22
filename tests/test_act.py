"""The buttons of the interface: the same work, checks and confirmations as the typed command, from a closed list."""
import os
import threading
import unittest
from unittest import mock

from test_board import KEYS
from test_merge_two_steps import OID, OTHER, MergeCase
from foreman import act, board, commands, gate, panel_api, running, where

SID = "local-abc"


class Actions(MergeCase):
    def setUp(self):
        super().setUp()
        self.ctx = board._CTX
        self.ctx.post_message = lambda text: self.notices.append(text)
        self.notices = []
        where._keys.clear()
        where.remember([SID], (KEYS[0],))
        running._choices.clear()
        # Outside the chat Hermes cannot say where it is: only the folder the window names counts.
        patch = mock.patch.object(gate, "cwd_candidates", lambda *keys, platform=None: [])
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        where._keys.clear()
        running._choices.clear()
        super().tearDown()

    def click(self, action, cwd=True, sid=SID, **params):
        """The answer to a click, and its record once its work ended."""
        got = act.rpc(dict(params, action=action, cwd=self.root if cwd is True else cwd, session_id=sid), session_id=sid)
        if "id" not in got:
            return got, None
        job = next((j for j in running._jobs.values() if j.record["id"] == got["id"]), None)
        self.assertTrue(job is None or job.done.wait(30))
        return got, next(r for r in running.records() if r["id"] == got["id"])

    def refused(self, action, **params):
        got, record = self.click(action, **params)
        self.assertIsNone(record, got)
        return got["refused"]

    # ─── the same work as the command ────────────────────────────────────────

    def test_a_merge_is_two_clicks_and_the_card_decides(self):
        _got, record = self.click("merge", number=7, repo="acme/widgets")
        self.assertEqual((record["state"], record["command"]), ("confirm", "/foreman merge 7 --repo acme/widgets"))
        self.assertEqual(self.merges(), [])
        [card] = self.cards()
        self.assertEqual((card["card"]["head"], card["read"]), (OID, False))
        _got, done = self.click("confirm", number=7, id=card["id"])
        self.assertIn("merged PR #7", done["text"])
        self.assertEqual(self.merges(), ["gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch --match-head-commit " + OID])
        self.assertEqual(self.cards(), [])
        self.assertIn("no longer open", self.click("confirm", number=7, id=card["id"])[1]["text"])
        self.assertEqual(len(self.merges()), 1)

    def test_a_push_between_the_clicks_merges_nothing(self):
        self.click("merge", number=7)
        [card] = self.cards()
        self.pr(head=OTHER)
        self.assertIn("not the fffffff you confirmed", self.click("confirm", number=7, id=card["id"])[1]["text"])
        self.assertEqual(self.merges(), [])

    def test_cancel(self):
        self.click("merge", number=7)
        [card] = self.cards()
        self.assertIn("cancelled", self.click("cancel", number=7, id=card["id"])[1]["text"])
        self.assertEqual((self.merges(), self.cards()), ([], []))

    def test_the_result_stays_in_the_pane_and_no_notice_is_sent(self):
        _got, record = self.click("verdict", number=7)
        self.assertIn("CLEAN", record["text"])
        [shown] = panel_api.read_commands(running._dir())
        self.assertEqual((shown["state"], shown["read"]), ("done", False))
        self.assertEqual(self.notices, [])

    def test_the_call_does_not_wait_for_the_work(self):
        go = threading.Event()
        with mock.patch.dict(commands.SUBCOMMANDS, {"verdict": (lambda *a: go.wait(30) and "late", "")}):
            got = act.rpc({"action": "verdict", "number": 7, "cwd": self.root}, session_id=SID)
            again = act.rpc({"action": "verdict", "number": 7, "cwd": self.root}, session_id=SID)
            [shown] = panel_api.read_commands(running._dir())
            self.assertEqual(shown["state"], "running")
            self.assertEqual(again, got)  # two clicks, one run
            job = next(iter(running._jobs.values()))
            go.set()
            self.assertTrue(job.done.wait(30))

    def test_a_typed_command_and_a_click_are_one_run(self):
        go, calls = threading.Event(), []

        def slow(*args):
            calls.append(args)
            go.wait(30)
            return "done"
        running.GRACE_SECONDS = 0.05
        with mock.patch.dict(commands.SUBCOMMANDS, {"verdict": (slow, "")}):
            self.slash("verdict 7 --repo acme/widgets")
            act.rpc({"action": "verdict", "number": 7, "repo": "acme/widgets", "cwd": self.root}, session_id=SID)
            job = next(iter(running._jobs.values()))
            go.set()
            self.assertTrue(job.done.wait(30))
        self.assertEqual(len(calls), 1)

    # ─── which repository ────────────────────────────────────────────────────

    def unpinned(self):
        board._save_store(dict(board._load_store(), pins={}))

    def test_the_chats_folder_when_nothing_is_pinned(self):
        self.unpinned()
        self.assertEqual(self.click("merge", number=7)[1]["state"], "confirm")

    def test_without_a_folder_it_acts_on_none_and_asks_which(self):
        self.unpinned()
        _got, record = self.click("merge", number=7, cwd=None)
        self.assertEqual((record["state"], len(record["options"])), ("choose", 1))
        self.assertEqual((self.merges(), self.cards()), ([], []))
        _got, record = self.click("choose", id=record["id"], option=1, cwd=None)
        self.assertEqual(record["state"], "confirm")

    def test_the_ones_to_choose_from_include_those_in_the_chats_folder(self):
        board._save_store({"pins": {}, "recent": []})
        _got, record = self.click("repositories", cwd=os.path.dirname(self.root))
        self.assertEqual(record["state"], "choose")
        self.assertIn(os.path.realpath(self.root), [os.path.realpath(o) for o in record["options"]])

    def test_the_chats_own_id_is_the_last_one(self):
        """A window answers a card in the last chat of its record; another id is one Hermes may not know."""
        where.remember([SID], (KEYS[0], "a-session-that-rotated"))
        record = self.click("merge", number=7)[1]
        self.assertEqual(record["sessions"][-1], SID)
        self.assertEqual(self.cards()[0]["sessions"][-1], SID)

    def test_the_same_words_in_another_folder_are_another_run(self):
        go = threading.Event()
        with mock.patch.dict(commands.SUBCOMMANDS, {"verdict": (lambda *a: go.wait(30) and "x", "")}):
            ids = {act.rpc({"action": "verdict", "cwd": cwd}, session_id=SID)["id"] for cwd in (self.root, self.tmp)}
            jobs = list(running._jobs.values())
            go.set()
            self.assertTrue(all(job.done.wait(30) for job in jobs))
        self.assertEqual(len(ids), 2)

    def test_a_card_can_only_name_a_repository_foreman_knows(self):
        self.assertIn("is not a repository Foreman knows",
                      " ".join(self.click("merge", number=7, repo="evil/other")[1]["text"].split()))
        self.assertEqual(self.cards(), [])

    def test_what_the_chat_acts_on_does_not_leak_into_a_command(self):
        self.click("verdict", number=7)
        self.assertIsNone(board.CHAT.get())

    def test_point_pins_the_chats_own_repository(self):
        self.unpinned()
        self.assertIn("moved to another folder", self.click("point", root=self.root, cwd=self.tmp)[1]["text"])
        self.assertIsNone(where.target(None, where.keys_of(SID))[0])
        self.assertIn("names no repository", self.refused("point"))
        self.assertIn("pinned", self.click("point", root=self.root)[1]["text"])
        self.assertEqual(where.target(None, where.keys_of(SID))[1], board.PINNED)

    def test_use_pins_the_repository_around_a_path(self):
        self.unpinned()
        self.assertIn("not inside a git repository", self.click("use", path=self.tmp)[1]["text"])
        self.assertIsNone(where.target(None, where.keys_of(SID))[0])
        _got, record = self.click("use", path=self.root, cwd=None)
        self.assertEqual(record["command"], "/foreman use " + self.root)
        self.assertEqual(where.target(None, where.keys_of(SID))[1], board.PINNED)
        for bad in (None, "", 3, "app", "../app", "2", self.root + "\n--yes", "/x" * 3000):
            with self.subTest(path=bad):
                self.assertIn("whole path", self.refused("use", path=bad))

    def test_use_closes_a_question_that_waited(self):
        running.keep_choice(running.Choice("which?", "merge 7", [self.root]), [KEYS[0], SID])
        self.click("use", path=self.root)
        self.assertIsNone(running.open_choice(where.keys_of(SID)))
        self.assertEqual(self.cards(), [])

    def test_choosing_goes_on_with_the_command_that_waited(self):
        choice = running.Choice("which?", "merge 7", [self.root])
        running.keep_choice(choice, [KEYS[0], SID])
        self.assertIn("not one of the options", self.refused("choose", id=choice.id, option=2, cwd=None))
        _got, record = self.click("choose", id=choice.id, option=1, cwd=None)
        self.assertEqual((record["state"], record["command"]), ("confirm", "/foreman merge 7"))
        self.assertEqual(self.merges(), [])
        self.assertIn("no longer open", self.refused("choose", id=choice.id, option=1))

    def test_choosing_never_goes_on_with_what_writes_without_asking(self):
        choice = running.Choice("which?", "reject 7 bad", [self.root])
        running.keep_choice(choice, [KEYS[0], SID])
        self.assertIn("To go on, type", self.click("choose", id=choice.id, option=1, cwd=None)[1]["text"])
        self.assertEqual(self.merges(), [])

    # ─── what is let in ──────────────────────────────────────────────────────

    def test_only_what_is_on_the_list(self):
        for action in ("allow --deny", "reject 7", "use --pin", "notify", "merge 7 --yes", "", None, 3, ["merge"], "__class__"):
            self.assertIn("does not know that action", self.refused(action, number=7))

    def test_each_value_is_what_it_says_or_nothing_starts(self):
        for action, bad in (("merge", {"number": "7 --yes"}), ("merge", {"number": 0}), ("merge", {"number": True}),
                            ("merge", {}),
                            ("merge", {"number": 7, "repo": "acme/widgets --yes"}), ("merge", {"number": 7, "repo": "../x"}),
                            ("confirm", {"number": 7, "id": "x"}), ("confirm", {"number": 7}),
                            ("cancel", {"number": 7, "id": "abcdef012345 --yes"}),
                            ("review", {"branch": "--fresh"}), ("review", {"branch": "a b"}), ("review", {"branch": "12"}),
                            ("verdict", {"branch": "a/../b"}), ("verdict", {"branch": 3})):
            with self.subTest(action=action, bad=bad):
                self.refused(action, **bad)
        self.assertEqual((running.records(), self.merges()), ([], []))

    def test_no_action_confirms_by_itself(self):
        samples = {"number": 7, "id": "abcdef012345", "branch": None, "fresh": True, "method": "rebase"}
        for name, typed in act.ACTIONS.items():
            self.assertNotIn("--yes", typed(samples), name)

    def test_an_action_belongs_to_a_chat(self):
        for sid in (None, "", 3, "x" * 400):
            self.assertIn("open a chat", act.rpc({"action": "verdict"}, session_id=sid)["refused"])

    def test_off_is_off(self):
        with mock.patch.object(gate, "turned_off", lambda: True):
            self.assertIn("Foreman", act.rpc({"action": "verdict"}, session_id=SID)["refused"])

    def test_a_failure_is_an_answer(self):
        with mock.patch.object(where, "keys_of", side_effect=RuntimeError("boom")), self.assertLogs("foreman", "WARNING"):
            self.assertIn("boom", act.rpc({"action": "verdict"}, session_id=SID)["refused"])


if __name__ == "__main__":
    unittest.main()
