"""A /foreman command a Desktop window waits for: one run however often it is sent, an answer before the window's
deadline, a result that is never lost and a death that is never silent. No test waits for a clock: a command ends
when the test lets it."""
import json
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import tests_support  # noqa: F401  first: it puts plugin/ on sys.path
from foreman import board, commands, gate, grants, panel_api, running

WAIT = 20  # seconds a test gives something that takes milliseconds


class Window:
    """The part of Hermes's plugin context a command uses, with the clients attached to the chat."""

    def __init__(self, *kinds):
        self.kinds, self.posted, self.asked = kinds, [], []

    def session_viewers(self):
        return [{"name": None, "kind": k} for k in self.kinds]

    def post_message(self, text):
        self.posted.append(text)

    def ask_choice(self, question, choices):
        self.asked.append(question)
        return None


class RunningCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="foreman-running-")
        self._old = (grants.STORE_DIR_OVERRIDE, board._CTX)
        grants.STORE_DIR_OVERRIDE = os.path.join(self.tmp, "store")
        running._jobs.clear()
        self.release = threading.Event()
        self.runs = []

    def tearDown(self):
        self.release.set()
        self.settle()
        running._jobs.clear()
        grants.STORE_DIR_OVERRIDE, board._CTX = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def settle(self):
        """Until every command thread has ended."""
        for t in threading.enumerate():
            if t.name.startswith("foreman-") and t is not threading.current_thread():
                t.join(WAIT)

    def slow(self, text="Foreman: done.\nmore"):
        def work():
            self.runs.append(1)
            self.release.wait(WAIT)
            if isinstance(text, BaseException):
                raise text
            return text
        return work

    def run_slow(self, ctx=None, command="/foreman review 7", sessions=("key", "chat"), work=None):
        return running.run(work or self.slow(), "review", command, list(sessions), ctx, grace=0.05)

    def shown(self):
        return panel_api.read_commands(os.path.join(grants.store_dir(), "running"))

    # ─── one run ─────────────────────────────────────────────────────────────

    def test_a_quick_command_answers_in_the_chat_and_stays_in_the_pane(self):
        ctx = Window("desktop")
        out = running.run(lambda: "Foreman: CLEAN", "status", "/foreman status", ["key"], ctx, grace=WAIT)
        self.assertEqual(out, "Foreman: CLEAN")
        [kept] = self.shown()
        self.assertEqual((kept["state"], kept["read"], kept["output"]), ("done", True, "Foreman: CLEAN"))
        self.assertEqual(ctx.posted, [])

    def test_a_slow_one_is_acknowledged_shown_and_its_result_kept(self):
        ctx = Window("desktop")
        out = self.run_slow(ctx)
        self.assertIn("`/foreman review 7` started", out)
        self.assertIn("/foreman result", out)
        [live] = self.shown()
        self.assertEqual((live["state"], live["command"], live["sessions"]), ("running", "/foreman review 7", ["key", "chat"]))
        self.assertIn("still running", running.cmd_result("", ("key",)))
        self.release.set()
        self.settle()
        [ended] = self.shown()
        self.assertEqual((ended["state"], ended["headline"], ended["read"]), ("done", "Foreman: done.", False))
        self.assertEqual(ended["output"], "Foreman: done.\nmore")
        self.assertEqual(len(ctx.posted), 1)
        self.assertIn("finished: Foreman: done.", ctx.posted[0])
        self.assertEqual(running.cmd_result("", ("other",)).count("no command"), 1)  # another chat's stays its own
        self.assertIn("Foreman: done.\nmore", running.cmd_result("", ("key",)))
        self.assertTrue(self.shown()[0]["read"])  # it leaves the strip; the pane keeps it
        self.assertIn("Foreman: done.\nmore", running.cmd_result("", ("key",)))  # and can be read again

    def test_the_same_command_sent_again_joins_the_run(self):
        first, second = self.run_slow(), self.run_slow()
        self.assertIn("started", first)
        self.assertIn("/foreman result", second)
        self.release.set()
        self.settle()
        self.assertEqual(len(self.runs), 1)

    def test_typed_again_after_the_end_it_runs_again(self):
        self.release.set()
        for n in (1, 2):
            self.assertEqual(running.run(self.slow(), "status", "/foreman", ["key"], None, grace=WAIT), "Foreman: done.\nmore")
            self.assertEqual(len(self.runs), n)

    def test_every_write_of_a_record_goes_to_the_profile_that_ran_it(self):
        import contextvars
        profile = contextvars.ContextVar("profile", default="default")
        beaten = threading.Event()
        real = running._save

        def save(record):
            real(record)
            if threading.current_thread().name == "foreman-beat":
                beaten.set()
        profile.set("named")
        with mock.patch.object(grants, "store_dir", lambda: os.path.join(self.tmp, profile.get())), \
                mock.patch.object(running, "BEAT_SECONDS", 0.001), mock.patch.object(running, "_save", save):
            self.run_slow()
            self.assertTrue(beaten.wait(WAIT))
            self.release.set()
            self.settle()
            self.assertEqual(running.records()[0]["state"], "done")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "default")))

    def test_another_chat_or_another_command_is_another_run(self):
        self.run_slow()
        self.run_slow(sessions=("other",))
        self.run_slow(command="/foreman review 8")
        self.assertEqual(len(self.shown()), 3)

    def test_a_reloaded_plugin_joins_the_run_its_old_copy_started(self):
        self.run_slow()
        running._jobs.clear()  # what a reload does to the module
        self.assertIn("/foreman result", self.run_slow())
        self.assertEqual(len(self.runs), 1)

    def test_the_command_keeps_the_context_of_the_chat(self):
        import contextvars
        chat = contextvars.ContextVar("chat")
        chat.set("this one")
        self.assertEqual(running.run(chat.get, "status", "/foreman", ["key"], None, grace=WAIT), "this one")

    def quick(self, n, session="key"):
        self.assertEqual(running.run(lambda: "quick", "status", "/foreman status %d" % n, [session], None, grace=WAIT), "quick")

    def test_result_is_the_one_that_went_on_not_what_the_chat_already_showed(self):
        self.quick(0)
        self.assertIn("no command", running.cmd_result("", ("key",)))
        self.run_slow()
        self.quick(1)
        self.assertIn("`/foreman review 7` is still running", running.cmd_result("", ("key",)))
        self.release.set()
        self.settle()
        self.quick(2)
        self.assertIn("Foreman: done.\nmore", running.cmd_result("", ("key",)))
        self.release.clear()
        self.run_slow(command="/foreman review 8")
        self.assertIn("review 8` is still running", running.cmd_result("", ("key",)))  # before one already read

    def test_quick_commands_never_push_out_a_result_to_read(self):
        self.run_slow()
        self.release.set()
        self.settle()
        for n in range(running.MAX_RECORDS + 3):
            self.quick(n, "other")
        shown = self.shown()
        self.assertEqual(len(shown), panel_api.MAX_COMMANDS)
        self.assertEqual([r["command"] for r in shown if not r["read"]], ["/foreman review 7"])
        self.assertIn("Foreman: done.\nmore", running.cmd_result("", ("key",)))

    def test_the_pane_shows_every_command_that_is_kept(self):
        self.assertEqual(panel_api.MAX_COMMANDS, running.MAX_RECORDS)
        for n in range(running.MAX_RECORDS):
            self.quick(n)
        self.assertEqual(len(self.shown()), running.MAX_RECORDS)

    def test_with_the_panel_off_it_is_suggested(self):
        where = running._dir()
        self.assertIn(running.PANEL_OFF, self.run_slow())
        panel_api.mark_seen(where)
        out = self.run_slow(command="/foreman review 8")
        self.assertNotIn(running.PANEL_OFF, out)
        self.assertIn("in Foreman's pane", out)
        old = time.time() - 2 * panel_api.SEEN_SECONDS
        os.utime(os.path.join(where, panel_api.SEEN_FILE), (old, old))
        self.assertFalse(running.panel_on())
        panel_api.mark_seen(where)  # an old mark is renewed
        self.assertTrue(running.panel_on())

    # ─── a death is never silent ─────────────────────────────────────────────

    def test_an_exception_is_a_visible_failure(self):
        for error in (ValueError("no gh"), SystemExit(3)):
            with self.subTest(error=error), self.assertLogs("foreman.running", "WARNING"):
                ctx = Window("desktop")
                self.release.clear()
                self.run_slow(ctx, command="/foreman review %s" % type(error).__name__, work=self.slow(error))
                self.release.set()
                self.settle()
                self.assertEqual(self.shown()[0]["state"], "failed")
                self.assertIn("failed", ctx.posted[0])
                self.assertIn("Foreman failed: " + type(error).__name__, running.cmd_result("", ("key",)))

    def test_a_run_whose_process_is_gone_reads_as_interrupted(self):
        record = {"id": "a" * 12, "command": "/foreman merge 7", "sessions": ["key"], "state": "running",
                  "started": time.time() - 90, "beat": time.time() - 60, "finished": None, "text": "", "background": True,
                  "delivered": False}
        running._save(record)
        [seen] = self.shown()
        self.assertEqual((seen["state"], seen["elapsed"]), ("interrupted", 30))
        out = running.cmd_result("", ("key",))
        self.assertIn("was interrupted", out)
        self.assertIn("look at the pull request first", out)
        self.assertTrue(self.shown()[0]["read"])

    def test_the_beat_never_writes_over_the_result(self):
        with mock.patch.object(running, "BEAT_SECONDS", 0.001):
            self.run_slow()
            self.release.set()
            self.settle()
        self.assertEqual(running.records()[0]["state"], "done")

    def test_both_readers_agree_on_silence(self):
        self.assertEqual((running.STALE_SECONDS, running.RUNNING_DIR), (panel_api.STALE_SECONDS, panel_api.RUNNING_DIR))
        self.assertGreater(running.STALE_SECONDS, 3 * running.BEAT_SECONDS)

    def test_old_records_are_deleted_and_running_ones_kept(self):
        now = time.time()
        for i in range(running.MAX_RECORDS + 5):
            running._save({"id": "%012x" % i, "command": "x", "sessions": ["k"], "state": "done", "started": now - i,
                           "beat": now, "finished": now, "text": "", "delivered": True})
        running._save({"id": "f" * 12, "command": "x", "sessions": ["k"], "state": "running",
                       "started": now - 2 * running.KEEP_SECONDS, "beat": now, "finished": None, "text": ""})
        ids = [r["id"] for r in running.records()]
        self.assertEqual(len(ids), running.MAX_RECORDS)
        self.assertIn("f" * 12, ids)
        self.assertEqual(len(os.listdir(running._dir())), running.MAX_RECORDS)

    # ─── /foreman, by surface ────────────────────────────────────────────────

    def slash(self, ctx, args="probe", platform="local", **more):
        board._CTX = ctx
        seen = {}

        def probe(rest, keys, platform):
            seen.update(thread=threading.current_thread().name, may_ask=running.may_ask(), asker=board._asker())
            return "ok"
        with mock.patch.dict(commands.SUBCOMMANDS, {"probe": (probe, "")}), \
                mock.patch.object(running, "GRACE_SECONDS", WAIT), mock.patch.object(gate, "turned_off", lambda: False):
            seen["out"] = commands.handle_slash(args, session_key="key", session_id="sid", platform=platform, **more)
        return seen

    def test_only_a_window_moves_a_command_to_its_own_thread(self):
        for kinds, moved in ((("desktop",), True), (("tui", "desktop"), True), (("webapp",), True), (("tui",), False),
                             ((None,), False), ((), False)):
            with self.subTest(kinds=kinds):
                running._jobs.clear()
                seen = self.slash(Window(*kinds))
                self.assertEqual(seen["out"], "ok")
                self.assertEqual(seen["thread"].startswith("foreman-"), moved)
                self.assertEqual(seen["may_ask"], not moved)
                self.assertEqual(seen["asker"] is None, moved)  # nobody can answer inside a window's command

    def test_a_messaging_chat_open_in_desktop_too_keeps_its_buttons(self):
        seen = self.slash(Window("desktop"), platform="telegram")
        self.assertFalse(seen["thread"].startswith("foreman-"))
        self.assertIsNotNone(seen["asker"])

    def test_a_refused_notice_is_logged(self):
        ctx = Window("desktop")
        ctx.post_message = lambda text: types.SimpleNamespace(ok=False, error="no_conversation")
        self.run_slow(ctx)
        with self.assertLogs("foreman.running", "WARNING") as logs:
            self.release.set()
            self.settle()
        self.assertIn("no_conversation", logs.output[0])

    def test_a_host_that_cannot_say_who_is_attached_runs_as_before(self):
        def broken():
            raise RuntimeError("no gateway")
        for ctx in (None, types.SimpleNamespace(), types.SimpleNamespace(session_viewers=broken)):
            self.assertFalse(running.in_window(ctx, "local"))

    def test_the_chat_id_the_window_knows_is_recorded(self):
        with mock.patch.object(running, "run", side_effect=lambda work, name, command, sessions, ctx: (command, sessions)):
            seen = self.slash(Window("desktop"), "probe  x", source=types.SimpleNamespace(chat_id="chat-1"))
        self.assertEqual(seen["out"], ("/foreman probe  x", ["key", "sid", "chat-1"]))

    # ─── the record is Foreman's, and its readers trust nothing in it ─────────

    def test_the_agent_cannot_write_a_record(self):
        path = os.path.join(grants.store_dir(), "running", "a" * 12 + ".json")
        self.assertTrue(gate._is_store_path(path))
        self.assertTrue(gate._names_store("echo x > ~/.foreman/running/x.json"))

    def test_a_damaged_record_is_not_shown(self):
        where = running._dir()
        good = {"id": "b" * 12, "command": "/foreman\x1b[2J \u202ereview", "sessions": ["k", 5], "state": "done",
                "started": time.time() - 5, "beat": 1, "finished": time.time(), "text": "\n\x1b]0;x\x07First\nsecond"}
        bad = {"0" * 12: "{", "1" * 12: "[]", "2" * 12: json.dumps(dict(good, id="3" * 12)),
               "4" * 12: json.dumps(dict(good, id="4" * 12, started="soon")),
               "5" * 12: json.dumps(dict(good, id="5" * 12, state="won")),
               "6" * 12: json.dumps(dict(good, id="6" * 12, finished=1.0)), "b" * 12: json.dumps(good)}
        for name, body in bad.items():
            with open(os.path.join(where, name + ".json"), "w", encoding="utf-8") as fh:
                fh.write(body)
        [seen] = self.shown()
        self.assertEqual(seen["id"], "b" * 12)
        self.assertEqual(seen["sessions"], ["k"])
        self.assertEqual(seen["output"].splitlines()[-1], "second")
        for value in (seen["command"], seen["headline"], seen["output"].replace("\n", "")):
            self.assertNotRegex(value, "[\x00-\x1f\u202e]")
        self.assertEqual(panel_api.read_commands(os.path.join(self.tmp, "none")), [])


if __name__ == "__main__":
    unittest.main()
