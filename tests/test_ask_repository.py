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

    def test_nor_in_a_terminal(self):
        self.host("tui", pick=self.other)
        seen = []
        with mock.patch.dict(commands.SUBCOMMANDS, {"merge": (self.needs_one(seen), "")}):
            self.slash("merge 7 --yes")
        self.assertEqual(seen, ["7"])

    def needs_one(self, seen):
        """A command that needs a repository, and notes what it was given once it has one."""
        def fn(rest, keys, platform):
            root, _how = board.resolve(keys, platform)
            return seen.append(rest) or "ran on %s" % root if root else board._no_repository()
        return fn

    def button(self, n):
        [card] = [r for r in self.shown() if r["state"] == "choose"]
        return "use %d --for %s" % (n, card["id"])

    def test_a_second_click_changes_nothing(self):
        self.host("desktop")
        self.slash("status")
        click = self.button(2)
        self.assertIn("using ", self.slash(click))
        self.assertIn("no longer open", self.slash(click))
        self.assertEqual(board.pinned(("key",)), os.path.normpath(self.other))

    def test_a_click_after_a_reload_changes_nothing(self):
        self.host("desktop")
        self.slash("status")
        click = self.button(1)
        running._choices.clear()  # what a reload does
        self.assertIn("no longer open", self.slash(click))
        self.assertIsNone(board.pinned(("key",)))
        self.assertEqual([r for r in self.shown() if r["state"] == "choose"], [])  # the dead card goes

    def test_only_one_of_two_answers_goes_on(self):
        self.host("desktop")
        self.slash("status")
        choice = running.open_choice(("key",))
        self.assertEqual([running.take_choice(("key",), choice) for _ in range(2)], [True, False])

    def test_an_abandoned_question_is_closed(self):
        self.host("desktop")
        self.slash("review")
        with mock.patch.dict(commands.SUBCOMMANDS, {"notify": (lambda *a: "ok", "")}):
            self.slash("notify")
        self.assertIsNone(running.open_choice(("key",)))
        self.assertEqual([r for r in self.shown() if r["state"] == "choose"], [])

    def test_the_answer_never_posts_a_rejection(self):
        self.host("desktop")
        for word in ("reject", "Reject"):  # a phone's keyboard writes a capital
            with self.subTest(word=word):
                self.slash(word + " 7 bad --yes", word)
                seen = []
                with mock.patch.dict(commands.SUBCOMMANDS, {"reject": (lambda *a: seen.append(a), "")}):
                    out = self.slash("use 1", word)
                self.assertIn("type `/foreman %s 7 bad`" % word, out)
                self.assertEqual((seen, board.pinned((word,))), ([], os.path.normpath(self.root)))

    def test_a_bare_use_shows_the_open_question(self):
        self.host("desktop")
        self.slash("status")
        question = str(running.open_choice(("key",)))
        self.offered.reverse()  # the list Foreman would make now has another order
        self.assertEqual(self.slash("use"), question)
        self.assertEqual(self.slash("result"), question)
        self.assertIn(os.path.normpath(self.root), self.slash("use 1"))

    def test_two_repositories_with_one_name_are_told_apart(self):
        twin = os.path.join(self.tmp, "twin", "repo")
        self.offered = [(self.root, "recent"), (twin, "recent"), (self.other, "recent")]
        self.host("tui", pick=None)
        labels = []
        board._CTX.ask_choice = lambda question, choices: labels.extend(c["label"] for c in choices)
        self.slash("status")
        self.assertEqual(labels, [self.root, twin, "other"])

    def test_a_messaging_chat_is_not_shown_whole_paths(self):
        self.host(pick=None)
        out = commands.handle_slash("status", session_key="key", platform="telegram")
        self.assertIn("/other", out)
        out += commands.handle_slash("use 2", session_key="key", platform="telegram").split("\n")[0]
        self.assertIn("using ", out)
        self.assertNotIn(self.tmp, out)

    def test_nor_two_that_read_alike(self):
        roots = [os.path.join(self.tmp, *p) for p in (("one", "src", "app"), ("two", "src", "app"), ("x", "lib"))]
        self.offered = [(r, "recent") for r in roots]
        choices = []
        self.host()
        board._CTX.ask_choice = lambda question, given: choices.extend(given)
        commands.handle_slash("status", session_key="key", platform="telegram")
        self.assertEqual([c["label"] for c in choices], ["one/src/app", "two/src/app", "lib"])
        self.assertNotIn(self.tmp, str([c["description"] for c in choices]))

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

    def test_the_agents_tool_neither_asks_nor_answers(self):
        self.host("desktop")
        self.slash("status")
        choice = running.open_choice(("key",))
        self.assertIn("NO_REPOSITORY", commands.foreman_check_tool({}, task_id="key"))
        self.assertIs(running.open_choice(("key",)), choice)
        self.assertEqual(review.run_review("", ("key",))["verdict"], "NO_REPOSITORY")
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
