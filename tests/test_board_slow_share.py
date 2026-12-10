"""A remembered repository on a filesystem that does not answer (a network share that went away) must not make
`/foreman use`, a pin or `--repo` wait as long as the system does, nor hide the repositories that do answer. Found
in a review: each of them resolved every remembered path's real location, and `os.path` calls cannot be
interrupted."""
import os
import threading
import time
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import board

KEYS = ("session-1",)


class RememberedPathThatDoesNotAnswer(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.dead = os.path.join(self.tmp, "share")
        self.release = threading.Event()
        self.cold()
        real_isdir = os.path.isdir

        def isdir(path):
            if os.path.normpath(str(path)).startswith(self.dead):
                self.release.wait(30)  # the share never answers while the test runs
                return False
            return real_isdir(path)
        self.isdir = isdir
        with board._lock:  # five remembered repositories on the dead share, and the reachable one last
            data = board._load_store()
            data["recent"] = [os.path.join(self.dead, "repo%d" % n) for n in range(5)] + [self.root]
            board._save_store(data)

    def tearDown(self):
        self.release.set()
        self.cold()
        super().tearDown()

    def cold(self):
        """Forget what earlier probes learned, as a new process would."""
        board._slow.clear()
        board._live.clear()

    def timed(self, call):
        self.cold()
        start = time.monotonic()
        result = call()
        return result, time.monotonic() - start

    def test_pins_lists_and_repo_names_wait_once_and_keep_what_answers(self):
        with mock.patch.object(board, "PROBE_SECONDS", 0.3), \
                mock.patch.object(board.os.path, "isdir", side_effect=self.isdir):
            _none, spent = self.timed(lambda: board.pin(self.root, KEYS))
            self.assertLess(spent, 2.0)  # one wait for all five, not five
            known, spent = self.timed(lambda: board.known_repository(self.root))
            self.assertLess(spent, 2.0)
            offered, spent = self.timed(lambda: board.candidates(KEYS))
            self.assertLess(spent, 2.0)
        root, problem = known
        self.assertIsNone(problem)  # the reachable repository is still known...
        same = os.path.normcase(os.path.realpath(self.root))
        self.assertEqual(os.path.normcase(os.path.realpath(root)), same)
        self.assertIn(same, [os.path.normcase(os.path.realpath(r)) for r, _why in offered])  # ...and offered
