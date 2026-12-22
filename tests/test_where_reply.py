"""The line of a reply that says which repository it is about: only when the person may not know, never in place of the
result."""
import os
import types
import unittest
from unittest import mock

import test_act
from test_board import KEYS, BoardCase, clean_diff, pr_item, pr_view
from test_hosts_standin import StandinCase
from foreman import board, commands, gate, panel_api, running, where

PINNED = "Foreman acts on repo, branch main (the repository pinned with /foreman use)."


class Replies(BoardCase):
    """``KEYS`` has the repository ``repo`` (acme/widgets) pinned; the chat's folder is another one unless said."""

    def setUp(self):
        super().setUp()
        self.github()
        self.gh.add(["pr", "view", "7"], pr_view(7))
        self.gh.add(["pr", "diff", "7"], clean_diff())
        self.gh.add(["pr", "list"], [pr_item(7, "Fix", "fix")])
        self.gh.add(["issue", "list"], [])
        self.other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(self.other)
        self.git("init", "-q", cwd=self.other)
        self._gate = gate._CTX
        self.at(self.other)

    def tearDown(self):
        gate._CTX = self._gate
        super().tearDown()

    def at(self, folder):
        gate._CTX = types.SimpleNamespace(session_cwd=lambda: folder)

    def slash(self, text, platform="local", keys=KEYS):
        return commands.handle_slash(text, session_key=keys[0], platform=platform)

    def test_another_folder_than_the_chats(self):
        lines = self.slash("verdict 7").splitlines()
        self.assertEqual(lines[0], PINNED + " This chat is in elsewhere.")
        self.assertTrue(lines[1].startswith("Foreman verdict for PR #7: CLEAN"), lines[1])

    def test_not_when_it_is_the_chats_own(self):
        os.makedirs(os.path.join(self.root, "deep"))
        for folder in (self.root, os.path.join(self.root, "deep")):
            self.at(folder)
            self.assertTrue(self.slash("verdict 7").startswith("Foreman verdict for PR #7"))

    def test_a_chat_with_no_folder_to_see(self):
        self.at(self.root)  # Hermes has one for a messaging chat; nobody there sees it
        self.assertEqual(self.slash("verdict 7", "telegram").splitlines()[0], PINNED)
        self.at("")
        self.assertEqual(self.slash("verdict 7").splitlines()[0], PINNED)
        with mock.patch.object(os, "getcwd", lambda: self.root):  # a terminal's own directory is one it sees
            self.assertTrue(self.slash("verdict 7", "cli").startswith("Foreman verdict"))
            self.assertEqual(self.slash("verdict 7").splitlines()[0], PINNED)  # a gateway's is not

    def test_the_agent_moved(self):
        with mock.patch.object(gate, "cwd_candidates", lambda *k, platform=None: [(self.root, gate.RECORDED)]):
            self.assertIn("(the terminal's directory for this session). This chat is in elsewhere.",
                          self.slash("verdict 7", keys=("another",)).splitlines()[0])

    def test_a_reply_that_says_it_says_it_once(self):
        for command in ("", "board", "status", "prs", "issues", "pipeline", "verdict 7 --repo acme/widgets", "use", "allow",
                        "notify", "help", "result", "use " + self.root):
            with self.subTest(command=command):
                self.assertNotIn("Foreman acts on", self.slash(command))

    def test_what_did_not_say_it_does_when_it_fails(self):
        self.gh.missing = True
        out = self.slash("prs")
        self.assertIn("GitHub is not available here", out)
        self.assertTrue(out.startswith(PINNED), out)
        self.assertTrue(self.slash("merge 7").startswith(PINNED))

    def test_the_repository_the_person_typed(self):
        self.assertTrue(self.slash("reject 7").startswith(PINNED))
        self.assertTrue(self.slash("reject 7 --repo acme/widgets").startswith("Foreman found no blockers in PR #7"))

    def test_a_question_is_still_a_question(self):
        for asked in (running.Choice("which?", "x", []), running.MergeCard("merge?", {}, {})):
            self.assertIs(where.run("x", lambda: board.resolve(KEYS) and asked), asked)

    def test_the_slug_is_a_word_of_its_own(self):
        with mock.patch.dict(commands.SUBCOMMANDS, {"probe": (lambda *a: board.resolve(KEYS) and self.said, "")}):
            for self.said, told in (("in ACME/widgets.", False), ("in acme/widgets-old", True), ("x/acme/widgets", True)):
                self.assertEqual(self.slash("probe").startswith("Foreman acts on"), told, self.said)

    def test_two_folders_of_one_name(self):
        twin = os.path.join(self.tmp, "copy", "repo")
        os.makedirs(twin)
        self.git("init", "-q", cwd=twin)
        self.at(twin)
        around = os.path.basename(os.path.dirname(self.root))
        first = self.slash("verdict 7").splitlines()[0]
        self.assertTrue(first.startswith("Foreman acts on %s/repo, branch main" % around), first)
        self.assertTrue(first.endswith("This chat is in copy/repo."), first)

    def test_a_folders_name_is_one_clean_line(self):
        with mock.patch.object(board.os.path, "basename", lambda p: "re\npo\x1b[2K\u202e"):
            line = where._line(self.root, board.PINNED, "telegram", "")
        self.assertEqual((line.count("\n"), "\x1b" in line, "\u202e" in line), (0, False, False))

    def test_a_folder_that_does_not_answer_is_not_waited_for(self):
        real = board._probe_all
        with mock.patch.object(board, "_probe_all", lambda paths: dict(real(paths), **{p: (False, None) for p in paths if p == self.other})), \
                mock.patch.object(where, "repository", side_effect=AssertionError("asked")):
            self.assertTrue(self.slash("verdict 7").startswith("Foreman verdict for PR #7"))

    def test_a_reply_is_never_lost_for_it(self):
        with mock.patch.object(where, "_line", side_effect=RuntimeError("boom")), self.assertLogs("foreman", "WARNING"):
            self.assertTrue(self.slash("verdict 7").startswith("Foreman verdict for PR #7"))
        self.assertIsNone(board.ACTED.get())

    def test_the_answer_to_which_repository_says_it_once(self):
        board._save_store({"pins": {}, "recent": [self.root]})
        board._CTX.ask_choice = None
        with mock.patch.object(gate, "cwd_candidates", lambda *k, platform=None: []):
            self.assertIn("Which repository is", self.slash("verdict 7"))
            self.at(self.other)
            out = self.slash("use 1")
        self.assertTrue(out.startswith("Foreman: using "), out)
        self.assertIn("Foreman verdict for PR #7", out)
        self.assertNotIn("Foreman acts on", out)

    def test_in_desktop_the_pane_keeps_the_result_first(self):
        board._CTX.session_viewers = lambda: [{"kind": "desktop"}]
        for grace in (60, 0):
            with self.subTest(grace=grace), mock.patch.object(running, "GRACE_SECONDS", grace):
                running._jobs.clear()
                out = self.slash("verdict 7")
                self.assertEqual(out.startswith(PINNED), bool(grace), out)
                for job in list(running._jobs.values()):
                    self.assertTrue(job.done.wait(30))
                shown = panel_api.read_commands(running._dir())[0]
                self.assertTrue(shown["headline"].startswith("Foreman verdict for PR #7"), shown["headline"])
                self.assertNotIn("Foreman acts on", shown["output"])
        lines = self.slash("result").splitlines()
        self.assertTrue(lines[0].startswith("Result of `/foreman verdict 7`"))
        self.assertTrue(lines[1].startswith(PINNED))
        self.assertTrue(lines[2].startswith("Foreman verdict for PR #7"))


class Clicks(test_act.Actions):
    def test_the_record_of_a_click_starts_with_its_result(self):
        self.assertTrue(self.click("verdict", number=7, cwd=self.tmp)[1]["text"].startswith("Foreman verdict for PR #7"))

    def test_a_merge_card_is_still_a_card(self):
        record = self.click("merge", number=7, cwd=self.tmp)[1]
        self.assertEqual((record["state"], record["where"]), ("confirm", ""))


for _name in [n for n in dir(test_act.Actions) if n.startswith("test_")]:
    setattr(Clicks, _name, None)


class Standin(StandinCase):
    def test_outside_hermes(self):
        plain = self.reply("verdict")
        self.assertTrue(plain.startswith("Foreman verdict for branch"), plain)
        self.reply("use " + self.other)
        self.git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q",
                 "--allow-empty", "-m", "first", cwd=self.other)
        lines = self.reply("verdict").splitlines()
        self.assertTrue(lines[0].startswith("Foreman acts on other, branch "), lines[0])
        self.assertTrue(lines[0].endswith("(the repository pinned with /foreman use). This chat is in repo."), lines[0])
        self.assertTrue(lines[1].startswith("Foreman "), lines[1])
        for name in ("board", "status"):
            self.assertNotIn("Foreman acts on", self.reply(name))
        self.assertIsNone(board.ACTED.get())


if __name__ == "__main__":
    unittest.main()
