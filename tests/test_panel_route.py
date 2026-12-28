"""The panel's route after an update: Hermes keeps this module when nothing in dashboard/ changed, so the route reads
its reader again by itself, and a half-written one never takes the panel down."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from tests_support import PLUGIN_DIR


class _Router:
    def get(self, _path):
        return lambda fn: fn


class PanelRouteCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="foreman-route-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for folder, name in (("dashboard", "plugin_api.py"), ("foreman", "panel_api.py")):
            os.makedirs(os.path.join(self.tmp, folder))
            shutil.copy(os.path.join(PLUGIN_DIR, folder, name), os.path.join(self.tmp, folder, name))
        shutil.copy(os.path.join(PLUGIN_DIR, "foreman", "inbox.py"), os.path.join(self.tmp, "foreman", "inbox.py"))
        self.reader = os.path.join(self.tmp, "foreman", "panel_api.py")
        with open(self.reader, encoding="utf-8") as fh:
            self.source = fh.read()
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(os.path.join(self.data, "running"))
        self.write(self.source)
        spec = importlib.util.spec_from_file_location("route_under_test", os.path.join(self.tmp, "dashboard", "plugin_api.py"))
        self.route = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"fastapi": types.SimpleNamespace(APIRouter=_Router)}):
            spec.loader.exec_module(self.route)

    def write(self, source):
        """The reader, with this test's data directory; a new file each time, as an install leaves it."""
        with open(self.reader + ".new", "w", encoding="utf-8") as fh:
            fh.write(source.replace("def data_dir() -> str:", "def data_dir() -> str:\n    return %r\n\n\ndef _was() -> str:" % self.data))
        os.replace(self.reader + ".new", self.reader)

    def ask(self):
        now = time.time()
        with open(os.path.join(self.data, "running", "a" * 12 + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "a" * 12, "command": "/foreman review", "sessions": ["k"], "state": "choose", "started": now,
                       "beat": now, "finished": now, "text": "Which?", "options": ["/w/cart"], "delivered": False}, fh)

    def test_an_updated_reader_answers_without_a_restart(self):
        self.ask()
        self.write(self.source.replace('"choose"', '"nothing"'))  # the version before: it did not know a question
        self.assertEqual(self.route.reader().read_commands(), [])
        self.write(self.source)
        [shown] = self.route.reader().read_commands()
        self.assertEqual((shown["state"], shown["options"]), ("choose", ["/w/cart"]))

    def test_it_returns_nothing_of_a_command(self):
        """It cannot tell which chat asks. That a question waits is in the count of what waits, as a number only."""
        self.ask()
        said = self.route.pipeline()
        self.assertEqual(set(said), {"version", "items", "problem", "inbox"})
        self.assertEqual(said["inbox"]["total"], 1)
        for word in ("/foreman review", "a" * 12, "Which?", "cart"):
            self.assertNotIn(word, json.dumps(said))

    def test_the_same_reader_is_not_read_twice(self):
        self.assertIs(self.route.reader(), self.route.reader())

    def test_a_broken_one_leaves_the_version_before(self):
        before = self.route.reader()
        self.write("def broken(:\n")
        with self.assertLogs("route_under_test", "WARNING"):
            self.assertEqual(self.route.pipeline()["items"], [])
        self.assertIs(self.route._loaded[1], before)
        self.write(self.source)
        self.assertIsNot(self.route.reader(), before)

    def test_the_mark_that_the_panel_is_on_is_left(self):
        self.route.pipeline()
        self.assertTrue(os.path.exists(os.path.join(self.data, "running", "panel-seen")))


if __name__ == "__main__":
    unittest.main()
