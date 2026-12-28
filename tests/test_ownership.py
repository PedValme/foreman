"""A command's result, its question and its merge card belong to the chat, the user and the profile that asked. Anyone
else is answered as if they did not exist, and changes nothing."""
import threading
import time
import types
import unittest
from unittest import mock

from test_board import KEYS
from test_merge_two_steps import MergeCase
from foreman import act, board, commands, gate, panel_api, read, running, where

SID = "20270101_120000_abcdef"
GONE = "f" * 12


class Owned(MergeCase):
    """Alice asks in a group chat that Bob is in too."""

    def setUp(self):
        super().setUp()
        running._choices.clear()
        where._keys.clear()

    def tearDown(self):
        running._choices.clear()
        where._keys.clear()
        super().tearDown()

    def say(self, text, user="alice", key=KEYS[0], home=None, platform="telegram"):
        with mock.patch.object(gate, "hermes_home", lambda: home or "/home/one"):
            return commands.handle_slash(text, session_key=key, platform=platform,
                                         source=types.SimpleNamespace(user_id=user, chat_id=key))

    def strangers(self, text):
        """What each one who did not ask is told."""
        return {"another chat": self.say(text, key="session-2"), "another user": self.say(text, user="bob"),
                "nobody Hermes names": self.say(text, user=None), "another profile": self.say(text, home="/home/two"),
                "no chat": self.say(text, key="")}

    def start(self, work, command, user="alice", local=False, sessions=KEYS):
        with mock.patch.object(gate, "hermes_home", lambda: "/home/one"), running.called_by(user, local):
            running.run(work, command.split()[1], command, list(sessions), None, grace=60)
        return running.records()[0]

    def card(self, **more):
        return self.start(lambda: board.cmd_merge("7", KEYS, "local"), "/foreman merge 7", **more)

    def question(self, **more):
        return self.start(lambda: running.Choice("Which repository?", "status", [self.root]), "/foreman status", **more)

    def assertRefused(self, wanted, text):
        """``text`` names ``wanted``: said to a stranger what is said of an id that never was, and nothing changed."""
        before = running.records()
        for who, said in self.strangers(text).items():
            with self.subTest(who=who):
                self.assertEqual(said, self.say(text.replace(wanted, GONE)))
        self.assertEqual(running.records(), before)
        self.assertEqual(self.merges(), [])


class Results(Owned):
    def done(self, **more):
        record = self.start(lambda: "Foreman: secret words", "/foreman review 7", **more)
        record.update(background=True, delivered=False)
        running._save(record)
        return record

    def test_only_who_asked_reads_the_result(self):
        record = self.done()
        self.assertRefused(record["id"], "result " + record["id"])
        for who, said in self.strangers("result").items():
            self.assertNotIn("review", said, who)
        self.assertIn("secret words", self.say("result"))
        self.assertIn("secret words", self.say("result " + record["id"]))

    def test_the_question_and_the_card_are_not_read_either(self):
        for record in (self.card(), self.question()):
            self.assertRefused(record["id"], "result " + record["id"])
        self.assertIn("Which repository?", self.say("result"))

    def test_an_older_versions_record_is_its_chats(self):
        record = self.done()
        for key in ("home", "user", "local"):
            del record[key]
        running._save(record)
        self.assertIn("no command", self.say("result " + record["id"], key="session-2"))
        self.assertIn("no command", self.say("result " + record["id"], key=""))
        self.assertIn("secret words", self.say("result"))

    def test_the_same_words_of_another_user_are_another_run(self):
        go, ran = threading.Event(), []

        def work():
            ran.append(1)
            go.wait(30)
            return "x"
        for user in ("alice", "bob"):
            with running.called_by(user, local=False):
                running.run(work, "review", "/foreman review 7", list(KEYS), None, grace=0.05)
        jobs = list(running._jobs.values())
        go.set()
        self.assertTrue(all(job.done.wait(30) for job in jobs))
        self.assertEqual(len(ran), 2)


class Answers(Owned):
    def test_only_who_asked_confirms_or_cancels(self):
        for answer, said in (("cancel", "cancelled"), ("confirm", "merged PR #7")):
            record = self.card()
            self.assertRefused(record["id"], "merge 7 --%s %s" % (answer, record["id"]))
            self.assertRefused(record["id"], "merge 8 --%s %s" % (answer, record["id"]))  # not told it is another's
            self.assertIn(said, self.say("merge 7 --%s %s" % (answer, record["id"])))
        self.assertEqual(len(self.merges()), 1)

    def test_only_who_asked_chooses(self):
        record = self.question()
        for text in ("use 1 --for " + record["id"], "use 7 --for " + record["id"]):
            self.assertRefused(record["id"], text)
        self.say("help", user="bob")
        self.say("status", user="bob")  # his own next command leaves hers open
        self.assertIn("using ", self.say("use 1 --for " + record["id"]))

    def test_a_question_does_not_replace_another_users(self):
        hers, his = self.question(), self.question(user="bob")
        self.assertIn("using ", self.say("use 1 --for " + hers["id"]))
        self.assertIn("using ", self.say("use 1 --for " + his["id"], user="bob"))

    def test_a_newer_request_from_another_chat_replaces_the_card(self):
        first = self.card()
        second = self.card(sessions=["session-2"], user="bob")
        said = self.say("merge 7 --confirm " + first["id"])
        self.assertIn("no longer open", said)
        self.assertNotIn(second["id"], said)
        self.assertEqual(self.merges(), [])
        self.assertIn("merged PR #7", self.say("merge 7 --confirm " + second["id"], user="bob", key="session-2"))

    def race(self, *texts):
        start, said = threading.Barrier(len(texts)), []

        def answer(text):
            start.wait(30)
            said.append(commands.handle_slash(text, session_key=KEYS[0], platform="telegram",
                                              source=types.SimpleNamespace(user_id="alice")))
        threads = [threading.Thread(target=answer, args=(text,)) for text in texts]
        with mock.patch.object(gate, "hermes_home", lambda: "/home/one"):
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        return said

    def test_two_confirmations_at_once_merge_once(self):
        record = self.card()
        said = self.race(*["merge 7 --confirm " + record["id"]] * 6)
        self.assertEqual((len(said), len(self.merges())), (6, 1))
        self.assertEqual(len([s for s in said if "merged PR #7" in s]), 1)

    def test_a_confirmation_and_a_cancel_at_once_have_one_winner(self):
        for _ in range(5):
            before = len(self.merges())
            record = self.card()
            said = "\n".join(self.race("merge 7 --confirm " + record["id"], "merge 7 --cancel " + record["id"]))
            self.assertEqual(("merged PR #7" in said) + ("cancelled;" in said), 1, said)
            self.assertEqual(len(self.merges()) - before, 1 if "merged PR #7" in said else 0)

    def test_a_card_is_not_taken_by_who_did_not_ask(self):
        record = self.card()
        home = mock.patch.object(gate, "hermes_home", lambda: "/home/one")
        with home, running.called_by("bob", local=False):
            self.assertIsNone(running.take_card(record["id"], KEYS))
        with home, running.called_by("alice", local=False):
            self.assertIsNotNone(running.take_card(record["id"], KEYS))

    def test_one_card_is_taken_once(self):
        record, start, got = self.card(), threading.Barrier(8), []

        def take():
            with running.called_by("alice", local=False):
                start.wait(30)
                got.append(running.take_card(record["id"], KEYS))
        with mock.patch.object(gate, "hermes_home", lambda: "/home/one"):
            threads = [threading.Thread(target=take) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(len([c for c in got if c is not None]), 1)


class FromTheInterface(Owned):
    """There Hermes authorized the window for one chat, and names no user."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(gate, "hermes_home", lambda: "/home/one")
        patch.start()
        self.addCleanup(patch.stop)
        where.remember([SID], (KEYS[0],))

    def click(self, sid=SID, **params):
        got = act.rpc(dict(params, cwd=self.root), session_id=sid)
        if "id" not in got:
            return got["refused"]
        job = next((j for j in running._jobs.values() if j.record["id"] == got["id"]), None)
        self.assertTrue(job is None or job.done.wait(30))
        return next(r for r in running.records() if r["id"] == got["id"])["text"]

    def shown(self, sid=SID):
        return read.rpc({"what": "commands"}, session_id=sid)["commands"]

    def answers(self, record, question):
        return [dict(action="confirm", number=7, id=record["id"]), dict(action="cancel", number=7, id=record["id"]),
                dict(action="choose", option=1, id=question["id"])]

    def test_a_window_answers_and_reads_its_own_chat_only(self):
        card, question = self.card(local=True), self.question(local=True)
        self.assertEqual({r["id"] for r in self.shown()}, {card["id"], question["id"]})
        self.assertEqual(self.shown("another-chat"), [])
        for params in self.answers(card, question):
            self.assertEqual(self.click("another-chat", **params), self.click("another-chat", **dict(params, id=GONE)))
        self.assertEqual({r["id"] for r in self.shown() if r["state"] in running.OPEN}, {card["id"], question["id"]})
        self.assertIn("merged PR #7", self.click(action="confirm", number=7, id=card["id"]))

    def test_nor_from_another_profile(self):
        card, question = self.card(local=True), self.question(local=True)
        with mock.patch.object(gate, "hermes_home", lambda: "/home/two"):
            self.assertEqual(self.shown(), [])
            for params in self.answers(card, question):
                self.assertIn("no longer open", self.click(**params))
        self.assertEqual({r["id"] for r in self.shown() if r["state"] in running.OPEN}, {card["id"], question["id"]})
        self.assertEqual(self.merges(), [])

    def test_a_messaging_users_is_not_the_windows_though_it_shows_the_chat(self):
        """Hermes lets a window that may control it into a messaging chat, and does not say for which of its users."""
        card, question = self.card(), self.question()
        self.assertEqual(self.shown(), [])
        for params in self.answers(card, question):
            self.assertIn("no longer open", self.click(**params))
        self.assertIn("merged PR #7", self.say("merge 7 --confirm " + card["id"]))

    def test_what_a_window_started_is_not_the_groups(self):
        self.click(action="verdict", number=7)
        [record] = self.shown()
        self.assertIn("no command", self.say("result " + record["id"]))
        self.assertIn("CLEAN", self.say("result " + record["id"], platform="local"))

    def test_a_chats_keys_are_never_another_chats(self):
        board.pin(self.root, ("agent:main:telegram:dm:12345",))
        board.pin(self.root, ("agent:main:telegram:group:777:12345",))
        board.pin(self.root, ("agent:main:local:dm:12345",))
        self.assertEqual([k for k in where.keys_of("12345") if "telegram" in k], [])
        self.assertIn("agent:main:local:dm:12345", where.keys_of("12345"))

    def test_the_answer_is_never_an_old_one(self):
        record = self.card(local=True)
        self.assertEqual(self.shown()[0]["state"], "confirm")
        self.say("merge 7 --cancel " + record["id"], platform="local")
        self.assertEqual(self.shown()[0]["state"], "done")

    def test_the_answer_needs_a_chat(self):
        self.assertEqual(read.rpc({"what": "commands"}, session_id=None), {"off": True})

    def test_the_route_returns_no_command(self):
        self.card(local=True)
        self.assertNotIn("commands", panel_api.read_snapshot())
        self.assertLess(time.time() - running.records()[0]["started"], 60)


if __name__ == "__main__":
    unittest.main()
