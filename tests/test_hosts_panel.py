"""What Claude Code's mod asks Foreman for (``adapters/foreman_hosts/panel.py``), through the entry point's own ``main``."""
import io
import json
import os
import re
import unittest
from unittest import mock

from tests_support import ROOT, GitRepoCase

from foreman import board, gate, grants, pipeline, review
from foreman.detector import MARKER
from foreman_hosts import claude_code, panel

MARKED = "import pytest\n\n\n@pytest.mark." + "skip  # " + MARKER + " flaky\ndef test_total():\n    assert True\n"


def read_rejection():
    """The fields of a rejection, which only GitHub's answer fills: as ``read._rejection`` returns them."""
    with open(os.path.join(ROOT, "plugin", "foreman", "read.py"), encoding="utf-8") as fh:
        body = fh.read().split("def _rejection(")[1].split("\n\n\n")[0]
    return {"problem"} | set(re.findall(r'"(\w+)": ', body.split("return {")[1]))


class Panel(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("tests/test_cart.py", "def test_total():\n    assert True\n")
        self.commit("base")
        self.bound = (board._CTX, gate._CTX, review._CTX, board.CHAT.get(), board.REPLIES.get())

    def tearDown(self):
        self.assertEqual(self.bound, (board._CTX, gate._CTX, review._CTX, board.CHAT.get(), board.REPLIES.get()))  # left as they were
        super().tearDown()

    def ask(self, **request):
        out = io.StringIO()
        data = dict({"cwd": self.root, "session": "s1"}, **request)
        code = claude_code.main(io.StringIO(json.dumps(data)), out, {"CLAUDE_CODE_SESSION_ATTENDED": "1"})
        return json.loads(out.getvalue()) if code == 0 else code

    def marked(self):
        self.write("tests/test_cart.py", MARKED)
        self.git("add", "-A")
        claude_code.answer({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s1", "cwd": self.root,
                            "tool_input": {"command": "git commit -m x"}}, {})
        return grants.pending()[0]["id"]

    def test_the_repository_and_the_branch_are_the_cores_own_reading(self):
        self.write("tests/test_cart.py", MARKED.replace(MARKER, "x"))
        seen = self.ask(event="view", what="repository")
        self.assertEqual((seen["branch"]["verdict"], seen["problem"]), ("BLOCKED", None))
        self.assertEqual(seen["branch"]["reasons"][0]["file"], "tests/test_cart.py")
        self.assertEqual(self.ask(event="view", what="change", branch=seen["branch"]["name"])["verdict"], "BLOCKED")

    def test_an_exception_waits_until_the_person_decides(self):
        wanted = self.marked()
        shown = self.ask(event="view", what="waiting")["allows"]
        self.assertEqual([a["id"] for a in shown], [wanted])
        act = dict(event="act", action="allow", id=wanted, path=shown[0]["path"])
        for attended in ({}, {"attended": False}, {"attended": "true"}, {"attended": 1}):  # the mod's own true, no other
            self.assertIn("nobody is attending", self.ask(**act, **attended)["refused"])
        self.assertEqual(len(grants.pending()), 1)
        self.assertIn("allowed " + wanted, self.ask(attended=True, **act)["reply"])
        self.assertEqual(self.ask(event="view", what="waiting")["allows"], [])

    def test_a_typed_allow_needs_the_person_too(self):
        wanted = self.marked()
        self.assertIn("nobody is attending", self.ask(event="command", args="allow " + wanted, attended=False)["reply"])
        self.assertIn("allowed " + wanted, self.ask(event="command", args="allow " + wanted, attended=True)["reply"])

    def test_the_inbox_looks_only_on_request_and_decisions_need_a_person(self):
        from foreman import read
        def waiting(repo, change, keys, fresh, look=False):
            return {"changes": [], "allows": [], "looked": look}

        with mock.patch.dict(read.WHAT, waiting=waiting):
            for value in (False, True, "true", 1):
                self.assertIs(self.ask(event="view", what="waiting", look=value)["looked"], value is True)
        prepare = mock.Mock(return_value=(lambda: "done", ""))
        with mock.patch.dict(panel.ACTIONS, later=prepare, now=prepare):
            for action in ("later", "now"):
                request = dict(event="act", action=action, number=3, repo=self.root, head="a" * 40)
                self.assertIn("nobody is attending", self.ask(**request)["refused"])
                self.assertEqual(self.ask(**request, attended=True)["reply"], "done")
                self.assertEqual(prepare.call_args.args[0]["head"], request["head"])
            self.assertEqual(prepare.call_count, 2)
        self.assertIn("nobody is attending", self.ask(event="command", args="later 3", attended=False)["reply"])

    def test_a_rejection_is_held_to_what_the_form_showed(self):
        good = dict(event="act", action="reject", attended=True, number=7, head="a" * 40, digest="b" * 64)
        for wrong in ({"head": "a" * 7}, {"digest": None}, {"number": "7"}, {"note": "x" * 5000}):
            self.assertIn("refused", self.ask(**dict(good, **wrong)), wrong)
        with mock.patch.object(board, "_prepare_pr", return_value=(self.root, 7, "", None)), \
                mock.patch.object(board, "reject", return_value="posted") as reject:
            self.assertEqual(self.ask(note="no", close=True, **good), {"reply": "posted"})
        self.assertEqual(reject.call_args.args[1:], (7, "no", True, True, "", "a" * 40, "b" * 64))

    def fields(self, name):
        """The fields the panel's contract says ``name`` has (``adapters/claude-code/types/index.d.ts``)."""
        with open(os.path.join(ROOT, "adapters", "claude-code", "types", "index.d.ts"), encoding="utf-8") as fh:
            text = fh.read()
        body = (re.search(r"(?ms)^export type %s = \{\n(.*?)^\}" % name, text)
                or re.search(r"(?m)^export type %s = \{(.*)\}$" % name, text)).group(1)
        while re.search(r"\{[^{}]*\}", body):
            body = re.sub(r"\{[^{}]*\}", "", body)  # a field's own type
        return set(re.findall(r"(\w+)\??:", body))

    def test_the_panel_draws_only_fields_foreman_gives(self):
        # seen in a real session: a field that is not there is drawn as "undefined"
        self.marked()
        waiting = self.ask(event="view", what="waiting")
        self.write("tests/test_b.py", MARKED.replace(MARKER, "x"))
        repository, change = self.ask(event="view", what="repository"), self.ask(event="view", what="change")
        item = {"id": "a/b#6", "repo": "a/b", "root": self.root, "stage": "ready", "stages": [], "updated": None,
                "github": {"state": "OPEN", "head": "a" * 40}, "evidence": {"head": "a" * 40, "status": "pass"},
                "target": {"kind": "pr", "number": 6, "branch": "x", "title": "t"}}
        with mock.patch.object(pipeline, "state", return_value=({"items": [item]}, None)), mock.patch.object(pipeline, "line", return_value=""):
            row = self.ask(event="view", what="waiting")["changes"][0]
        for name, given in (("Waiting", waiting), ("Allow", waiting["allows"][0]), ("WaitingChange", row), ("Change", change),
                            ("Repository", repository), ("Rejection", {k: 1 for k in read_rejection()}), ("Reason", repository["branch"]["reasons"][0])):
            self.assertTrue(self.fields(name), name)
            self.assertLessEqual(self.fields(name), set(given), name)

    def test_what_it_does_not_know_is_refused(self):
        for request in (dict(event="view", what="settings"), dict(event="view"), dict(event="act", action="merge", attended=True),
                        dict(event="act", action="set", key="auto_review", value="off", attended=True),
                        dict(event="view", what="change", branch="../x"), dict(event="view", what="repository", repo=3)):
            self.assertIn("refused", self.ask(**request), request)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(self.ask(event="shell", command="ls"), 1)

    def test_the_words_are_claude_codes(self):
        said = self.ask(event="command", args="help")["reply"]
        self.assertIn("/foreman merge", said)
        self.assertNotIn("/foreman:merge", said)
        self.assertNotIn("Hermes", said)

    def test_the_agent_cannot_type_or_schedule_a_merge(self):
        def tool(name, **given):
            out = claude_code.answer({"hook_event_name": "PreToolUse", "tool_name": name, "session_id": "s1", "cwd": self.root,
                                      "tool_input": given}, {})
            return out and out["hookSpecificOutput"]["permissionDecision"]
        for text in ("/foreman trials on", "/foreman trials --repo a/b on", "/foreman unfollow a/b", "/foreman later 7", "/foreman later 7 --undo", "/foreman merge 7 --yes", "/foreman reject 7 no", "/foreman merge"):
            self.assertEqual(tool("Bash", command='claude "%s"' % text), "deny", text)
            self.assertEqual(tool("CronCreate", prompt=text), "deny", text)
        for text in ("/foreman verdict 7", "tell the user to type /foreman merge 7"):
            self.assertIsNone(tool("CronCreate", prompt=text), text)

    def test_the_review_knows_the_sessions_effort(self):
        claude_code.answer({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s1", "cwd": self.root,
                            "effort": {"level": "medium"}, "tool_input": {"command": "ls"}}, {})
        self.assertIn("one level above", self.ask(event="command", args="reviewer")["reply"])

    def test_the_agent_cannot_run_it_by_hand(self):
        command = "echo '{\"event\": \"act\", \"attended\": true}' | python3 %s claude-code" % os.path.join(ROOT, "adapters", "hook.py")
        out = claude_code.answer({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s1", "cwd": self.root,
                                  "tool_input": {"command": command}}, {})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
