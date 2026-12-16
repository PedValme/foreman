"""Which program Foreman starts and how it stops it: on Windows never one from the current directory, and a
reviewer's session that ran out of time ends with everything it started."""
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ and adapters/ on sys.path

from foreman import board, detector
from foreman_hosts import core


class OnWindows(GitRepoCase):
    """The lookup itself, with this system's own path rules: ``os.name`` is all that is replaced."""

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        for name in ("git.EXE", "pi.CMD"):
            open(os.path.join(self.bin, name), "w").close()
        for name in ("git.EXE", "gh.EXE", "codex.EXE", "pi.CMD"):  # what a clone could carry at its root
            open(os.path.join(self.root, name), "w").close()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.path = os.pathsep.join(["", ".", "bin", self.bin])
        for patch in (mock.patch.object(detector.os, "name", "nt"),
                      mock.patch.dict(os.environ, {"PATH": self.path, "PATHEXT": ".COM;.EXE;.CMD"})):
            patch.start()
            self.addCleanup(patch.stop)

    def test_only_the_absolute_folders_of_path_are_read(self):
        self.assertEqual(detector.program("git"), os.path.join(self.bin, "git.EXE"))
        self.assertEqual(detector.program("git.EXE"), os.path.join(self.bin, "git.EXE"))
        self.assertEqual(core.harness_program("pi", {"PATH": self.path}), os.path.join(self.bin, "pi.CMD"))

    def test_git_is_only_ever_an_exe(self):
        first = os.path.join(self.tmp, "depot_tools")
        os.makedirs(first)
        for name in ("git.CMD", "pi.CMD"):
            open(os.path.join(first, name), "w").close()
        path = first + os.pathsep + self.path
        self.assertEqual(detector.program("git", path), os.path.join(self.bin, "git.EXE"))
        self.assertEqual(detector.program("pi", path), os.path.join(first, "pi.CMD"))

    def test_not_found_is_what_each_caller_already_says(self):
        with self.assertRaises(FileNotFoundError):
            board._default_runner(["pr", "list"], self.root, 5)
        with self.assertRaisesRegex(RuntimeError, "cannot start the reviewer's session"):
            core.harness_program("codex", {"PATH": self.path})
        with mock.patch.dict(os.environ, {"PATH": "."}), self.assertRaisesRegex(detector.GitError, "cannot run git"):
            detector.Repo(self.root).git("status")

    def test_git_and_gh_are_started_by_that_path(self):
        started = []

        def run(argv, **_kw):
            started.append(argv[0])
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")
        open(os.path.join(self.bin, "gh.EXE"), "w").close()
        with mock.patch.object(subprocess, "run", side_effect=run):
            detector.Repo(self.root).git("status")
            board._default_runner(["pr", "list"], self.root, 5)
        self.assertEqual(started, [os.path.join(self.bin, "git.EXE"), os.path.join(self.bin, "gh.EXE")])


class Elsewhere(unittest.TestCase):
    def test_nothing_changes(self):
        with mock.patch.object(detector.os, "name", "posix"):
            self.assertEqual(detector.program("git"), "git")
            self.assertEqual(core.harness_program("no-such-harness", {"PATH": "/nowhere"}), "no-such-harness")


# A wrapper: it starts the real program, which keeps the wrapper's output open and says it is alive in a file.
REAL = ("import sys, time\nwhile True:\n    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.05)\n")
WRAPPER = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]]).wait()\n"


class ASessionOutOfTime(GitRepoCase):
    def beats(self):
        try:
            return os.path.getsize(os.path.join(self.tmp, "alive"))
        except OSError:
            return 0

    def wrapper(self):
        return [sys.executable, "-c", WRAPPER, os.path.join(self.tmp, "alive"), REAL]

    def assertStopped(self):
        self.assertGreater(self.beats(), 0)  # the real program did run
        time.sleep(0.3)
        before = self.beats()
        time.sleep(0.5)
        self.assertEqual(self.beats(), before)

    def test_the_program_behind_a_wrapper_ends_too(self):
        began = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "did not answer within"):
            core.run_session(self.wrapper(), "prompt", 10, cwd=self.tmp)
        self.assertLess(time.monotonic() - began, 30)
        self.assertStopped()

    def test_and_when_foreman_itself_is_stopped(self):
        if os.name == "nt":  # it ends a program without a signal to answer: what can be seen is the handler's life
            with core._stopped_with_foreman():
                self.assertNotEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            return
        adapters, plugin = (os.path.dirname(os.path.dirname(os.path.abspath(m.__file__))) for m in (core, detector))
        script = ("import sys\nsys.path[:0] = %r\nfrom foreman_hosts import core\ncore.run_session(%r, 'p', 60)\n"
                  % ([adapters, plugin], self.wrapper()))
        foreman = subprocess.Popen([sys.executable, "-c", script], env=dict(os.environ, HOME=self.tmp))
        try:
            limit = time.monotonic() + 20
            while not self.beats() and time.monotonic() < limit:
                time.sleep(0.05)
            foreman.send_signal(signal.SIGTERM)
            self.assertEqual(foreman.wait(timeout=20), 128 + signal.SIGTERM)
        finally:
            foreman.kill()
            foreman.wait(timeout=20)
        self.assertStopped()


if __name__ == "__main__":
    unittest.main()
