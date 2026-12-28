"""Temporary git repositories for the tests (stdlib only).

Import this module before anything from ``foreman``: the plugin Hermes installs lives in ``plugin/``, and this puts
that directory on ``sys.path`` (the one place the tests do so)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repository
PLUGIN_DIR = os.path.join(ROOT, "plugin")  # what Hermes installs: plugin.yaml, __init__.py, foreman/, desktop/...
ADAPTERS_DIR = os.path.join(ROOT, "adapters")  # the other harnesses' adapters: the foreman_hosts package
for _path in (ADAPTERS_DIR, PLUGIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# A test whose fake reviewer fails as a busy provider would wait the real pauses between tries (4 and 12 s, each
# time): no test waits for a clock. The test of those pauses records them (`mock.patch.object(review, "_sleep", …)`).
from foreman import review as _review  # noqa: E402  (after sys.path)

_review._sleep = lambda _seconds: None
from foreman import board as _board  # noqa: E402

_board._sleep = lambda _seconds: None  # the waits for GitHub to say whether a pull request can be merged
from foreman import pipeline as _pipeline  # noqa: E402

REAL_START_SENDER = _pipeline._start_sender
_pipeline._start_sender = lambda run: run()  # a test reads what was sent as soon as it was queued (test_no_wait.py: the worker)


class GitRepoCase(unittest.TestCase):
    """Each test gets a fresh repository on branch main, isolated from the user's git hooks and signing."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="foreman-test-")
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root)
        hooks = os.path.join(self.tmp, "no-hooks")
        os.makedirs(hooks)
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        for key, value in (("user.name", "Foreman Test"), ("user.email", "test@example.invalid"),
                           ("commit.gpgsign", "false"), ("core.hooksPath", hooks), ("core.autocrlf", "false"),
                           # no git at work in the background while a test copies or removes the repository
                           ("maintenance.auto", "false"), ("gc.auto", "0")):
            self.git("config", key, value)
        from foreman import grants, running
        running._choices.clear()  # a question one test left open is not the next one's
        self._old_store = grants.STORE_DIR_OVERRIDE
        grants.STORE_DIR_OVERRIDE = os.path.join(self.tmp, "store")

    def tearDown(self):
        from foreman import grants
        grants.STORE_DIR_OVERRIDE = self._old_store
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, cwd=None, env=None):
        r = subprocess.run(["git", *args], cwd=cwd or self.root, capture_output=True,
                           env=dict(os.environ, **env) if env else None)
        if r.returncode:
            raise AssertionError("git %s failed: %s" % (" ".join(args), r.stderr.decode("utf-8", "replace")))
        return r.stdout.decode("utf-8", "replace")

    def write(self, rel, text):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return path

    EPOCH = 1_700_000_000  # commits get fixed dates, so no test depends on the real clock

    def commit(self, message, when=None):
        """Commit everything. ``when`` is the commit's time in epoch seconds; by default each commit is 10 s after
        the previous one, starting at EPOCH."""
        self._commits = getattr(self, "_commits", 0) + 1
        stamp = "@%d +0000" % (when if when is not None else self.EPOCH + 10 * self._commits)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, env={"GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp})
