"""The question a new person gets once: whether a second model reviews changes too (docs/decisions/0021.md)."""
import json
import os
import threading
import time
import unittest
from unittest import mock

import test_act
import test_settings
from test_board import KEYS
from foreman import act, commands, finish, gate, grants, offer, panel_api, pipeline, read, running

SID = test_act.SID
ASKS = "do you want a second model to review changes too?"


class Ctx(test_settings.Ctx):
    """A chat without a Desktop window, whose person answers with ``choice``."""

    def __init__(self, settings=None, kinds=(), **kw):
        super().__init__(settings, **kw)
        self.kinds = kinds

    def session_viewers(self):
        return [{"kind": k} for k in self.kinds]


class OfferCase(test_settings.SettingsCase):
    def setUp(self):
        super().setUp()
        self.use(Ctx())

    def slash(self, text="help", platform="telegram"):
        return " ".join(commands.handle_slash(text, session_key=KEYS[0], platform=platform).split())

    def pane(self):
        got = read.rpc({"what": "offer", "cwd": self.root}, session_id=SID)
        self.assertEqual(set(got), {"what", "problem", "age", "ask"})
        return got["ask"]

    def asked_file(self):
        return os.path.join(grants.store_dir(), offer.ASKED_FILE)

    def pane_is_on(self):
        with open(os.path.join(running._dir(), panel_api.SEEN_FILE), "w", encoding="utf-8"):
            pass


class Once(OfferCase):
    def test_terminal_and_messaging_are_asked_after_the_reply_once(self):
        for platform in ("telegram", "cli", "local", "discord"):
            with self.subTest(platform=platform):
                if os.path.exists(self.asked_file()):
                    os.unlink(self.asked_file())
                plain = " ".join(commands.cmd_help().split())
                out = self.slash(platform=platform)
                self.assertTrue(out.startswith(plain + " Foreman asks you this once: " + ASKS), out)
                for words in ("a test loosened until it passes", "sends the change's diff to the model you choose and uses its quota",
                              "a merge never waits", "stays off if you do not answer", "/foreman auto-review on",
                              "/foreman auto-review off", "Foreman's settings in Hermes Desktop"):
                    self.assertIn(words, out)
                self.assertEqual([self.slash(platform=p) for p in ("telegram", "cli", "local")], [plain] * 3)
        self.assertEqual((self.ctx.saved, self.ctx.asked), ([], []))  # no answer: nothing saved, and nobody waited
        self.assertEqual(pipeline.level(), "off")

    def test_whoever_saved_a_level_is_never_asked(self):
        for value in ("off", "merge", "finish", False, "nonsense", ""):
            with self.subTest(value=value):
                self.use(Ctx({"auto_review": value}))
                self.assertNotIn(ASKS, self.slash())
                self.assertFalse(self.pane())
                self.assertFalse(os.path.exists(self.asked_file()))

    def test_who_comes_from_an_older_version_with_nothing_saved_is_asked(self):
        self.use(Ctx({"notify": "on", "max_bounces": 2}))
        self.assertIn(ASKS, self.slash())

    def test_two_chats_at_once_are_one_question(self):
        start, got = threading.Barrier(8), []

        def ask():
            start.wait(20)
            got.append(offer._first())
        threads = [threading.Thread(target=ask) for _ in range(8)]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        self.assertEqual(sorted(got), [False] * 7 + [True])

    def test_a_question_that_cannot_be_noted_or_read_is_not_asked(self):
        with mock.patch.object(offer, "open", side_effect=PermissionError("read-only"), create=True), self.assertLogs("foreman", "WARNING"):
            self.assertNotIn(ASKS, self.slash())
            self.assertFalse(self.pane())
        self.ctx.get_config = mock.Mock(side_effect=RuntimeError("no config"))
        with self.assertLogs("foreman", "WARNING"):
            self.assertNotIn(ASKS, self.slash())
        del self.ctx.get_config
        with mock.patch.object(Ctx, "get_config", None):  # a context without settings, as the other harnesses' stand-in
            self.assertNotIn(ASKS, self.slash())

    def test_not_where_nobody_reads_nor_when_foreman_is_off(self):
        for platform in ("webhook", "msgraph_webhook", "api_server", "cron"):
            self.assertNotIn(ASKS, self.slash(platform=platform))
        with mock.patch.object(gate, "turned_off", lambda: True):
            self.assertNotIn(ASKS, self.slash())
            self.assertEqual(read.rpc({"what": "offer"}, session_id=SID), {"off": True})
        self.assertFalse(os.path.exists(self.asked_file()))


class TheCommandTyped(OfferCase):
    def test_it_runs_first_as_typed_and_waits_for_nobody(self):
        ran = []

        def never(*_a):
            raise AssertionError("a command waited for an answer")
        self.ctx.ask_choice = never
        with mock.patch.dict(commands.SUBCOMMANDS, {"probe": (lambda rest, keys, platform: ran.append(rest) or "the reply", "")}):
            out = commands.handle_slash("probe a b", session_key=KEYS[0], platform="telegram")
            self.assertTrue(out.startswith("the reply\n\nForeman asks you this once"), out)
            self.assertEqual(commands.handle_slash("probe a b", session_key=KEYS[0], platform="telegram"), "the reply")
        self.assertEqual(ran, ["a b", "a b"])

    def test_a_failure_of_the_question_loses_no_reply(self):
        with mock.patch.object(offer, "chosen", side_effect=RuntimeError("boom")), self.assertLogs("foreman", "WARNING"), \
                mock.patch.dict(commands.SUBCOMMANDS, {"probe": (lambda *a: "the reply", "")}):
            self.assertEqual(self.slash("probe"), "the reply")

    def test_a_reply_that_asks_something_gets_no_second_question(self):
        with mock.patch.dict(commands.SUBCOMMANDS, {"probe": (lambda *a: running.Choice("which one?", "status", [self.root]), "")}):
            self.assertEqual(self.slash("probe"), "which one?")
        self.assertIn(ASKS, self.slash())  # it is asked with the next one

    def test_a_merge_is_the_same_with_the_question_open(self):
        self.ctx._choice = "merge"
        out = self.slash("merge 7")
        self.assertIn("merged PR #7", out)
        self.assertEqual(len(self.ctx.asked), 1)  # the merge's own question
        self.assertEqual(len(self.merges()), 1)


class Desktop(OfferCase):
    def test_the_pane_asks_and_the_typed_command_does_not(self):
        self.use(Ctx(kinds=("desktop",)))
        self.pane_is_on()
        self.assertNotIn(ASKS, self.slash(platform="local"))
        self.assertFalse(os.path.exists(self.asked_file()))
        self.assertTrue(self.pane())
        self.assertTrue(self.pane())  # drawn again: the same question, still open
        self.assertNotIn(ASKS, self.slash())  # and no chat asks it a second time

    def test_without_the_pane_the_words_ask(self):
        self.use(Ctx(kinds=("desktop",)))
        self.assertIn(ASKS, self.slash(platform="local"))
        self.assertEqual(self.ctx.asked, [])  # a window cannot answer from inside a command

    def test_the_card_leaves_when_nobody_answers(self):
        self.assertTrue(self.pane())
        old = time.time() - offer.OPEN_SECONDS - 5
        os.utime(self.asked_file(), (old, old))
        self.assertFalse(self.pane())
        self.assertNotIn(ASKS, self.slash())
        self.assertEqual((self.ctx.saved, pipeline.level()), ([], "off"))

    def test_a_button_saves_as_the_settings_page_does(self):
        for value in ("merge", "off"):
            self.use(Ctx())
            self.assertTrue(self.pane())
            self.assertIn("automatic review is now `%s`" % value, self.set("auto_review", value)["text"])
            self.assertEqual(self.ctx.saved, [("auto_review", value)])
            self.assertFalse(self.pane())

    def test_the_command_there_says_what_to_type(self):
        self.use(Ctx(kinds=("desktop",)))
        out = self.slash("auto-review", platform="local")
        self.assertIn("/foreman auto-review on", out)
        self.assertEqual((self.ctx.asked, self.ctx.saved), ([], []))


class TheAnswerTyped(OfferCase):
    def test_on_and_off(self):
        out = self.slash("auto-review on")
        self.assertIn("automatic review is now `merge`", out)
        self.assertIn("The reviewer is other / reader-2.", out)
        self.assertIn("hermes model", out)
        self.assertIn("already on", self.slash("auto-review ON"))
        self.assertEqual(self.slash("auto-review off"), "Foreman: automatic review is now `off`: a review runs only when you ask for it.")
        self.assertEqual(self.ctx.saved, [("auto_review", "merge"), ("auto_review", "off")])
        self.assertNotIn(ASKS, self.slash())

    def test_on_does_not_turn_every_turn_down(self):
        self.use(Ctx({"auto_review": "finish"}))
        self.assertIn("every turn", self.slash("auto-review on"))
        self.assertEqual(self.ctx.saved, [])

    def test_anything_else_changes_nothing(self):
        for words in ("merge", "on off", "--yes", "on please"):
            self.assertIn("Nothing was changed", self.slash("auto-review " + words))
        self.assertEqual(self.ctx.saved, [])

    def test_hermes_asks_in_place_where_it_can(self):
        for picked, saved in (("on", [("auto_review", "merge")]), ("off", [("auto_review", "off")]), (None, [])):
            with self.subTest(picked=picked):
                self.use(Ctx(choice=picked))
                out = self.slash("auto-review")
                [(question, choices)] = self.ctx.asked
                self.assertTrue(question.startswith("Do you want a second model to review changes too?"), question)
                self.assertIn("uses its quota", question)
                self.assertEqual([c["value"] for c in choices], ["on", "off"])
                self.assertEqual(self.ctx.saved, saved)
                self.assertEqual("Nothing was changed" in out, picked is None)
                self.assertNotIn(ASKS, self.slash())  # it was asked now

    def test_what_cannot_be_saved_is_said(self):
        for ctx in (Ctx(choice="on"), Ctx()):
            self.use(ctx)
            ctx.set_config = mock.Mock(side_effect=PermissionError("a managed install"))
            with self.assertLogs("foreman", "WARNING"):
                out = self.slash("auto-review" if ctx._choice else "auto-review on")
            self.assertEqual(out, "Foreman: cannot save it: PermissionError: a managed install")
        with mock.patch.object(Ctx, "set_config", None):
            self.use(Ctx())
            self.assertIn("cannot save it", self.slash("auto-review on"))
        self.assertEqual(pipeline.level(), "off")


class TheAgent(OfferCase):
    def test_no_tool_says_or_answers_it(self):
        for said in (commands.foreman_check_tool({"path": self.root}), finish.foreman_review_tool({"path": self.root}),
                     json.dumps([commands.TOOL_SCHEMA, finish.TOOL_SCHEMA])):
            self.assertNotIn("second model to review", said)
            self.assertNotIn("auto-review", said)
        self.assertEqual((self.ctx.saved, os.path.exists(self.asked_file())), ([], False))

    def test_the_gate_refuses_every_way_to_the_setting(self):
        for command in ("hermes config set plugins.entries.foreman.settings.auto_review merge", "hermes plugins config foreman",
                        "hermes plugins configure foreman", "hermes plugins settings foreman", "hermes -p work plugins config foreman", "touch " + self.asked_file(), "rm " + self.asked_file()):
            got = gate.on_pre_tool_call(tool_name="terminal", args={"command": command, "workdir": self.root})
            self.assertEqual((got or {}).get("action"), "block", command)
        got = gate.on_pre_tool_call(tool_name="write_file", args={"path": self.asked_file(), "content": ""})
        self.assertEqual((got or {}).get("action"), "block")
        for command in ("hermes plugins config another", "hermes plugins settings another"):
            self.assertIsNone(gate.on_pre_tool_call(tool_name="terminal", args={"command": command, "workdir": self.root}), command)

    def test_a_window_without_a_chat_gets_nothing(self):
        self.assertEqual(read.rpc({"what": "offer"}), {"off": True})
        self.assertIn("refused", act.rpc({"action": "set", "key": "auto_review", "value": "merge"}))
        self.assertEqual((self.ctx.saved, os.path.exists(self.asked_file())), ([], False))


if __name__ == "__main__":
    unittest.main()
