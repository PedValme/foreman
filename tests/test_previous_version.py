"""The state file between this version and the one listed before it (0.2.3), with that version's own code: a person may go
back to it, or have both at once in two harnesses. It may lose what it does not know; it must not make a change "ready"."""
import io
import json
import os
import subprocess
import sys
import tarfile
import unittest

from test_pipeline import NOW, PipelineCase  # first: it puts plugin/ on sys.path
from tests_support import ROOT
from foreman import grants, inbox, pipeline

LISTED = "83d3123097908e1a26003eba5f7c3f2d1e6de323"  # Foreman 0.2.3
A, B = "a" * 40, "b" * 40

RUN = """
import json, sys
sys.path.insert(0, sys.argv[1])
from foreman import grants, pipeline
grants.STORE_DIR_OVERRIDE = sys.argv[2]
pipeline.CLOCK = lambda: float(sys.argv[3])
pipeline.NOTIFIER = lambda event: None
pipeline.SETTINGS_OVERRIDE = {"auto_review": "merge"}
for name, ref, args in json.loads(sys.argv[4]):
    getattr(pipeline, name)(pipeline.Ref(**ref), *args)
print(json.dumps(pipeline.snapshot()))
"""


def has_it():
    try:
        return subprocess.run(["git", "cat-file", "-e", LISTED + "^{commit}"], cwd=ROOT, capture_output=True).returncode == 0
    except OSError:
        return False


@unittest.skipUnless(has_it(), "this clone does not have the commit of 0.2.3")
class WithTheVersionBefore(PipelineCase):
    def setUp(self):
        super().setUp()
        self.old = os.path.join(self.tmp, "0.2.3")
        packed = subprocess.run(["git", "archive", "--format=tar", LISTED, "plugin/foreman"], cwd=ROOT, capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
            for member in tar.getmembers():
                if member.isfile():
                    path = os.path.join(self.old, *member.name.split("/"))
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.write(tar.extractfile(member).read())

    def before(self, *steps):
        """``steps`` ((function, what its Ref takes, the other arguments)...) run by 0.2.3; the state as it reads it."""
        done = subprocess.run([sys.executable, "-c", RUN, os.path.join(self.old, "plugin"), grants.store_dir(), str(self.clock[0]),
                               json.dumps(steps)], capture_output=True)
        self.assertEqual((done.returncode, b"Traceback" in done.stderr), (0, False), done.stderr.decode("utf-8", "replace"))
        return json.loads(done.stdout)

    def pr(self, head=A, number=6):
        return {"slug": "acme/widgets", "root": self.root, "kind": "pr", "number": number, "branch": "feat/x", "head": head}

    def item(self, number=6):
        return pipeline.get("acme/widgets#pr:%d" % number)

    def place(self):
        return inbox.place(self.item(), self.clock[0])

    def ready(self):
        ref = pipeline.Ref(**self.pr())
        pipeline.record_gate(ref, "pass", "CLEAN", "gate", evidence=dict(head=A, base="main", status="pass", detail="CLEAN"))
        pipeline.record_review(ref, {"verdict": "PASS", "findings": [], "cache_key": "k"})

        def github(data, meta):
            data["items"][0].update(github={"state": "OPEN", "head": A, "base": "main", "at": NOW}, later={"head": A, "base": "main", "at": NOW})
        pipeline._mutate(github)
        self.assertEqual(self.place(), ("yours", "ready"))

    def test_what_it_wrote_is_read(self):
        bad = {"verdict": "BLOCKED", "findings": [{"severity": "BLOCKING", "file": "a.py"}], "cache_key": "k"}
        said = self.before(("record_gate", self.pr(), ["pass", "CLEAN", "gate"]), ("record_review", self.pr(), [bad, "ready", True]),
                           ("record_waiting", self.pr(), []), ("record_merged", self.pr(number=7), ["squash"]),
                           ("count_model_call", self.pr(), []))
        self.assertEqual(pipeline.snapshot(), said)
        self.assertNotIn(self.place()[1], ("ready", "question"))  # nobody can say whether that question is still open
        self.assertEqual((self.item()["bounces"], pipeline.model_calls(pipeline.Ref(**self.pr()))), (1, 1))
        pipeline.record_gate(pipeline.Ref(**self.pr(B)), "pass", "CLEAN")
        self.assertEqual((self.item()["head"], self.item()["stage"], self.item(7)["stage"]), (B, "review", "merged"))

    def test_it_reads_and_updates_what_this_one_wrote_and_what_it_does_not_know_stays(self):
        self.ready()
        pipeline.record_waiting(pipeline.Ref(**self.pr()))
        kept = {k: self.item()[k] for k in ("github", "evidence", "later", "question")}
        self.before(("record_event", self.pr(), ["from before"]), ("record_gate", self.pr(), ["pass", "CLEAN", "again"]))
        self.assertEqual({k: self.item()[k] for k in kept}, kept)
        self.assertEqual((self.place(), inbox.put_off(self.item())), (("yours", "ready"), True))
        self.tick(pipeline.QUESTION_SECONDS)
        self.assertEqual(self.item()["stage"], "ready")  # the question it carried along ended all the same

    def test_it_forgets_what_the_person_said_of_a_repository_and_nothing_else(self):
        self.ready()
        self.assertTrue(pipeline.set_trials("acme/widgets", self.root, True))
        self.before(("record_event", self.pr(), ["from before"]))
        self.assertEqual((pipeline.trials(), self.place()), ([], ("yours", "ready")))  # it counts again: never hidden by mistake

    def test_another_commit_it_saw_is_not_ready(self):
        self.ready()
        self.before(("record_gate", self.pr(B), ["pass", "CLEAN", "gate"]),
                    ("record_review", self.pr(B), [{"verdict": "PASS", "findings": [], "cache_key": "k2"}]))
        item = self.item()
        item["github"] = dict(item["github"], head=B)  # what GitHub answers next
        self.assertEqual(inbox.place(item, self.clock[0]), ("moving", "not_inspected"))

    def test_a_card_it_starts_again_or_finishes_is_not_ready(self):
        self.ready()
        self.before(("record_rejected", self.pr(), ["no"]), ("record_gate", self.pr(B), ["pass", "CLEAN", "gate"]))
        self.assertNotEqual(self.place()[0], "yours")
        pipeline.record_gate(pipeline.Ref(**self.pr(B)), "pass", "CLEAN")
        self.before(("record_merged", self.pr(B), ["squash"]))
        self.assertEqual(self.place(), ("history", "merged"))


if __name__ == "__main__":
    unittest.main()
