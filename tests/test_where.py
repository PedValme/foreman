"""What Desktop is told about a chat: the same repository a command typed there would act on, and "unknown" when there is
none. Read-only."""
import os
import sys
import threading
import types
import unittest
from unittest import mock

from tests_support import GitRepoCase
from foreman import board, commands, gate, grants, pipeline, review, running, where

SID = "local-abc"
KEY = "agent:someone:local:dm:" + SID


class WhereCase(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("a.txt", "a\n")
        self.commit("first")
        self.root = os.path.normpath(self.root)
        self.other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(self.other, "sub"))
        self.git("init", "-q", cwd=self.other)
        self.git("symbolic-ref", "HEAD", "refs/heads/feat/x", cwd=self.other)
        self.git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q",
                 "--allow-empty", "-m", "first", cwd=self.other)
        self.nowhere = os.path.join(self.tmp, "nowhere")
        os.makedirs(self.nowhere)
        where._keys.clear()
        where._asks.clear()
        running._jobs.clear()
        self._ctx = board._CTX
        self.found = []  # what gate.cwd_candidates answers outside the chat
        patch = mock.patch.object(gate, "cwd_candidates", lambda *keys, platform=None: list(self.found))
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        board._CTX = self._ctx
        where._keys.clear()
        running._jobs.clear()
        super().tearDown()

    def ask(self, cwd=None, sid=SID):
        return where.rpc({"session_id": sid, "cwd": cwd}, session_id=sid)

    def same(self, a, b):
        self.assertEqual(os.path.realpath(a), os.path.realpath(b))

    def test_the_chats_folder(self):
        got = self.ask(os.path.join(self.other, "sub"))
        self.same(got["target"]["path"], self.other)
        self.assertEqual((got["target"]["name"], got["target"]["branch"], got["target"]["pinned"], got["differs"]),
                         ("other", "feat/x", False, False))
        self.assertEqual(got["here"]["name"], "other")

    def test_a_pin_wins_and_they_differ(self):
        board.pin(self.root, (KEY,))
        got = self.ask(self.other)
        self.same(got["target"]["path"], self.root)
        self.assertTrue(got["target"]["pinned"] and got["differs"])
        self.assertFalse(self.ask(self.root)["differs"])

    def test_another_chats_pin_is_not_this_ones(self):
        board.pin(self.root, ("agent:someone:local:dm:x" + SID,))
        self.assertIsNone(self.ask()["target"])

    def test_the_agents_directory_comes_before_the_chats_and_the_process_after(self):
        self.found = [(self.root, gate.RECORDED)]
        got = self.ask(self.other)
        self.same(got["target"]["path"], self.root)
        self.assertTrue(got["differs"])
        self.found = [(self.root, gate.PROCESS)]
        self.same(self.ask(self.other)["target"]["path"], self.other)
        self.same(self.ask(self.nowhere)["target"]["path"], self.root)

    def test_unknown_is_said_not_guessed(self):
        for cwd in (None, self.nowhere, "relative", os.path.join(self.tmp, "gone"), 7, "x" * 5000):
            with self.subTest(cwd=cwd):
                got = self.ask(cwd)
                self.assertIsNone(got["target"])
                self.assertFalse(got["differs"])

    def test_hermes_own_data_is_never_a_repository(self):
        with mock.patch.object(gate, "hermes_homes", lambda: [gate._canon(self.root)]):
            got = self.ask(self.root)
        self.assertEqual((got["target"], got["here"]["repository"]), (None, ""))

    def test_a_command_and_this_answer_the_same(self):
        """The keys of a chat are the ones its command came with, whatever Hermes calls them."""
        board._CTX = types.SimpleNamespace(session_viewers=lambda: [{"kind": "desktop"}])
        with mock.patch.object(running, "GRACE_SECONDS", 60):
            commands.handle_slash('use "%s"' % self.root, session_key="a key of another shape", platform="local",
                                  source=types.SimpleNamespace(chat_id=SID))
            root, _how = board.resolve(("a key of another shape",), "local")
        self.same(self.ask(self.other)["target"]["path"], root)

    def test_as_a_command_inside_the_chat_in_every_folder(self):
        """Inside the chat Hermes answers with its folder; outside, with the profile's, which must never be said."""
        mock.patch.stopall()
        for folder in (self.root, self.other, self.nowhere):
            with self.subTest(folder=folder):
                def at(path):
                    runtime = types.SimpleNamespace(resolve_agent_cwd=lambda: path)
                    ctx = types.SimpleNamespace(session_cwd=lambda: path)
                    return mock.patch.dict(sys.modules, {"agent": types.SimpleNamespace(runtime_cwd=runtime),
                                                         "agent.runtime_cwd": runtime}), mock.patch.object(gate, "_CTX", ctx)
                away = mock.patch.object(os, "getcwd", lambda: self.nowhere)
                modules, ctx = at(folder)
                with modules, ctx, away:
                    inside, _how = board.resolve((KEY,), "local")
                modules, ctx = at(self.root)
                with modules, ctx, away:
                    told = self.ask(folder)["target"]
                self.assertEqual(os.path.realpath(told["path"]) if told else None, os.path.realpath(inside) if inside else None)

    def test_a_folder_that_does_not_answer_is_unknown_and_asked_once(self):
        gone, asked = threading.Event(), []

        def slow(sid, cwd):
            asked.append(sid)
            gone.wait(20)
            return {"here": {}, "late": True}
        with mock.patch.object(where, "where", slow), mock.patch.object(where, "WAIT_SECONDS", 0.05):
            self.assertEqual([self.ask(self.root) for _ in range(3)], [{"off": True}] * 3)
            self.assertEqual(asked, [SID])
            gone.set()
            for t in threading.enumerate():
                if t.name == "foreman-where":
                    t.join(20)
            self.assertTrue(self.ask(self.root)["late"])  # the late answer serves the next call
        self.assertEqual(where._asks, {})

    def test_pointing_here_does_not_go_on_with_an_older_command(self):
        board._CTX = types.SimpleNamespace(session_viewers=lambda: [{"kind": "desktop"}])
        with mock.patch.object(running, "GRACE_SECONDS", 60), mock.patch.object(running, "SLOW_GRACE_SECONDS", 60), \
                mock.patch.object(board, "candidates", lambda *a, **k: [(self.root, "recent")]):
            self.assertIn("Which repository", commands.handle_slash("review", session_key=KEY, platform="local"))
            out = commands.handle_slash('use --pin "%s"' % self.other, session_key=KEY, platform="local")
        self.assertTrue(out.startswith("Foreman: pinned "), out)
        self.assertEqual(out.count("\n"), 0)
        self.assertIsNone(running.open_choice((KEY,)))

    def test_what_waits_is_this_repositorys(self):
        repo = board.Repo(self.root, budget=5)
        ref = pipeline.Ref(review.slug_of(repo), self.root, "branch", branch="feat/y")
        pipeline.record_gate(ref, "pass", "", "Gate passed")
        pipeline.record_gate(pipeline.Ref("local/other", self.other, "branch", branch="feat/x"), "pass", "", "Gate passed")
        for n, root in enumerate((self.root, self.other)):
            grants.record_pending([types.SimpleNamespace(fingerprint="%d" % n * 40, short_id="%d" % n * 8, rule="test-skipped",
                                                         location="a.py:1", message="m")], root)
        got = self.ask(self.root)
        self.assertEqual((got["ids"], got["allow"], got["waiting"]), ([ref.id], 1, 1))  # the branch waits for nobody

    def test_it_changes_nothing_and_answers_only_for_a_chat(self):
        before = board._load_store()
        self.ask(self.root)
        self.assertEqual(board._load_store(), before)
        self.assertEqual(where.rpc({}, session_id=None), {"off": True})
        self.assertEqual(where.rpc(None, session_id="x" * 301), {"off": True})
        with mock.patch.object(gate, "turned_off", lambda: True):
            self.assertEqual(self.ask(self.root), {"off": True})

    def test_choosing_in_desktop_is_buttons_and_nothing_goes_on(self):
        board._CTX = types.SimpleNamespace(session_viewers=lambda: [{"kind": "desktop"}])
        with mock.patch.object(running, "GRACE_SECONDS", 60), \
                mock.patch.object(board, "candidates", lambda *a, **k: [(self.root, "recent"), (self.other, "recent")]):
            commands.handle_slash("use", session_key=KEY, platform="local")
            self.assertIsNone(running.open_choice((KEY,)).typed)
            out = commands.handle_slash("use 2", session_key=KEY, platform="local")
        self.assertEqual(out.count("\n"), 0)
        self.assertIn("using ", out)
        self.same(board.pinned((KEY,)), self.other)


if __name__ == "__main__":
    unittest.main()
