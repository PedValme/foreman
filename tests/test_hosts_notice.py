"""The computer's own notice when something new waits for the person (``adapters/foreman_hosts/notice.py``): off until they
turn it on, per harness, and with nothing of the repository in it. No test shows one: the sender is replaced."""
import subprocess
from unittest import mock

from tests_support import GitRepoCase

from foreman.detector import MARKER
from foreman_hosts import claude_code, codex, codex_dialog, core, neutral, notice, opencode, pi


class Notices(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("a.py", "x = 1\n")
        self.commit("base")
        self.sent, self.problem = [], ""
        patch = mock.patch.object(notice, "send", lambda text: self.sent.append(text) or self.problem)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, module, attended=True, **request):
        request = dict({"cwd": self.root, "session": "s1", "attended": attended}, **request)
        return neutral.answer(module.host(request, {}) if module is pi else module.host(request), request)

    def typed(self, args, module=pi, attended=True):
        return self.ask(module, attended, event="command", args=args)["reply"]

    def test_nothing_is_shown_until_the_person_turns_it_on_and_only_there(self):
        self.ask(pi, event="notify", count=2)
        self.assertEqual(self.sent, [])
        self.assertIn("are off in pi", self.typed("notify"))
        self.assertIn("nobody is attending", self.typed("notify on", attended=False))
        self.assertEqual(self.sent, [])
        self.assertIn("are on in pi", self.typed("notify on"))
        self.ask(opencode, event="notify", count=2)
        self.assertEqual(len(self.sent), 1)  # the one that turning it on shows
        self.ask(pi, event="notify", count=2)
        self.assertEqual(self.sent[1:], ["2 waiting for you"])
        for count in (0, -1, True, "2", None):
            self.ask(pi, event="notify", count=count)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("are off in pi", self.typed("notify switch"))
        self.assertIn("are on in pi", self.typed("notify switch"))

    def test_a_computer_that_cannot_show_one_leaves_it_off(self):
        self.problem = "no such program"
        self.assertIn("they stay off: no such program", self.typed("notify on"))
        self.assertIn("are off", self.typed("notify"))

    def test_the_reviewers_setting_and_this_one_keep_each_other(self):
        self.typed("reviewer p/m high")
        self.typed("notify on")
        self.typed("reviewer default")
        self.assertIn("are on in pi", self.typed("notify"))

    def test_help_lists_it_where_it_is_and_not_in_claude_code(self):
        self.assertIn("/foreman notify", self.typed("help"))
        self.assertNotIn("notify", core.person_reply(claude_code.host({}), "help", self.root))

    def hook(self, event, **more):
        return codex.answer(dict({"hook_event_name": event, "session_id": "s1", "turn_id": "t1", "cwd": self.root}, **more), {})

    def test_codex_tells_what_a_turn_left_and_only_once(self):
        self.assertIn("needs your confirmation in a dialog", self.hook("UserPromptSubmit", prompt="foreman notify on")["reason"])
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="foreman notify me when done"))  # for the model
        notice._save(codex.host({}), True)
        for before, after, says in (((1, 1), (1, 1), []), ((1, 1), (3, 3), ["3 waiting for you"]), ((3, 3), (2, 2), []),
                                    ((0, 0), (0, 3), []), ((0, 3), (1, 4), ["4 waiting for you"]), (None, (2, 2), [])):
            self.sent.clear()
            with mock.patch.object(codex_dialog, "news", return_value=before):
                self.hook("UserPromptSubmit", prompt="do it")
            with mock.patch.object(codex_dialog, "news", return_value=after):
                self.hook("Stop")
                self.hook("Stop")
            self.assertEqual(self.sent, says)

    def test_codex_tells_what_the_end_of_the_turn_itself_found_and_not_while_the_agent_goes_on(self):
        skip = "@pytest.mark." + "skip"
        self.write("tests/test_cart.py", "def test_total():\n    assert True\n")
        self.commit("a test")
        notice._save(codex.host({}), True)
        for turn, mark, says in (("t1", "", []), ("t2", "  # " + MARKER + " flaky upstream", ["1 waiting for you"])):
            self.hook("UserPromptSubmit", prompt="do it", turn_id=turn)
            self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}, turn_id=turn)
            self.write("tests/test_cart.py", "import pytest\n\n" + skip + mark + "\ndef test_total():\n    assert True\n")
            out = self.hook("Stop", turn_id=turn)
            self.assertEqual((out or {}).get("decision"), None if mark else "block", out)
            self.assertEqual(self.sent, says)
            if not mark:
                self.write("tests/test_cart.py", "def test_total():\n    assert True\n")
                self.hook("Stop", turn_id=turn)
                self.assertEqual(self.sent, [])

    def test_codex_asks_before_it_changes(self):
        with mock.patch.object(codex_dialog, "is_there", return_value=True), mock.patch.object(codex_dialog, "ask", return_value="no") as asked:
            self.assertEqual(self.hook("UserPromptSubmit", prompt="foreman notify on")["reason"], codex.NOT_CONFIRMED)
            self.assertIn("Turn notices on this computer on?", asked.call_args[0][1])
            asked.return_value = "yes"
            self.assertIn("are on in Codex", self.hook("UserPromptSubmit", prompt="foreman notify on")["reason"])


class TheCommand(GitRepoCase):
    def test_the_text_is_an_argument_and_a_failure_is_said(self):
        with mock.patch.object(notice.sys, "platform", "darwin"):
            self.assertEqual(notice._command('1" & x')[-1], '1" & x')
            for ran, says in ((subprocess.CompletedProcess([], 0, b"", b""), ""), (subprocess.CompletedProcess([], 1, b"", b"denied\n"), "denied")):
                with mock.patch.object(notice.subprocess, "run", return_value=ran):
                    self.assertEqual(notice.send("x"), says)
            with mock.patch.object(notice.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
                self.assertTrue(notice.send("x"))
