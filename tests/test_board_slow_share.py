"""A remembered repository on a filesystem that does not answer (a network share that went away) must not make
`/foreman use`, a pin or `--repo` wait as long as the system does. Found in a review: each of them resolved every
remembered path's real location, and `os.path` calls cannot be interrupted."""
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
        board._slow.clear()
        real_isdir = os.path.isdir

        def isdir(path):
            if os.path.normpath(str(path)).startswith(self.dead):
                self.release.wait(30)  # the share never answers while the test runs
                return False
            return real_isdir(path)
        self.isdir = isdir

    def tearDown(self):
        self.release.set()
        board._slow.clear()
        super().tearDown()

    def test_pins_lists_and_repo_names_do_not_wait_on_it(self):
        with mock.patch.object(board, "PROBE_SECONDS", 0.2):
            board.remember(self.root)
            with mock.patch.object(board.os.path, "isdir", side_effect=self.isdir):
                for n in range(5):  # five remembered repositories on the same dead share
                    board.remember(os.path.join(self.dead, "repo%d" % n))
                start = time.monotonic()
                board.pin(self.root, KEYS)
                offered = [os.path.normcase(os.path.realpath(root)) for root, _why in board.candidates(KEYS)]
                root, problem = board.known_repository(self.root)
                spent = time.monotonic() - start
        self.assertLess(spent, 3.0)
        self.assertIn(os.path.normcase(os.path.realpath(self.root)), offered)  # the reachable one is still offered
        self.assertIsNone(problem)
        self.assertEqual(os.path.normcase(os.path.realpath(root)), os.path.normcase(os.path.realpath(self.root)))
