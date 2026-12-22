"""A /foreman command that cannot tell its repository asks which one and goes on with what was typed, on every surface;
it stops only when there is nothing to offer."""
import os
import types
import unittest
from unittest import mock

from tests_support import GitRepoCase
from foreman import board, commands, gate, panel_api, review, running


class AskRepositoryCase(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("a.txt", "a\n")
        self.commit("first")
        self.other = os.path.join(self.tmp, "other")
        os.makedirs(self.other)
        self.git("init", "-q", cwd=self.other)
        self.nowhere = os.path.join(self.tmp, "nowhere")
        os.makedirs(self.nowhere)
        self._ctx = board._CTX
        running._choices.clear()
        running._jobs.clear()
        self.offered = [(self.root, "recent"), (self.other, "recent")]
        for patch in (mock.patch.object(gate, "locate", lambda *k, **kw: (None, None)),
                      mock.patch.object(commands, "locate", lambda *k, **kw: (None, None)),
                      mock.patch.object(board, "candidates", lambda *a, **k: list(self.offered)),
                      mock.patch.object(running, "GRACE_SECONDS", 60), mock.patch.object(running, "SLOW_GRACE_SECONDS", 60)):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        board._CTX = self._ctx
        running._choices.clear()
        running._jobs.clear()
        super().tearDown()

    def host(self, *kinds, pick=None):
        self.asked = []

        def ask(question, choices):
            self.asked.append((question, [c["value"] for c in choices]))
            return pick
        board._CTX = types.SimpleNamespace(session_viewers=lambda: [{"kind": k} for k in kinds], ask_choice=ask,
                                           post_message=lambda text: None)

    def slash(self, args, key="key"):
        return commands.handle_slash(args, session_key=key, session_id="", platform="local")

    def shown(self):
        return panel_api.read_commands(running._dir())

    def test_a_terminal_asks_and_goes_on(self):
        self.host("tui", pick=self.root)
        out = self.slash("status")
        self.assertEqual(self.asked, [("Which repository is `/foreman status` for?", [self.root, self.other])])
        self.assertIn("using ", out)
        self.assertIn("Foreman: CLEAN", out)
        self.assertEqual(board.pinned(("key",)), os.path.normpath(self.root))
        self.slash("status")
        self.assertEqual(len(self.asked), 1)  # remembered for the chat

    def test_desktop_offers_buttons_and_the_answer_goes_on(self):
        self.host("desktop", pick=self.root)
        out = self.slash("status")
        self.assertEqual(self.asked, [])
        self.assertIn("Which repository is `/foreman status` for?", out)
        [open_one] = self.shown()
        self.assertEqual((open_one["state"], open_one["options"], open_one["read"]), ("choose", [self.root, self.other], False))
        out = self.slash("use 1")
        self.assertIn("using ", out)
        self.assertIn("Foreman: CLEAN", out)
        self.assertEqual([r for r in self.shown() if r["state"] == "choose"], [])
        self.assertIsNone(running.open_choice(("key",)))

    def test_an_unanswered_question_is_answered_by_typing(self):
        self.host("tui", pick=None)
        self.assertIn("  2. ", self.slash("status"))
        self.assertIn("no repository number 7", self.slash("use 7"))
        self.assertIn("Foreman: CLEAN", self.slash('use "%s"' % self.root))

    def test_every_command_that_needs_one_asks(self):
        for args in ("", "status", "review", "prs", "issues", "verdict 7", "merge 7", "reject 7 no", "pipeline"):
            with self.subTest(args=args):
                self.host("desktop")
                self.assertIn("Which repository is `%s` for?" % ("/foreman " + args).strip(), self.slash(args, "k" + args))

    def test_a_folder_that_is_not_a_repository_asks_too(self):
        self.host("desktop")
        with mock.patch.object(commands, "locate", lambda *k, **kw: (self.nowhere, "process")):
            self.assertIn("Which repository", self.slash("status"))
        self.assertNotIn("Which repository", self.slash('status "%s"' % self.nowhere))  # a path that was named

    def test_yes_typed_before_the_repository_was_known_does_not_count(self):
        self.host("desktop")
        self.slash("merge 7 --yes --rebase")
        seen = []
        with mock.patch.dict(commands.SUBCOMMANDS, {"merge": (lambda rest, keys, platform: seen.append(rest) or "asked", "")}):
            self.assertIn("asked", self.slash("use 1"))
        self.assertEqual(seen, ["7 --rebase"])

    def test_the_newest_question_of_a_chat_is_the_one_open(self):
        self.host("desktop")
        self.slash("status")
        self.slash("review")
        self.slash("prs", "another")
        self.assertEqual(sorted(r["command"] for r in self.shown() if r["state"] == "choose"), ["/foreman prs", "/foreman review"])
        self.assertEqual(running.open_choice(("key",)).typed, "review")

    def test_an_old_question_is_not_answered(self):
        self.host("desktop")
        self.slash("status")
        running.open_choice(("key",)).asked -= running.CHOICE_SECONDS + 1
        self.assertIn("pinned", self.slash("use 1"))  # a plain /foreman use again
        self.assertEqual(running.CHOICE_SECONDS, panel_api.CHOICE_SECONDS)

    def test_with_nothing_to_offer_it_says_what_to_do(self):
        self.offered = []
        self.host("desktop")
        self.assertTrue(self.slash("status").startswith(gate.NO_REPOSITORY_HERE))

    def test_the_agents_tool_is_never_asked(self):
        self.host("tui", pick=self.root)
        self.assertIn("NO_REPOSITORY", commands.foreman_check_tool({}, task_id="key"))
        self.assertEqual(review.run_review("", ("key",))["verdict"], "NO_REPOSITORY")
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
