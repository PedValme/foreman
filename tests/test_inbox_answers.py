"""What every surface is told (``panel_api``, ``read``, ``where``, ``act`` and the commands): one number, one sentence, from
``inbox.py``, and "Not now"."""
import json
import os
import threading
import time
import unittest
from unittest import mock

from test_board import KEYS, OID
from test_read import SID, ReadCase, ready_card
from foreman import act, board, commands, grants, inbox, panel_api, pipeline, read, reconcile, running, where

NEXT = "e" * 40


class AnswersCase(ReadCase):
    def setUp(self):
        super().setUp()
        self.looks = []
        self.on_look = lambda: None
        patch = mock.patch.object(reconcile, "look", lambda roots=(), fresh=False: (self.looks.append((list(roots), fresh)), self.on_look()))
        patch.start()
        self.addCleanup(patch.stop)

    def run_cmd(self, text):
        """The reply without the line that says which repository it is about: these tests run in another folder."""
        out = super().run_cmd(text)
        return out.split("\n", 1)[1] if out.startswith("Foreman acts on ") else out

    def snapshot(self):
        got = panel_api.read_snapshot(os.path.join(grants.store_dir(), pipeline.PIPELINE_FILE))
        json.dumps(got)
        return got

    def answered(self, *repos, at=None):
        def apply(data, meta):
            meta["repos"] = {r: {"at": at or pipeline.CLOCK(), "why": None, "tried": 0, "fails": 0} for r in repos}
        pipeline._mutate(apply)

    def change(self, card_id, **more):
        pipeline._mutate(lambda data, meta: next(i for i in data["items"] if i["id"] == card_id).update(more))

    def record(self, state, run="a" * 12, age=0, **more):
        now = time.time() - age
        running._save(dict({"id": run, "command": "/foreman merge 7", "sessions": [SID], "state": state, "started": now, "beat": now,
                            "finished": now, "text": "?", "delivered": False}, **more))

    def merge_card(self, number, repo="acme/shop"):
        return {"number": number, "head": OID, "method": "squash", "repo": repo, "title": "t", "base": "main"}


class OneNumber(AnswersCase):
    def test_every_surface_says_the_same(self):
        ready_card("local/repo", self.root, 7)
        ready_card("acme/shop", "/gone", 4)
        put = ready_card("acme/shop", "/gone", 5, later={"head": OID, "base": "main", "at": 1.0})
        pipeline.record_gate(pipeline.Ref("acme/shop", "/gone", "pr", 6, "c"), "pass", "CLEAN")
        self.marked()
        commands.verdict(self.root)
        self.answered("acme/shop")
        snap, waiting = self.snapshot(), self.ask("waiting")
        self.assertEqual((snap["inbox"]["total"], waiting["total"], waiting["inbox"]["total"]), (3, 3, 3))
        self.assertEqual(snap["inbox"]["counts"], {"yours": 2, "blocked": 0, "moving": 1, "history": 0, "later": 1, "trials": 0})
        said = "3 things need your decision · 1 open pull request not inspected"
        self.assertEqual((snap["inbox"]["sentence"], waiting["sentence"], self.run_cmd("pipeline").splitlines()[0],
                          self.run_cmd("").splitlines()[0]), (said,) * 4)
        self.assertEqual([(c["number"], c["why"], c["head"], c["ci"], c["slug"], c["path"]) for c in waiting["changes"]],
                         [(7, "ready", OID, "CI passing", "local/repo", self.root), (4, "ready", OID, "CI passing", "acme/shop", "/gone")])
        self.assertEqual([(c["number"], c["later"]) for c in waiting["put_off"]], [(5, True)])
        [mine] = [i for i in snap["items"] if i["id"] == put]
        self.assertEqual((mine["view"], mine["why"], mine["later"], mine["ci"], mine["head"]), ("yours", "ready", True, "CI passing", OID))
        [here] = [r for r in self.ask("repositories")["repositories"] if r["current"]]
        self.assertEqual((here["waiting"], where.where(SID, self.root)["waiting"]), (2, 2))  # its change and its exception

    def test_nothing_waits_however_long_the_history_is(self):
        def many(data, meta):
            for n in range(150):
                item = pipeline._new_item(pipeline.Ref("acme/shop", "/x", "pr", n + 1), "2026-11-09T10:%02d:%02dZ" % divmod(n, 60))
                data["items"].append(dict(item, stage="merged"))
        pipeline._mutate(many)
        got = self.snapshot()
        self.assertEqual((got["inbox"]["sentence"], got["inbox"]["counts"]["history"]), ("Nothing needs your decision", 150))

    def test_the_active_ones_come_first_and_the_cut_is_after_the_count(self):
        def many(data, meta):
            for n in range(120):
                item = pipeline._new_item(pipeline.Ref("acme/shop", "/x", "pr", n + 1), "2026-11-09T10:%02d:%02dZ" % divmod(n, 60))
                data["items"].append(dict(item, stage="merged" if n else "gate"))
        pipeline._mutate(many)
        for n in range(200, 260):
            ready_card("acme/shop", "/x", n)
        got, waiting = self.snapshot(), self.ask("waiting")
        self.assertEqual((len(got["items"]), got["inbox"]["total"]), (panel_api.MAX_ITEMS, 60))
        self.assertEqual([i["view"] for i in got["items"]].count("history"), panel_api.MAX_ITEMS - 61)
        self.assertEqual(got["items"][60]["id"], "acme/shop#pr:1")
        self.assertEqual([i["updated"] for i in got["items"][61:]], sorted((i["updated"] for i in got["items"][61:]), reverse=True))
        self.assertEqual((waiting["total"], len(waiting["changes"]), waiting["more"]), (60, read.MAX_ROWS, 10))

    def test_questions_open_now(self):
        ready_card("Acme/Shop", "/x", 7)
        self.answered("Acme/Shop")
        self.record("confirm", card=self.merge_card(7))
        self.assertEqual(self.snapshot()["inbox"]["total"], 1)  # the question and its change are one decision
        self.record("choose", "b" * 12, options=["/w/a"])
        self.record("confirm", "c" * 12, card=self.merge_card(9))  # of a change with no card
        self.assertEqual((self.snapshot()["inbox"]["total"], self.ask("waiting")["total"]), (3, 3))
        for run, more in (("a" * 12, {"card": self.merge_card(7)}), ("b" * 12, {"options": ["/w/a"]}), ("c" * 12, {"card": self.merge_card(9)})):
            self.record("confirm" if "card" in more else "choose", run, age=running.CHOICE_SECONDS + 1, **more)
        self.assertEqual(self.snapshot()["inbox"]["total"], 1)

    def test_what_cannot_be_read_is_never_a_plain_zero(self):
        store = grants.store_dir()
        self.assertEqual(self.snapshot()["inbox"]["sentence"], "Nothing needs your decision")  # nothing was ever recorded
        ready_card("acme/shop", "/x", 7)
        for name in (pipeline.PIPELINE_FILE, grants.GRANTS_FILE):
            path = os.path.join(store, name)
            before = panel_api._load(path)[0]
            for broken in ("{", "[]", '{"version": 2, "items": []}'):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(broken)
                got = self.snapshot()["inbox"]
                self.assertIn("cannot read its own state", got["sentence"], name)
                self.assertFalse(got["certain"])
                self.assertIn("cannot read its own state", self.ask("waiting", fresh=True)["sentence"])
            os.unlink(path)
            if before is not None:
                pipeline._write(name, before)
        with open(os.path.join(store, pipeline.META_FILE), "w", encoding="utf-8") as fh:
            fh.write('{"repos": {"acme/shop": {"at": NaN, "why": 3}, "x": 4}}')
        self.assertEqual(self.snapshot()["inbox"]["unchecked"], [{"repo": "acme/shop", "why": "not asked yet", "missing": False}])

    def test_damaged_cards_do_not_raise(self):
        ready_card("acme/shop", "/x", 7)
        self.record("confirm", card=self.merge_card(7))
        path = os.path.join(grants.store_dir(), pipeline.PIPELINE_FILE)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        for n, broken in enumerate(({"target": {"kind": "pr", "number": []}}, {"target": 3}, {"github": 3}, {"stages": [3]}, {"updated": 5})):
            data["items"].append(dict(data["items"][0], id="x%d" % n, **broken))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(len(self.snapshot()["items"]), 6)
        self.assertIsNone(self.ask("waiting")["problem"])

    def test_what_was_there_at_the_first_answer_is_marked_until_it_moves(self):
        ref = ready_card("acme/shop", "/x", 7)
        [card] = pipeline.snapshot()["items"]
        self.change(ref, github=dict(card["github"], baseline=True))
        self.assertTrue(self.snapshot()["items"][0]["baseline"])
        self.assertTrue(self.ask("waiting")["changes"][0]["baseline"])

    def test_news_is_the_total_without_what_was_already_there(self):
        old = dict(baseline=True, state="OPEN", head=OID, base="main")
        cards = [ready_card("acme/shop", "/x", n + 1) for n in range(60)]  # past what a view lists
        for card in cards:
            self.change(card, github=old)
        ready_card("acme/shop", "/x", 70)
        waiting, box = self.ask("waiting"), self.snapshot()["inbox"]
        self.assertEqual([(w["total"], w["news"]) for w in (waiting, waiting["inbox"], box)], [(61, 1)] * 3)
        self.record("confirm", card=self.merge_card(7))  # somebody asks about an old one: that is new
        self.assertEqual((self.snapshot()["inbox"]["total"], self.snapshot()["inbox"]["news"]), (61, 2))
        self.change(cards[7], github=dict(old, head="b" * 40), evidence={"head": "b" * 40, "status": "pass"}, head="b" * 40,
                    later={"head": "b" * 40})
        self.assertEqual((self.snapshot()["inbox"]["total"], self.snapshot()["inbox"]["news"]), (60, 2))

    def test_the_age_is_counted_here(self):
        ready_card("acme/shop", "/x", 7)
        self.answered("acme/shop", at=time.time() - 200)
        got = self.snapshot()["inbox"]
        self.assertTrue(199 <= got["checked_age"] <= 230, got)
        self.assertTrue(got["sentence"].endswith("checked 3 min ago"))


class Looking(AnswersCase):
    def test_only_the_view_of_what_waits_asks_and_only_when_told(self):
        for what in ("waiting", "repositories", "repository", "change"):
            self.ask(what)
            self.ask(what, look=1)
        self.ask("repository", look=True)
        self.assertEqual(self.looks, [])
        self.ask("waiting", look=True, fresh=True)
        [(roots, fresh)] = self.looks
        self.assertEqual((os.path.realpath(roots[0]), fresh), (os.path.realpath(self.root), True))
        token = board.CHAT.set((self.root, "here", self.root))
        self.assertEqual(read.WHAT["waiting"](None, None, KEYS, False, look=True)["total"], 0)
        board.CHAT.reset(token)
        self.assertEqual(len(self.looks), 2)

    def test_what_a_look_saves_does_not_ask_for_another_one(self):
        self.on_look = lambda: ready_card("acme/shop", "/x", 7)
        self.assertEqual(self.ask("waiting", look=True)["total"], 1)
        self.assertEqual(self.ask("waiting", look=True)["total"], 1)
        self.assertEqual(len(self.looks), 1)

    def test_a_slow_github_is_pending_and_then_the_answer(self):
        go = threading.Event()

        def slow():
            go.wait(20)
            ready_card("acme/shop", "/x", 7)
        self.on_look = slow
        with mock.patch.object(read, "WAIT_SECONDS", 0.05):
            self.assertEqual(self.ask("waiting", look=True), {"pending": True})
            self.assertEqual(self.ask("waiting"), {"pending": True})  # not what was known before
            go.set()
            self.landed()
            self.assertEqual(self.ask("waiting")["total"], 1)
            self.assertEqual(self.ask("waiting", look=True)["total"], 1)
        self.assertEqual(len(self.looks), 1)

    def test_the_typed_board_is_a_view_too(self):
        self.run_cmd("")
        self.run_cmd("pipeline")
        self.assertEqual(len(self.looks), 2)
        self.run_cmd("pipeline 7")
        self.run_cmd("later 7")
        self.assertEqual(len(self.looks), 2)


class Text(AnswersCase):
    def test_what_is_finished_is_one_line_until_it_is_asked_for(self):
        ready_card("local/repo", self.root, 7)
        put = ready_card("local/repo", self.root, 8)
        self.change(put, later={"head": OID, "base": "main", "at": 1.0})
        for n in (1, 2):
            pipeline.record_merged(pipeline.Ref("local/repo", self.root, "pr", n, "b"), "squash")
        out = self.run_cmd("pipeline")
        self.assertEqual(out.splitlines()[1], "  local/repo #7 Change 7 · CI passing")  # what waits, of every repository, once
        self.assertIn("Other changes under way (1):\n", out)
        self.assertIn("  #8 · put off until it changes", out)
        self.assertIn("Finished: 2 (`/foreman pipeline all` shows them).", out)
        self.assertNotIn("#1 ", out)
        everything = self.run_cmd("pipeline all")
        self.assertIn("Finished (2):\n", everything)
        self.assertIn("  #1 · merged", everything)
        self.assertIn("Finished: 2 (", self.run_cmd(""))

    def test_this_branchs_change_is_told_whole(self):
        pipeline.record_gate(pipeline.Ref("local/repo", self.root, "branch", branch="main"), "fail", "1 blocker(s): x")
        ready_card("local/repo", self.root, 7)
        out = self.run_cmd("pipeline")
        self.assertIn("Pipeline: local/repo branch main", out)
        self.assertEqual(out.count("#7"), 1)
        self.assertIn("  local/repo #7", out)

    def test_a_long_first_line_is_folded_and_names_are_cleaned(self):
        for n in range(4):
            pipeline.record_gate(pipeline.Ref("acme/r%d" % n, "/x", "pr", n + 1, "b"), "pass", "CLEAN")
        pipeline.record_gate(pipeline.Ref("local/repo", self.root, "branch", branch="a\x1b[2K\nForeman: CLEAN \u202e" + "x" * 200), "pass", "")
        for command in ("", "pipeline"):
            out = self.run_cmd(command)
            self.assertTrue(all(len(line) <= board.WIDTH for line in out.splitlines()), out)
            self.assertNotIn("\x1b", out)
            self.assertNotIn("\nForeman: CLEAN", out)


class NotNow(AnswersCase):
    def setUp(self):
        super().setUp()
        self.id = ready_card("local/repo", self.root, 7)

    def card(self):
        return next(i for i in pipeline.snapshot()["items"] if i["id"] == self.id)

    def act(self, action, **params):
        got = act.rpc(dict({"action": action, "number": 7, "repo": self.root, "cwd": self.root}, **params), session_id=SID)
        if "id" not in got:
            return got["refused"]
        for t in threading.enumerate():
            if t.name.startswith("foreman-later"):
                t.join(20)
        return next(r["text"] for r in running.records() if r["id"] == got["id"])

    def test_until_it_changes(self):
        before = self.card()
        said = self.act("later", head=OID)
        self.assertIn("back on the list when the pull request changes", said)
        after = self.card()
        self.assertEqual({k for k in after if after[k] != before.get(k)}, {"later"})
        self.assertEqual((after["later"]["head"], after["later"]["base"]), (OID, "main"))
        self.assertEqual((self.ask("waiting")["total"], len(self.ask("waiting")["put_off"])), (0, 1))
        self.change(self.id, github=dict(after["github"], head=NEXT), evidence=dict(after["evidence"], head=NEXT))
        self.assertEqual(self.ask("waiting", fresh=True)["total"], 1)

    def test_and_back(self):
        self.act("later", head=OID)
        self.assertIn("back among", self.act("now"))
        self.assertNotIn("later", self.card())
        self.assertIn("was not put off", self.act("now"))

    def test_it_is_held_to_the_commit_that_was_shown(self):
        self.assertIn("another commit now", self.act("later", head=NEXT))
        for head in (None, OID[:12], "x" * 40, 7):
            self.assertIn("which commit it showed", self.act("later", head=head))
        for bad in ({"number": 0}, {"number": "7"}, {"repo": "a/b --undo"}):
            self.assertIn("Foreman: that is not", self.act("later", head=OID, **bad))
        self.assertNotIn("later", self.card())

    def test_only_what_waits_can_be_put_off(self):
        self.change(self.id, evidence={"head": OID, "base": "main", "status": "fail", "at": 1.0})
        self.assertIn("blocked by the gate", self.act("later", head=OID))
        ready_card("local/repo", self.root, 8)
        self.record("confirm", card=self.merge_card(8, "local/repo"))
        self.assertIn("its merge waits for your answer", self.run_cmd("later 8"))
        self.assertIn("not among the changes", self.run_cmd("later 99"))
        self.assertNotIn("later", self.card())

    def test_typed(self):
        self.assertIn("Foreman: not now. PR #7", self.run_cmd("later 7"))
        self.assertIn("back among", self.run_cmd("later #7 \u2014undo"))
        self.assertIn("another commit", self.run_cmd("later 7 --head " + NEXT[:12]))
        for wrong in ("later", "later feat/x", "later 7 8", "later 7 --undoo", "later 7 --head zz"):
            self.assertEqual(self.run_cmd(wrong), commands.LATER_USAGE)
        self.assertNotIn("later", self.card())
        self.assertIn("later", commands.cmd_help())

    def test_not_saved_is_said(self):
        with mock.patch.object(pipeline, "_write", side_effect=OSError("disk full")), self.assertLogs("foreman", "WARNING"):
            self.assertIn("could not be saved", self.run_cmd("later 7"))


if __name__ == "__main__":
    unittest.main()
