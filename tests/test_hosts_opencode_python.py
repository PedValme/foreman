"""Trace which Python starts each OpenCode path, forwarding to the real hook."""

import json
import os
import stat
import subprocess
import sys
import unittest

from tests_support import ROOT
from test_hosts_opencode import OpenCodeCase, RUNTIME


TRACE = '''#!{python}
import json, os, subprocess, sys
request = sys.stdin.buffer.read()
with open(os.environ["FOREMAN_TEST_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([os.path.basename(sys.argv[0]), json.loads(request)["event"]]) + "\\n")
raise SystemExit(subprocess.run([{python!r}, *sys.argv[1:]], input=request).returncode)
'''


@unittest.skipUnless(RUNTIME and os.name == "posix", "needs POSIX and bun or node 22.6+")
class PythonSelection(OpenCodeCase):
    def test_default_and_configured_python_in_server_and_tui(self):
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        for name in ("python3", "chosen python"):
            path = os.path.join(bin_dir, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(TRACE.format(python=sys.executable))
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        for configured in (False, True):
            with self.subTest(configured=configured):
                log = os.path.join(self.tmp, "configured.jsonl" if configured else "default.jsonl")
                home = os.path.join(self.tmp, "configured-home" if configured else "default-home")
                os.makedirs(home)
                env = dict(os.environ, HOME=home, USERPROFILE=home, FOREMAN_TEST_LOG=log,
                           PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""))
                env.pop("FOREMAN_PYTHON", None)
                if configured:
                    env["FOREMAN_PYTHON"] = os.path.join(bin_dir, "chosen python")
                for driver in ("opencode_plugin.mjs", "opencode_tui.mjs"):
                    r = subprocess.run(RUNTIME + [os.path.join(ROOT, "tests", driver), self.root, "python-selection"],
                                       capture_output=True, env=env, cwd=self.root, timeout=120)
                    self.assertEqual(r.returncode, 0, r.stderr.decode())
                    out = json.loads(r.stdout)
                    if driver == "opencode_plugin.mjs":
                        self.assertTrue(out["shell"]["ok"], out)
                        self.assertTrue(out["check"]["ok"], out)
                        self.assertTrue(out["idle"]["ok"], out)
                        self.assertIn("Foreman", out["command"]["error"])
                    else:
                        self.assertTrue(any(e[0] == "alert" and "Foreman" in e[2] for e in out["help"]), out)
                with open(log, encoding="utf-8") as fh:
                    entries = [json.loads(line) for line in fh]
                self.assertEqual([event for _, event in entries],
                                 ["turn_start", "shell", "check", "turn_end", "command", "command"])
                self.assertEqual({name for name, _ in entries}, {"chosen python" if configured else "python3"})
