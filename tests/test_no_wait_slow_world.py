"""A slow world: `gh` that hangs, `hermes send` that hangs, a reviewer that never answers. What is held to here is the time
the person waits in all, not only the answer. A clock of its own, but for the tests that say they use the real one."""
import asyncio
import contextlib
import contextvars
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import types
import unittest
from unittest import mock

from test_board import FakeCtx, pr_view
from test_merge_two_steps import OID, MergeCase
import tests_support
from tests_support import PLUGIN_DIR, GitRepoCase
from foreman import board, detector, grants, notify, pipeline, review

REAL_SENDER = """
import contextvars, sys, threading, time
sys.path.insert(0, sys.argv[1])
from foreman import grants, pipeline
grants.STORE_DIR_OVERRIDE = sys.argv[2]
"""


PROFILE = contextvars.ContextVar("hermes_profile", default="")  # as Hermes keeps the profile: in the context
REAL_START = tests_support.REAL_START_SENDER


class Clock:
    """``time.monotonic`` for the code under test: it moves only when something waits."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class SlowGitHub(MergeCase):
    def setUp(self):
        super().setUp()
        board.bind(FakeCtx(choice="merge"))  # a terminal: the question and the merge in one call
        self.clock = Clock()
        self.gh.add(["api", "repos/acme/widgets/rules/branches/main"], [])
        for patch in (mock.patch("time.monotonic", self.clock), mock.patch.object(board, "_sleep", self.clock.sleep)):
            patch.start()
            self.addCleanup(patch.stop)

    def slow(self, hangs, each=1.0):
        """Every ``gh`` call takes ``each`` seconds; the ones ``hangs`` picks take all the time they are given."""
        real, self.given = self.gh, []

        def gh(args, cwd, timeout):
            self.given.append((args, timeout))
            if hangs(args):
                self.clock.sleep(timeout)
                raise subprocess.TimeoutExpired("gh", timeout)
            self.clock.sleep(min(each, timeout))
            return real(args, cwd, timeout)
        board.GH_RUNNER = gh

    def took(self, text="merge 7"):
        began = self.clock()
        out = board.cmd_merge(text.partition(" ")[2], ("session-1",), "cli")
        return self.clock() - began, " ".join(out.split())

    def asked_after(self):
        at = []
        board.bind(FakeCtx(choice=lambda _c: at.append(self.clock()) or "cancel"))
        began = self.clock()
        board.cmd_merge("7", ("session-1",), "cli")
        return at[0] - began

    def test_the_question_comes_soon_when_github_answers(self):
        self.slow(lambda args: False)
        self.assertLessEqual(self.asked_after(), 20)

    def test_any_call_that_hangs_ends_in_time_and_merges_nothing(self):
        prefixes = (["pr", "view"], ["pr", "diff"], ["api"], ["repo", "view"])
        for prefix in prefixes:
            with self.subTest(hangs=prefix):
                self.slow(lambda args: args[:len(prefix)] == prefix)
                board.bind(FakeCtx(choice="cancel"))
                seconds, _out = self.took("merge 7 --repo acme/widgets")
                self.assertLessEqual(seconds, board.MERGE_SECONDS + 1)
                self.assertEqual(self.merges(), [])

    def test_when_the_whole_time_goes_the_step_is_named(self):
        self.slow(lambda args: args[:2] == ["pr", "diff"], each=20.0)  # slow, then stuck
        seconds, out = self.took()
        self.assertLessEqual(seconds, board.MERGE_SECONDS)
        self.assertIn("Foreman merged nothing: `gh pr diff` did not end in the 60 s", out)
        self.assertIn("`/foreman merge 7`", out)
        self.assertEqual((self.merges(), board._CTX.asked, board._merging), ([], [], set()))

    def test_a_queue_nobody_could_ask_about_is_never_passed_as_clean_when_the_time_is_over(self):
        self.slow(lambda args: args[:1] == ["api"], each=14.0)
        seconds, out = self.took("merge 7 --yes")
        self.assertLessEqual(seconds, 60)
        self.assertIn("`gh api repos/acme/widgets/rules/branches/main` did not end", out)
        self.assertEqual(self.merges(), [])

    def test_github_working_it_out_for_ever_is_a_short_wait(self):
        view = dict(pr_view(7), mergeable="UNKNOWN")
        self.gh.responses.insert(0, (("pr", "view", "7"), (0, json.dumps(view), "")))
        self.slow(lambda args: False)
        seconds, out = self.took()
        self.assertLessEqual(seconds, 20)
        self.assertIn("still working out", out)

    def test_after_the_answer_it_has_its_own_time_and_no_more(self):
        self.slow(lambda args: False, each=8.0)
        thinking = 900

        def pick(_choices):
            self.clock.sleep(thinking)  # the person's time is not git's
            self.slow(lambda args: "baseRefName,statusCheckRollup" in args)
            return "merge"
        board.bind(FakeCtx(choice=pick))
        seconds, out = self.took()
        self.assertLessEqual(seconds - thinking, 2 * board.MERGE_SECONDS)
        self.assertIn("GitHub did not answer whether it still goes into main", out)
        self.assertEqual(self.merges(), [])

    def test_the_merge_itself_has_its_own_limit_and_is_asked_about_before_it_is_sent_again(self):
        self.slow(lambda args: "state" in args)

        class Slow(FakeCtx):
            def dispatch_tool(slow, name, args, **kwargs):
                super().dispatch_tool(name, args, **kwargs)
                self.assertEqual(args["timeout"], board.MERGE_TIMEOUT)
                self.clock.sleep(args["timeout"])
                return json.dumps({"status": "timeout", "output": ""})
        board.bind(Slow(choice="merge"))
        _seconds, out = self.took()
        self.assertIn("Do not send it again", out)
        self.assertEqual(len(self.merges()), 1)
        merged = dict(pr_view(7), state="MERGED")
        self.gh.responses.insert(0, (("pr", "view", "7"), (0, json.dumps(merged), "")))
        self.assertIn("nothing to merge", self.took()[1])
        self.assertEqual(len(self.merges()), 1)

    def test_git_takes_what_is_left_of_the_same_time(self):
        with board._clock() as limit:
            self.clock.sleep(59.5)
            repo = detector.Repo(self.root, budget=60)
            self.assertAlmostEqual(repo.deadline - self.clock(), 0.5)
            self.clock.sleep(1)
            self.assertIsNone(repo.try_git("status"))
            self.assertEqual(limit.stuck, "git status")
        self.assertGreater(detector.Repo(self.root, budget=60).deadline - self.clock(), 59)  # only inside


class RealTime(MergeCase):
    def test_a_gh_that_never_ends(self):
        """The real clock and a real process that sleeps."""
        def gh(args, cwd, timeout):
            subprocess.run([sys.executable, "-c", "import time; time.sleep(90)"], timeout=timeout)
        board.GH_RUNNER = gh
        with mock.patch.object(board, "MERGE_SECONDS", 1.5):
            began = time.monotonic()
            out = board.cmd_merge("7", ("session-1",), "local")
        self.assertLess(time.monotonic() - began, 15)
        self.assertIn("`gh pr view` did not end", " ".join(out.split()))
        self.assertEqual(self.merges(), [])


class ProgramsThatLeaveChildren(GitRepoCase):
    """The program ends, or is ended, and what it started keeps its output open."""
    CHILD = "import sys, time\nend = time.time() + 30\nwhile time.time() < end:\n    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.05)\n"
    PARENT = "import subprocess, sys\np = subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]])\nif sys.argv[3] == 'stays': p.wait()\n"

    def test_it_is_not_waited_for_and_does_not_go_on(self):
        for how in ("stays", "leaves"):
            with self.subTest(how=how):
                alive = os.path.join(self.tmp, how)
                began = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    detector.run([sys.executable, "-c", self.PARENT, alive, self.CHILD, how], cwd=self.root, timeout=2)
                self.assertLess(time.monotonic() - began, 20)
                size = -1
                # Windows does not find the child of a program that has already ended: it is not waited for, and ends by itself.
                until = time.monotonic() + (40 if os.name == "nt" and how == "leaves" else 0)
                while True:
                    time.sleep(0.5)
                    size, before = os.path.getsize(alive), size
                    if size == before or (before >= 0 and time.monotonic() > until):
                        break
                self.assertEqual(size, before)

    def test_gh_and_git_go_through_it(self):
        ran = []

        def run(argv, **kw):
            ran.append((os.path.splitext(os.path.basename(argv[0]))[0], kw["timeout"]))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        with mock.patch.object(detector, "run", run), mock.patch.object(board.shutil, "which", return_value="gh"), \
                mock.patch.object(detector, "program", lambda name, path=None: name):
            board._default_runner(["pr", "list"], self.root, 5)
            detector.Repo(self.root, budget=9).git("status")
        self.assertEqual([r[0] for r in ran], ["gh", "git"])

    def test_what_it_said_comes_back(self):
        ran = detector.run([sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read()); sys.stderr.write('e'); sys.exit(3)"],
                           cwd=self.root, timeout=30, input=b"in")
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (3, b"in", b"e"))


class Notices(GitRepoCase):
    def setUp(self):
        super().setUp()
        start = lambda run: threading.Thread(target=run, daemon=True).start()  # as the plugin does, not as the other tests
        self._old = (pipeline.NOTIFIER, pipeline.SETTINGS_OVERRIDE, pipeline._start_sender)
        pipeline.SETTINGS_OVERRIDE, pipeline._start_sender = {}, start
        self.go = threading.Event()
        self.sent, self.now, self.most = [], 0, 0

    def tearDown(self):
        self.go.set()
        self.until(lambda: not pipeline._sending)
        pipeline.NOTIFIER, pipeline.SETTINGS_OVERRIDE, pipeline._start_sender = self._old
        super().tearDown()

    def until(self, true):
        for _ in range(1000):
            if true():
                return
            time.sleep(0.02)
        self.fail("it did not come")

    def slow(self, event):
        self.now += 1
        self.most = max(self.most, self.now)
        self.go.wait(60)
        self.sent.append(event["target"]["number"])
        self.now -= 1
        return {"sent": True}

    def merged(self, number):
        pipeline.record_merged(pipeline.Ref("acme/widgets", self.root, "pr", number, "b%d" % number, head="%040x" % number), "squash")

    def waiting(self):
        return [e["target"]["number"] for e in pipeline._load_meta()["pending_notifications"]]

    def test_a_reply_does_not_wait_for_a_notice(self):
        pipeline.NOTIFIER = self.slow
        began = time.monotonic()
        for n in (1, 2, 3):
            self.merged(n)
        self.assertLess(time.monotonic() - began, 10)  # not one of them has gone out yet
        self.assertEqual(self.sent, [])
        self.go.set()
        self.until(lambda: self.sent == [1, 2, 3] and not self.waiting())
        self.assertEqual(self.most, 1)  # one at a time, in order

    def test_what_was_not_sent_waits_in_the_store_until_it_is_tried(self):
        pipeline.NOTIFIER = self.slow
        self.merged(1)
        self.until(lambda: self.now == 1)
        self.assertEqual(self.waiting(), [1])  # on its way is not sent

    def test_off_keeps_nothing(self):
        pipeline.NOTIFIER = None
        self.merged(1)
        self.assertEqual((self.waiting(), pipeline._sending), ([], {}))

    def ends(self, notifier, wait=30):
        """A process that merges and ends at once, with ``notifier``: how long it took, start-up apart."""
        code = REAL_SENDER + textwrap.dedent("""
            pipeline.SETTINGS_OVERRIDE = {}
            %s
            pipeline.NOTIFIER = send
            pipeline.record_merged(pipeline.Ref("acme/widgets", "", "pr", 9, "b", head="a" * 40), "squash")
            sys.stdout.write("%%f" %% time.time()); sys.stdout.flush()
        """) % notifier
        ran = subprocess.run([sys.executable, "-c", code, PLUGIN_DIR, grants.store_dir()], capture_output=True, timeout=wait)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return time.time() - float(ran.stdout)

    def test_a_process_that_ends_after_the_reply_is_not_held_and_loses_none(self):
        took = self.ends("send = lambda e: time.sleep(60)")
        self.assertGreater(took, 1.5)  # it gives the notice a moment
        self.assertLess(took, 8)
        self.assertEqual(self.waiting(), [9])
        pipeline.NOTIFIER = self.slow
        self.go.set()
        pipeline.flush_notifications()  # the next command
        self.until(lambda: self.sent == [9] and not self.waiting())

    def test_a_quick_notice_goes_out_before_the_end(self):
        self.assertLess(self.ends("send = lambda e: time.sleep(0.3) or {'sent': True}"), 6)
        self.assertEqual(self.waiting(), [])


    # ─── a notice that never gets through, and what happens around it ────────

    def queued(self, *numbers):
        """Notices that wait, as a hook leaves them."""
        pipeline.NOTIFIER = self.slow
        with pipeline.hook_context():
            for n in numbers:
                self.merged(n)
        self.assertEqual(self.waiting(), list(numbers))

    def test_one_that_every_process_dies_on_does_not_block_the_others(self):
        self.queued(9, 1)
        dies = "import os\nsend = lambda e: os._exit(0) if e['target']['number'] == 9 else (open(sys.argv[2] + '/sent', 'a').write('%d ' % e['target']['number']), {'sent': True})[1]"
        code = REAL_SENDER + "pipeline.SETTINGS_OVERRIDE = {}\n" + dies + "\npipeline.NOTIFIER = send\npipeline.flush_notifications()\npipeline._before_the_end()\n"
        for _ in range(4):
            subprocess.run([sys.executable, "-c", code, PLUGIN_DIR, grants.store_dir()], capture_output=True, timeout=30)
        with open(os.path.join(grants.store_dir(), "sent"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "1 ")
        subprocess.run([sys.executable, "-c", code, PLUGIN_DIR, grants.store_dir()], capture_output=True, timeout=30)
        self.assertEqual(self.waiting(), [])  # and it is not kept for ever

    def test_turned_off_meanwhile_nothing_more_goes_out(self):
        on = [True]
        self.queued(1, 2, 3)

        def send(event):
            on[0] = False  # the person turns them off while the first is on its way
            self.sent.append(event["target"]["number"])
            return {"sent": True}
        pipeline.NOTIFIER = send
        with mock.patch.object(pipeline, "_notices_on", lambda: on[0]):
            pipeline._send_apart()
            self.until(lambda: not pipeline._sending)
        self.assertEqual((self.sent, self.waiting()), ([1], []))

    def test_one_that_cannot_be_taken_out_of_the_store_is_not_sent_again_here(self):
        self.queued(1)
        self.go.set()
        real, busy = grants.held, [True]

        @contextlib.contextmanager
        def held(path, what, seconds=None):
            with real(path, what, seconds) as mine:
                yield mine and not (busy[0] and self.sent and what == "the pipeline")
        with mock.patch.object(grants, "held", held):
            for _ in range(3):
                pipeline.flush_notifications()
                self.until(lambda: not pipeline._sending)
            self.assertEqual((self.sent, self.waiting()), ([1], [1]))
            busy[0] = False
            pipeline.flush_notifications()
            self.until(lambda: not pipeline._sending)
        self.assertEqual((self.sent, self.waiting()), ([1], []))

    def test_a_later_notice_with_the_same_words_is_another_one(self):
        self.go.set()
        pipeline.NOTIFIER = self.slow
        event = {"kind": "ready", "id": "x", "target": {"number": 1}, "head": "a", "summary": "s", "actions": []}
        for _ in range(2):
            pipeline._write(pipeline.META_FILE, dict(pipeline._load_meta(), pending_notifications=[dict(event)]))
            pipeline.flush_notifications()
            self.until(lambda: not pipeline._sending)
        self.assertEqual((self.sent, self.waiting()), ([1, 1], []))

    def test_two_processes_at_once_send_each_once(self):
        self.queued(1, 2, 3)
        code = REAL_SENDER + textwrap.dedent("""
            pipeline.SETTINGS_OVERRIDE = {}
            def send(e):
                with open(sys.argv[2] + "/sent", "a") as fh: fh.write("%d " % e["target"]["number"])
                time.sleep(0.3)
                return {"sent": True}
            pipeline.NOTIFIER = send
            pipeline.flush_notifications()
            time.sleep(2)
        """)
        both = [subprocess.Popen([sys.executable, "-c", code, PLUGIN_DIR, grants.store_dir()]) for _ in range(2)]
        self.assertEqual([p.wait(30) for p in both], [0, 0])
        with open(os.path.join(grants.store_dir(), "sent"), encoding="utf-8") as fh:
            self.assertEqual(sorted(fh.read().split()), ["1", "2", "3"])
        self.assertEqual(self.waiting(), [])

    def test_the_worker_has_the_commands_profile_and_not_its_limit(self):
        seen = []

        def send(_event):
            seen.append((PROFILE.get(), detector.WITHIN.get(), pipeline._WAIT_LEFT.get(), threading.current_thread() is threading.main_thread()))
            return {"sent": True}
        pipeline.NOTIFIER, pipeline._start_sender = send, REAL_START
        token = PROFILE.set("/home/two")
        try:
            with board._clock():
                self.merged(1)
        finally:
            PROFILE.reset(token)
        self.until(lambda: seen)
        self.assertEqual(seen, [("/home/two", None, None, False)])


class HangingSend(MergeCase):
    def test_the_merge_answers_while_hermes_send_hangs(self):
        """`hermes send` runs through Hermes's terminal tool, as the merge does: only the first hangs."""
        go = threading.Event()

        class Ctx(FakeCtx):
            def get_config(self, key, default=None):
                return {"notify": "on", "notify_to": "telegram"}.get(key, default)

            def dispatch_tool(self, name, args, **kwargs):
                if args["command"].startswith("hermes send"):
                    go.wait(60)
                    return json.dumps({"output": "Sent", "exit_code": 0})
                return super().dispatch_tool(name, args, **kwargs)
        board.bind(Ctx(choice="merge"))
        start = lambda run: threading.Thread(target=run, daemon=True).start()
        try:
            with mock.patch.object(pipeline, "_start_sender", start), mock.patch.object(pipeline, "NOTIFIER", None):
                began = time.monotonic()
                self.assertIn("merged PR #7", board.cmd_merge("7", ("session-1",), "cli"))
                self.assertLess(time.monotonic() - began, 20)
                self.assertIsNone(notify.last_notice())
                go.set()
                for _ in range(500):
                    if not pipeline._sending:
                        break
                    time.sleep(0.02)
                self.assertTrue(notify.last_notice()["sent"])
        finally:
            go.set()


class TheReviewersTime(MergeCase):
    """All its tries together: the real clock, and a short limit."""

    def ask(self, llm, seconds=0.6, **ctx):
        context = types.SimpleNamespace(llm=llm, get_config=lambda key, default=None: default, has_capability=lambda c: False, **ctx)
        began = time.monotonic()
        with mock.patch.object(review, "llm_seconds", lambda cfg: seconds):
            r = review.run_review("7", ("session-1",), None, ctx=context, where=self.root)
        return time.monotonic() - began, r

    def test_one_that_never_answers(self):
        never = threading.Event()
        self.addCleanup(never.set)
        calls = []
        llm = types.SimpleNamespace(complete_structured=lambda **kw: calls.append(kw["timeout"]) or never.wait(60))
        took, r = self.ask(llm)
        self.assertLess(took, 15)
        self.assertEqual((r["verdict"], len(calls), calls[0]), ("COULD NOT RUN", 1, 0.6))
        self.assertIn("ran out of time", r["error"])
        self.assertIn("all its tries together", r["error"])
        self.assertEqual(r["failures"], 1)
        with mock.patch.object(pipeline, "SETTINGS_OVERRIDE", {"auto_review": "merge"}):  # and a merge says so
            board.bind(FakeCtx(choice="cancel"))
            with mock.patch.object(review, "_CTX", types.SimpleNamespace(get_config=lambda k, d=None: d, has_capability=lambda c: False)):
                board.cmd_merge("7", ("session-1",), "cli")
            self.assertIn("could not run (the reviewer ran out of time", board._CTX.asked[0][0])

    def cancellable(self, ends, answer=None, fail=None):
        async def acomplete_structured(**kw):
            self.asked.append((kw, PROFILE.get()))
            try:
                if answer is None and fail is None:
                    await asyncio.sleep(60)
            except asyncio.CancelledError:
                ends.append("cancelled")
                raise
            if fail:
                raise fail
            return types.SimpleNamespace(text="", parsed=answer, provider="p", model="m")

        def sync(**_kw):
            raise AssertionError("the call that cannot be cancelled was used")
        self.asked = []
        return types.SimpleNamespace(complete_structured=sync, acomplete_structured=acomplete_structured)

    def test_one_that_can_be_cancelled_is(self):
        ends = []
        took, r = self.ask(self.cancellable(ends))
        self.assertLess(took, 15)
        self.assertIn("ran out of time", r["error"])
        for _ in range(200):
            if ends:
                break
            time.sleep(0.02)
        self.assertEqual((ends, len(self.asked)), (["cancelled"], 1))

    def test_its_answer_its_error_and_its_profile_are_the_same(self):
        token = PROFILE.set("/home/two")
        self.addCleanup(PROFILE.reset, token)
        _took, r = self.ask(self.cancellable([], answer={"findings": [], "summary": "", "verdict": "PASS"}), 30.0)
        self.assertEqual((r["verdict"], r["model"]["ran"], self.asked[0][1]), ("PASS", "m", "/home/two"))
        self.assertEqual(self.asked[0][0]["timeout"], 30.0)
        shutil.rmtree(os.path.join(grants.store_dir(), "reviews"))
        _took, r = self.ask(self.cancellable([], fail=ValueError("odd")), 30.0)
        self.assertEqual(r["error"], "ValueError: odd")

    def test_a_call_that_somebody_else_cancels_is_a_review_that_could_not_run(self):
        _took, r = self.ask(self.cancellable([], fail=asyncio.CancelledError()), 30.0)
        self.assertEqual(r["verdict"], "COULD NOT RUN")
        self.assertIn("cancelled", r["error"])

    def test_the_sync_call_has_the_profile_too(self):
        seen = []
        llm = types.SimpleNamespace(complete_structured=lambda **kw: seen.append(PROFILE.get()))
        token = PROFILE.set("/home/two")
        self.addCleanup(PROFILE.reset, token)
        self.ask(llm, 30.0)
        self.assertEqual(seen, ["/home/two"])

    def test_foremans_own_tries_count_too(self):
        clock = Clock()
        calls = []

        def busy(**kw):
            calls.append(kw["timeout"])
            clock.sleep(80)
            raise RuntimeError("HTTP 429: overloaded")
        # as an adapter's: called where it is asked for, so that the clock is only moved from here
        llm = types.SimpleNamespace(complete_structured=busy)
        with mock.patch("time.monotonic", clock), mock.patch.object(review, "_sleep", clock.sleep):
            took, r = self.ask(llm, 180.0, foreman_finish_review=lambda record: None)
        self.assertLessEqual(sum(calls[1:]), 180)
        self.assertEqual(calls, [180.0, 96.0, 4.0])
        self.assertIn("ran out of time", r["error"])

    def test_a_pause_that_does_not_fit_is_not_made(self):
        clock = Clock()

        def busy(**kw):
            clock.sleep(178)
            raise RuntimeError("HTTP 429: overloaded")
        with mock.patch("time.monotonic", clock), mock.patch.object(review, "_sleep", clock.sleep):
            took, r = self.ask(types.SimpleNamespace(complete_structured=busy), 180.0, foreman_finish_review=lambda record: None)
        self.assertEqual(took, 178)
        self.assertIn("tried once", r["error"])


if __name__ == "__main__":
    unittest.main()
