"""Asking the person in Codex (``adapters/foreman_hosts/codex_dialog.py``): the real server over pipes, the real hook, and
a stand-in for Codex that answers the dialog."""
import json
import os
import re
import threading
import unittest
from unittest import mock

from tests_support import GitRepoCase

from foreman import board, gate, grants, review
from foreman.detector import MARKER
from foreman_hosts import codex, codex_dialog, core, panel

MARKED = "import pytest\n\n\n@pytest.mark." + "skip  # " + MARKER + " flaky\ndef test_total():\n    assert True\n"
SESSION = "sess-1"


class FakeCodex:
    """Codex at the other end of the server's pipes: it draws nothing, keeps each form, and answers as told."""

    def __init__(self, can_ask=True):
        self.cancelled = []
        self.forms, self.replies, self.pick = [], {}, None  # pick(form) -> the whole MCP result
        a, b = os.pipe()
        c, d = os.pipe()
        self.to, self.back = os.fdopen(b, "w", encoding="utf-8"), os.fdopen(c, encoding="utf-8")
        self.server = codex_dialog.Server(os.fdopen(a, encoding="utf-8"), os.fdopen(d, "w", encoding="utf-8"))
        self.threads = [threading.Thread(target=self.server.run, daemon=True), threading.Thread(target=self.read, daemon=True)]
        for t in self.threads:
            t.start()
        self.count, self.got = 0, threading.Condition()
        self.request("initialize", capabilities={"elicitation": {"form": {}}} if can_ask else {})

    def write(self, **message):
        self.to.write(json.dumps(dict(message, jsonrpc="2.0")) + "\n")
        self.to.flush()

    def read(self):
        for raw in self.back:
            m = json.loads(raw)
            if m.get("method") == "elicitation/create":
                self.forms.append(m["params"])
                self.write(id=m["id"], result=self.pick(m["params"]))
                continue
            with self.got:
                if m.get("method") == "notifications/cancelled":
                    self.cancelled.append(m["params"]["requestId"])
                else:
                    self.replies[m["id"]] = m
                self.got.notify_all()

    def request(self, method, **params):
        self.count += 1
        key = self.count
        self.write(id=key, method=method, params=params)
        with self.got:
            self.got.wait_for(lambda: key in self.replies, 20)
        return self.replies[key]

    def close(self):
        self.to.close()
        self.threads[0].join(10)
        self.server.stdout.close()
        self.threads[1].join(10)
        self.back.close()
        self.server.stdin.close()


def picks(value):
    return lambda form: {"action": "accept", "content": {codex_dialog.FIELD: value}}


class Inbox(GitRepoCase):
    def test_later_is_confirmed_for_the_head_shown_or_refused(self):
        h = codex.host({})
        row = {"number": 6, "current": True, "path": self.root, "head": "a" * 40, "why": "ready"}
        for args, key, action in (("6", "changes", "later"), ("#6 --undo", "put_off", "now")):
            prompt = "foreman later " + args
            with mock.patch.object(codex_dialog, "is_there", return_value=False):
                self.assertIn("needs your confirmation", codex.person_reply(h, prompt, self.root, SESSION))
            self.assertIn("user's decision", core.pre_shell(h, 'codex "' + prompt + '"', self.root)["message"])
            with mock.patch.object(codex_dialog, "is_there", return_value=True), \
                    mock.patch.object(codex_dialog, "ask", side_effect=["no", "yes"]) as dialog, \
                    mock.patch.object(panel, "answer", side_effect=[{key: [row]}, {key: [row]}, {"reply": "done"}]) as ask:
                self.assertEqual(codex.person_reply(h, prompt, self.root, SESSION), codex.NOT_CONFIRMED)
                self.assertIn(row["head"], dialog.call_args.args[1])
                self.assertEqual(ask.call_count, 1)
                self.assertEqual(codex.person_reply(h, prompt, self.root, SESSION), "done")
                self.assertEqual(ask.call_args.args[1], dict(event="act", action=action, cwd=self.root, session=SESSION,
                                                            number=6, repo=self.root, head=row["head"]))

    def test_the_dialog_names_the_repository_it_is_about(self):
        from foreman import detector, pipeline
        h, root = codex.host({}), detector.find_repo(self.root)
        with mock.patch.object(codex_dialog, "is_there", return_value=True), mock.patch.object(codex_dialog, "ask", side_effect=["no", "yes", "yes"]) as dialog:
            self.assertEqual(codex.person_reply(h, "foreman trials on", self.root, SESSION), codex.NOT_CONFIRMED)
            self.assertIn(root, dialog.call_args.args[1])
            self.assertEqual(pipeline.trials(), [])
            self.assertIn("is for trials now", codex.person_reply(h, "foreman trials on", self.root, SESSION))
            self.assertIn(root, pipeline.trials()[0])
            self.assertIn("Nothing was changed", codex.person_reply(h, "foreman unfollow acme/gone", self.root, SESSION))
            self.assertIn("acme/gone", dialog.call_args.args[1])

    def test_an_unreadable_store_cannot_start_a_notice_or_look_empty(self):
        from foreman import pipeline
        with open(pipeline._path(pipeline.PIPELINE_FILE), "w", encoding="utf-8") as fh:
            fh.write("{")
        self.assertIsNone(codex_dialog.waiting())
        box = codex_dialog._inbox()
        self.assertIn("inbox incomplete", str(codex_dialog.status_line({}, box["total"], box["certain"])))
        self.assertIsNone(codex_dialog.news())
        with mock.patch.object(codex_dialog, "_inbox", return_value=dict(box, total=2)):  # approvals that can be read
            server = codex_dialog.Server(None, None)
            self.addCleanup(server.listening.close)
            [shown] = server.respond("resources/read", {"uri": codex_dialog.STATUS_URI})["contents"]
        self.assertIn("inbox unavailable", shown["text"])
        self.assertNotIn("2 waiting", shown["text"])

    def test_waiting_uses_whole_change_evidence_and_ignores_history_and_put_off(self):
        from test_inbox import ready, card, A
        items = [ready(1), ready(2), ready(3, later={"head": A}), card(4, stage="ready"), card(5, stage="merged")]
        with mock.patch("foreman.pipeline.state", return_value=({"items": items}, None)):
            self.assertEqual(codex_dialog.waiting(), 2)


class Dialog(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("tests/test_cart.py", "def test_total():\n    assert True\n")
        self.commit("base")
        self.bound = (board._CTX, gate._CTX, review._CTX)
        self.codex = FakeCodex()
        self.addCleanup(self.codex.close)
        self.codex.request("tools/call", name="session", arguments={"id": SESSION})

    def tearDown(self):
        self.assertEqual(self.bound, (board._CTX, gate._CTX, review._CTX))
        super().tearDown()

    def hook(self, event, **more):
        return codex.answer(dict({"hook_event_name": event, "session_id": SESSION, "turn_id": "t1", "cwd": self.root}, **more), {})

    def shell(self, command):
        out = self.hook("PreToolUse", tool_name="Bash", tool_input={"command": command})
        return out and out["hookSpecificOutput"]["permissionDecisionReason"]

    def typed(self, text):
        return self.hook("UserPromptSubmit", prompt=text)["reason"]

    def marked(self):
        self.write("tests/test_cart.py", MARKED)
        self.git("add", "-A")
        self.assertIn("foreman allow <id>", self.shell("git commit -m x"))  # here the person can
        return grants.pending()[0]["id"]

    def test_what_foreman_cannot_read_is_the_persons_to_decide(self):
        command = "git push origin \"$BRANCH\""
        self.codex.pick = picks("yes")
        self.assertIsNone(self.shell(command))
        self.assertIn("The agent wants to run", self.codex.forms[0]["message"])
        self.codex.pick = picks("no")
        self.assertIn("The user said no", self.shell(command))
        for result in ({"action": "decline"}, {"action": "cancel"}, {"action": "accept"}, {"action": "accept", "content": {}},
                       {"action": "accept", "content": {codex_dialog.FIELD: "sure"}}, {"action": "decline", "content": {codex_dialog.FIELD: "yes"}}, None):
            self.codex.pick = lambda form, result=result: result
            self.assertIn("Nobody answered", self.shell(command), result)

    def test_the_dialog_shows_the_whole_call(self):
        self.codex.pick = picks("no")
        for command in ("git push --force origin \"$B\"", "git add -A && git commit -F /nope && rm -rf ../data"):
            self.shell(command)
            self.assertIn("in %s:\n%s" % (self.root, command), self.codex.forms[-1]["message"])
        self.shell("git push origin \"$B\" #" + "x" * 5000)
        self.assertIn("more characters)", self.codex.forms[-1]["message"])

    def test_a_server_that_dies_never_turns_a_refusal_into_a_pass(self):
        import io
        data = {"hook_event_name": "PreToolUse", "session_id": SESSION, "turn_id": "t1", "cwd": self.root, "tool_name": "Bash",
                "tool_input": {"command": "codex features disable hooks"}}
        broken = mock.MagicMock()
        broken.sendall.side_effect = BrokenPipeError()
        for connect in ({"return_value": (broken, "t")}, {"side_effect": ConnectionResetError()}):
            out = io.StringIO()
            with mock.patch.object(codex_dialog, "_connect", **connect):
                self.assertEqual(codex.main(io.StringIO(json.dumps(data)), out, {}), 0)
            self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_subagents_server_does_not_take_the_door_and_a_dead_ones_is_taken(self):
        self.codex.pick = picks("no")
        other = FakeCodex()
        other.pick = picks("yes")
        other.request("tools/call", name="session", arguments={"id": SESSION})
        self.assertIn("The user said no", self.shell("git push origin \"$B\""))
        self.assertEqual(other.forms, [])
        self.codex.close()  # the first ends: the next prompt of the one that is left opens the way again
        self.codex.close = other.close
        other.request("tools/call", name="session", arguments={"id": SESSION})
        self.assertIsNone(self.shell("git push origin \"$B\""))

    def test_a_form_nobody_waits_for_is_taken_away(self):
        waits = threading.Event()
        self.addCleanup(waits.set)
        self.codex.pick = lambda form: waits.wait(20) and None
        with mock.patch.object(codex_dialog, "ANSWER_SECONDS", 0.2):
            self.assertIn("Nobody answered", self.shell("git push origin \"$B\""))
        waits.set()
        with self.codex.got:
            self.assertTrue(self.codex.got.wait_for(lambda: self.codex.cancelled, 10))
        self.assertEqual(self.codex.cancelled, ["foreman-1"])

    def test_the_agents_tool_can_only_look(self):
        import io
        for request in ({"event": "command", "args": "reviewer gpt-x low", "attended": True},
                        {"event": "act", "action": "allow", "id": "3f2a3f2a", "path": self.root, "attended": True}):
            out = io.StringIO()
            codex.main(io.StringIO(json.dumps(dict(request, cwd=self.root))), out, {})
            self.assertEqual(out.getvalue(), "", request)
        self.assertFalse(os.path.exists(os.path.join(grants.store_dir(), "config.json")))

    def test_a_blocker_is_never_asked_about(self):
        self.codex.pick = picks("yes")
        self.write("tests/test_cart.py", MARKED.replace(MARKER, "x"))
        self.git("add", "-A")
        self.assertIn("test-skipped", self.shell("git commit -m x"))
        self.assertIn("Merging is the user's decision", self.shell("gh pr merge 3"))
        self.assertEqual(self.codex.forms, [])

    def test_every_form_has_a_required_field_and_starts_on_the_answer_that_does_nothing(self):
        # Codex accepts by itself, with full access, a form with no fields (its source, 0.180.0)
        self.codex.pick = picks("no")
        self.shell("git push origin \"$BRANCH\"")
        self.typed("foreman allow " + self.marked())
        self.assertEqual(len(self.codex.forms), 2)
        for form in self.codex.forms:
            schema = form["requestedSchema"]
            self.assertEqual(schema["required"], [codex_dialog.FIELD])
            self.assertEqual(schema["properties"][codex_dialog.FIELD]["enum"][0], "no")

    def test_an_exception_is_allowed_only_once_confirmed(self):
        wanted = self.marked()
        for result in ({"action": "cancel"}, picks("no")(None)):
            self.codex.pick = lambda form, result=result: result
            self.assertEqual(self.typed("foreman allow " + wanted), codex.NOT_CONFIRMED)
        self.assertEqual(len(grants.pending()), 1)
        self.codex.pick = picks("yes")
        self.assertIn("allowed " + wanted, self.typed("foreman allow " + wanted))
        for shown in ("tests/test_cart.py:4", MARKER + " flaky", "It covers that marked line"):  # what they say yes to
            self.assertIn(shown, self.codex.forms[-1]["message"])
        asked = len(self.codex.forms)
        self.assertNotIn("allowed", self.typed("foreman allow 0000ffff"))
        self.assertEqual(len(self.codex.forms), asked)  # nothing waits with that id: nothing to ask
        self.assertIsNone(self.shell("git commit -m x"))

    def test_the_reviewer_changes_only_once_confirmed(self):
        self.codex.pick = picks("no")
        self.assertEqual(self.typed("foreman reviewer gpt-x low"), codex.NOT_CONFIRMED)
        self.codex.pick = picks("yes")
        self.assertIn("reviewer set", self.typed("foreman reviewer gpt-x low"))

    def test_the_reviewer_is_picked_from_codexs_own_models(self):
        catalog = json.dumps({"models": [
            {"slug": "gpt-big", "visibility": "list", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "persistent"}, {"effort": "high"}]},
            {"slug": "gpt-hidden", "visibility": "hide", "supported_reasoning_levels": []}]})
        self.assertIn("foreman reviewer choose", self.typed("foreman reviewer"))
        there = mock.patch.object(core, "harness_program", return_value="codex")  # on Windows it must be on the PATH
        there.start()
        self.addCleanup(there.stop)
        with mock.patch.object(core, "run_session", return_value=(0, catalog, "")) as ran:
            self.codex.pick = lambda form: picks("gpt-big" if "Which model" in form["message"] else "high")(form)
            self.assertIn("gpt-big at effort high", self.typed("foreman reviewer choose"))
            self.assertEqual([f["requestedSchema"]["properties"][codex_dialog.FIELD]["enum"] for f in self.codex.forms],
                             [["keep", "gpt-big"], ["keep", "usual", "low", "high"]])
            (argv, said, seconds, _env), more = ran.call_args
            self.assertEqual((argv[1:], said, seconds), (["debug", "models"], "", 15))  # it lists: no session, no prompt
            self.assertNotIn(self.root, more["cwd"])
            self.codex.pick = lambda form: picks("gpt-big")(form) if "Which model" in form["message"] else {"action": "cancel"}
            self.assertEqual(self.typed("foreman reviewer choose"), codex.NOT_CONFIRMED)
            self.codex.pick = lambda form: picks("gpt-big" if "Which model" in form["message"] else "usual")(form)
            self.assertNotIn("at effort", self.typed("foreman reviewer choose"))
            for answer in (picks("keep"), lambda form: {"action": "cancel"}):
                self.codex.pick = answer
                self.assertEqual(self.typed("foreman reviewer choose"), codex.NOT_CONFIRMED)
        for failed in ((1, "", "no such command"), (0, "not json", ""), (0, "[]", "")):
            with mock.patch.object(core, "run_session", return_value=failed):
                self.assertIn("did not list its models", self.typed("foreman reviewer choose"))

    def test_a_merge_asks_its_own_question_and_runs_again_with_the_answer(self):
        runs = []

        def reply(h, request):
            runs.append(request["answer"])
            self.assertTrue(h.attended())
            return {"reply": "merged"} if request["answer"] else {"question": {"id": "q1", "question": "`/foreman reject 7 [note]` posts these.\nMerge PR #7 (abc1234)?", "options": [
                {"value": "merge", "label": "Merge PR #7"}, {"value": "cancel", "label": "Cancel"}]}}
        with mock.patch.object(codex.neutral, "answer", side_effect=reply):
            self.codex.pick = lambda form: {"action": "cancel"}
            self.assertEqual(self.typed("foreman merge 7"), codex.NOT_CONFIRMED)
            self.assertEqual(runs, [None])
            self.codex.pick = picks("merge")
            self.assertEqual(self.typed("foreman merge 7"), "merged")
        self.assertEqual(runs[1:], [None, {"id": "q1", "value": "merge"}])
        for form in self.codex.forms:  # the command as Codex's prompt takes it
            self.assertIn("`foreman reject 7 [note]` posts these.\nMerge PR #7 (abc1234)?", form["message"])
        self.assertEqual(self.codex.forms[0]["requestedSchema"]["properties"][codex_dialog.FIELD]["enum"][0], "cancel")

    def test_a_rejection_posts_only_what_the_dialog_showed(self):
        form = {"problem": None, "slug": "acme/widgets", "path": self.root, "head": "a" * 40, "digest": "b" * 64, "before": "BEFORE ",
                "note_heading": "NOTE ", "after": " AFTER", "needs_note": True}
        sent = []

        def answer(h, request):
            sent.append(request)
            return form if request["event"] == "view" else {"reply": "posted"}
        with mock.patch.object(panel, "answer", side_effect=answer):
            self.assertIn("add a note", self.typed("foreman reject 7"))
            self.codex.pick = picks("no")
            self.assertEqual(self.typed("foreman reject 7 --close not needed"), codex.NOT_CONFIRMED)
            self.assertNotIn("act", [r["event"] for r in sent])
            self.codex.pick = picks("yes")
            self.assertEqual(self.typed("foreman reject #7\t--close\tnot needed"), "posted")
        self.assertIn("BEFORE NOTE not needed AFTER", self.codex.forms[-1]["message"])
        self.assertIn("and close it", self.codex.forms[-1]["message"])
        self.assertEqual({k: sent[-1][k] for k in ("number", "note", "close", "head", "digest", "repo")},
                         {"number": 7, "note": "not needed", "close": True, "head": "a" * 40, "digest": "b" * 64, "repo": self.root})

    def test_another_session_or_a_closed_one_finds_nobody(self):
        self.codex.pick = picks("yes")
        with self.assertRaises(codex_dialog.Nobody):
            codex_dialog.ask("another", "q", [("yes", "Yes")])
        self.codex.close()
        self.codex.close = lambda: None
        self.assertFalse(codex_dialog.is_there(SESSION))
        self.assertIn("Codex cannot ask", self.shell("git push origin \"$BRANCH\""))

    def test_a_stranger_at_the_door_is_not_heard(self):
        import socket
        with open(codex_dialog._door(SESSION), encoding="utf-8") as fh:
            port = json.load(fh)["port"]
        self.codex.pick = picks("yes")
        with socket.create_connection(("127.0.0.1", port), 5) as conn:
            conn.sendall(json.dumps({"token": "x", "message": "q", "options": [["yes", "Yes"]]}).encode() + b"\n")
            self.assertEqual(conn.recv(100), b"")
        self.assertEqual(self.codex.forms, [])

    def test_the_model_sees_one_tool_and_it_only_reads(self):
        tools = self.codex.request("tools/list")["result"]["tools"]
        seen = [t["name"] for t in tools if "model" in t.get("_meta", {}).get("ui", {}).get("visibility", ["model"])]
        self.assertEqual(seen, ["foreman_check"])
        self.write("tests/test_cart.py", MARKED.replace(MARKER, "x"))
        with mock.patch.dict(os.environ, {"HOME": self.tmp, "USERPROFILE": self.tmp}):
            said = self.codex.request("tools/call", name="foreman_check", arguments={"path": self.root})["result"]
            self.assertEqual(json.loads(said["content"][0]["text"])["verdict"], "BLOCKED")
            self.assertTrue(self.codex.request("tools/call", name="foreman_check", arguments={"path": "x"})["result"]["isError"])
        self.assertIn("error", self.codex.request("tools/call", name="merge", arguments={}))

    def test_the_status_line_says_what_waits(self):
        def line():
            state = {"thread": {"model": {"display_name": "GPT"}, "workspace": {"cwd": self.root}}}
            got = self.codex.request("resources/read", uri=codex_dialog.STATUS_URI, _meta={"com.openai/codex-statusline-state": state})
            return got["result"]["contents"][0]["text"]
        self.assertNotIn("waiting", line())
        self.marked()
        self.assertIn("Foreman: 1 waiting for you", line())
        self.assertIn("GPT", line())

    def test_the_board_is_in_codexs_words(self):
        said = self.typed("foreman")
        self.assertIn("Foreman board", said)
        self.assertIsNone(re.search(r"/foreman ", said), said)


if __name__ == "__main__":
    unittest.main()
