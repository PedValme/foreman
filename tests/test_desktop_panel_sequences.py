"""The Desktop panel run for real (React 19 in jsdom, the preview's SDK stand-in) through the sequences that hid it in
Hermes Desktop: see desktop_panel_sequences.cjs. Needs node and a node_modules with react, react-dom, scheduler and
jsdom (Hermes's own install has them); where they are missing (CI runners) the test is skipped, not faked."""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests_support import PLUGIN_DIR, ROOT
import test_inbox_answers as answers
from test_read import SID, ready_card
from foreman import grants, panel_api, pipeline, where

PREVIEW = Path(ROOT) / "examples" / "panel-preview"
SCRIPT = Path(__file__).resolve().parent / "desktop_panel_sequences.cjs"


def _build():
    spec = importlib.util.spec_from_file_location("panel_preview_build", str(PREVIEW / "build.py"))
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    return build


def _node_modules():
    try:
        found = _build().find_react(os.environ.get("FOREMAN_NODE_MODULES"))
    except SystemExit:
        return None
    return found if (found / "jsdom" / "package.json").is_file() else None


NODE = shutil.which("node")
NODE_MODULES = _node_modules() if NODE else None


class DesktopPanelSequencesCase(answers.AnswersCase):
    def _told(self):
        """What the panel is answered now: its route's body, and the methods it asks."""
        commands = panel_api.read_commands(os.path.join(grants.store_dir(), panel_api.RUNNING_DIR))
        return {"pipeline": dict(self.snapshot(), commands=commands), "waiting": self.ask("waiting", fresh=True),
                "repositories": self.ask("repositories", fresh=True), "where": where.where(SID, self.root)}

    def _answers(self):
        """A change put off, put back and then with another commit, among others; and a merge asked of one that is over."""
        seven = ready_card("local/repo", self.root, 7)
        ready_card("acme/shop", "/gone", 4)
        ready_card("acme/shop", "/gone", 5, later={"head": answers.OID, "base": "main", "at": 1.0})
        over = ready_card("acme/shop", "/gone", 8)
        self.change(over, github=dict(self._card(over)["github"], state="CLOSED"))
        pipeline.record_gate(pipeline.Ref("acme/shop", "/gone", "pr", 6, "c"), "pass", "CLEAN")
        self.marked()
        answers.commands.verdict(self.root)
        self.answered("acme/shop")
        self.record("confirm", card=self.merge_card(8))
        out = [self._told()]
        for command in ("later 7", "later 7 --undo"):
            self.run_cmd(command)
            out.append(self._told())
        card = self._card(seven)
        self.change(seven, github=dict(card["github"], head=answers.NEXT), evidence=dict(card["evidence"], head=answers.NEXT))
        return out + [self._told()]

    def _card(self, card_id):
        return next(i for i in pipeline.snapshot()["items"] if i["id"] == card_id)

    @unittest.skipUnless(NODE and NODE_MODULES, "needs node with react, react-dom and jsdom installed")
    def test_real_app_sequences(self):
        build = _build()
        with tempfile.TemporaryDirectory(prefix="foreman-panel-") as out:
            source = Path(PLUGIN_DIR, "desktop", "plugin.js").read_text(encoding="utf-8")
            Path(out, "plugin.classic.js").write_text(build.classic(source), encoding="utf-8")
            Path(out, "react.js").write_text(build.react_bundle(NODE_MODULES), encoding="utf-8")
            Path(out, "answers.json").write_text(json.dumps(self._answers()), encoding="utf-8")
            run = subprocess.run([NODE, str(SCRIPT), str(NODE_MODULES), out, str(PREVIEW / "shim.js")],
                                 capture_output=True, text=True, encoding="utf-8", timeout=240)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("ok", run.stdout)


if __name__ == "__main__":
    unittest.main()
