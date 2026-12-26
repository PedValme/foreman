"""What is not the person's turn, and what they say of a whole repository: the lists beside the number, repositories for
trials, one they stop following, one GitHub renamed, and exceptions that are not there to decide any more."""
import os
import time
import unittest
from unittest import mock

from test_board import OID
from test_inbox import A, ANSWERED, NOW, card, evidence, github, ready
from test_inbox_answers import AnswersCase
from test_read import SID, ready_card
from test_reconcile import SHOP, LookCase, pull
from foreman import act, commands, detector, gate, grants, inbox, panel_api, pipeline, reconcile

TRIALS = {"acme/shop": {"as": "trials", "at": NOW}}
MERGED = [{"name": "owner", "status": "approved"}]


class Words(unittest.TestCase):
    def say(self, item):
        return inbox.say(item, inbox.place(item, NOW)[1])

    def test_history_says_who_ended_it_and_where(self):
        self.assertEqual(self.say(dict(card(1, stage="merged"), stages=MERGED)), "merged by you, from Foreman")
        self.assertEqual(self.say(card(1, stage="merged")), "merged on GitHub")
        self.assertEqual(self.say(card(1, github=github("MERGED"))), "merged on GitHub")
        self.assertEqual(self.say(card(1, github=github("CLOSED"))), "closed on GitHub, not merged")
        mine = card(1, stage="rejected", github=github("CLOSED"), events=[{"at": "", "text": "Rejected and closed: no"}])
        self.assertEqual(self.say(mine), "closed by you, from Foreman")

    def test_a_blocked_one_says_by_what(self):
        failed = dict(evidence("fail"), detail="1 blocker(s): test-deleted; 2 SARIF note(s)")
        self.assertEqual(self.say(card(1, github=github(), evidence=failed)), "blocked by the gate: test-deleted")
        self.assertEqual(self.say(card(1, github=github(mergeable="CONFLICTING"))), "conflicts with main")

    def test_what_a_damaged_card_has_is_no_words(self):
        for item in ({"stages": 3, "events": [4], "github": []}, {"stuck": {"why": 5}}, {}):
            for why in ("gate", "conflicts", "stuck", "merged", "closed", "review"):
                self.assertIsInstance(inbox.say(item, why), str)


class ForTrials(unittest.TestCase):
    def box(self, *cards, **more):
        return inbox.inbox(cards, repos=ANSWERED, now=NOW, follow=TRIALS, **more)

    def test_it_counts_nowhere(self):
        box = self.box(ready(1), card(2, github=github()), card(3, stage="merged"), ready(4, repo="acme/other"), trial_asks=2)
        self.assertEqual(box["total"], 1)
        self.assertEqual(box["counts"], {"yours": 1, "blocked": 0, "moving": 0, "history": 0, "later": 0, "trials": 5})
        self.assertEqual(box["not_inspected"], 0)
        self.assertEqual(box["rows"]["acme/shop#pr:1"], {"view": "yours", "why": "ready", "later": False, "trials": True})

    def test_nor_is_a_zero_unsure_for_it(self):
        box = inbox.inbox([card("x", "branch")], repos={"acme/shop": {"at": None, "why": "no network"}}, now=NOW, follow=TRIALS)
        self.assertEqual((box["certain"], box["unchecked"]), (True, []))

    def test_a_merge_asked_there_now_is_still_a_question(self):
        box = self.box(ready(1), questions=[("acme/shop", 1)])
        self.assertEqual((box["total"], box["rows"]["acme/shop#pr:1"]["trials"]), (1, False))

    def test_two_folders_of_one_name_without_a_remote_are_two(self):
        one, two = (card("x", "branch", repo="local/shop", root=r) for r in ("/a/shop", "/b/shop"))
        follow = {inbox.repo_key("local/shop", "/a/shop"): {"as": "trials"}}
        self.assertEqual([inbox.inbox([c], now=NOW, follow=follow)["counts"]["trials"] for c in (one, two)], [1, 0])

    def test_what_is_not_understood_marks_nothing(self):
        for follow in (None, 3, {"acme/shop": 4}, {"acme/shop": {"as": ["trials"]}}, {"acme/shop": {"as": "x"}}):
            self.assertEqual(inbox.inbox([ready(1)], repos=ANSWERED, now=NOW, follow=follow)["total"], 1)


class SinceWhen(unittest.TestCase):
    def test_a_zero_with_nothing_under_way_says_when_it_was_checked(self):
        box = inbox.inbox([], repos={"a/b": {"at": NOW - 120}, "c/d": {"at": NOW - 60}, "e/f": {"at": NOW - 9 * 86400}}, now=NOW)
        self.assertEqual((inbox.headline(box, NOW), box["repos"]), (("Nothing needs your decision", "checked 2 min ago"), 2))


class Marked(AnswersCase):
    """By command and by button: the same work."""

    def pressed(self, **params):
        got = act.rpc(dict(params, cwd=self.root), session_id=SID)
        if "refused" in got:
            return got["refused"]
        limit = time.monotonic() + 30
        while True:
            [run] = [r for r in panel_api.read_commands(os.path.join(grants.store_dir(), "running")) if r["id"] == got["id"]]
            if run["state"] != "running" or time.monotonic() > limit:
                return run["output"]
            time.sleep(0.02)

    def test_a_folder_reached_by_a_link_is_the_same_one(self):
        link = os.path.join(self.tmp, "link")
        try:
            os.symlink(self.root, link)
        except (OSError, NotImplementedError):
            return  # a Windows without that permission has no such folder
        ready_card("local/repo", link, 7)
        self.assertTrue(pipeline.set_trials("local/repo", self.root, True))
        self.assertEqual(self.snapshot()["inbox"]["counts"]["trials"], 1)
        self.assertTrue(pipeline.set_trials("local/repo", self.root, False))
        self.assertEqual((self.snapshot()["inbox"]["counts"]["trials"], pipeline.trials()), (0, []))

    def test_a_repository_for_trials_is_apart_in_every_view_and_back(self):
        ready_card("local/repo", self.root, 7)
        ready_card("acme/shop", "/gone", 4)
        self.marked()
        commands.verdict(self.root)
        self.answered("acme/shop")
        self.assertEqual(self.ask("waiting")["total"], 3)
        self.assertIn("is for trials now", self.run_cmd("trials on"))
        waiting, snap = self.ask("waiting"), self.snapshot()
        self.assertEqual((waiting["total"], snap["inbox"]["total"], snap.get("asks")), (1, 1, None))
        self.assertEqual(([c["number"] for c in waiting["changes"]], waiting["allows"]), ([4], []))
        trials = waiting["lists"]["trials"]
        self.assertEqual(([c["number"] for c in trials["rows"]], len(trials["allows"]), waiting["inbox"]["counts"]["trials"]), ([7], 1, 2))
        self.assertTrue(self.ask("repository")["trials"])
        self.assertIn("local/repo #7", self.run_cmd("pipeline trials"))
        self.assertIn(trials["allows"][0]["id"], self.run_cmd("pipeline trials"))
        self.assertIn("local/repo", self.run_cmd("trials"))
        self.assertIn("like any other", self.run_cmd("trials off"))
        self.assertEqual(self.ask("waiting")["total"], 3)

    def test_the_gate_is_the_same_there(self):
        self.run_cmd("trials on")
        self.feature()
        self.assertEqual(commands.verdict(self.root)["verdict"], "BLOCKED")

    def test_its_exceptions_do_not_take_the_place_of_the_ones_that_count(self):
        data, now = grants._load(), time.time()
        for n in range(61):
            repo, slug = ("/gone", "acme/shop") if n else ("/x", "acme/real")
            data["pending"]["%064x:t" % n] = {"id": "%08x" % n, "rule": "test-skipped", "location": "a.py:1", "message": "m", "repo": repo, "slug": slug, "created": now + n - 61}
        grants._save(data)
        pipeline.set_trials("acme/shop", "/gone", True)
        waiting = self.ask("waiting")
        self.assertEqual((waiting["total"], [a["id"][:8] for a in waiting["allows"]], waiting["more"], len(waiting["lists"]["trials"]["allows"])),
                         (1, ["00000000"], 0, 50))

    def test_it_tells_nobody(self):
        sent = []
        self.addCleanup(setattr, pipeline, "NOTIFIER", pipeline.NOTIFIER)
        pipeline.NOTIFIER = sent.append
        self.run_cmd("trials on")
        for slug, root in (("local/repo", detector.find_repo(self.root)), ("acme/shop", "/gone")):
            pipeline.record_needs_owner(pipeline.Ref(slug, root, "branch", branch="x", head=OID), "stuck")
        self.assertEqual([e["repo"] for e in sent], ["acme/shop"])

    def test_a_button_says_what_it_changes(self):
        self.assertIn("is for trials now", self.pressed(action="trials", on=True, repo=self.root))
        self.assertEqual([t.split(" (")[0] for t in pipeline.trials()], ["local/repo"])
        for params in (dict(action="trials", repo=self.root), dict(action="trials", on="yes"), dict(action="unfollow"),
                       dict(action="unfollow", repo="../x"), dict(action="unfollow", repo=self.root)):
            self.assertIn("refused", act.rpc(dict(params, cwd=self.root), session_id=SID), params)

    def test_the_other_lists_say_why_each_one_is_there(self):
        pipeline.record_gate(pipeline.Ref("acme/shop", "/gone", "branch", branch="bad", head=A), "fail", "1 blocker(s): test-deleted")
        ready_card("acme/shop", "/gone", 4, stage="merged")
        ready_card("acme/shop", "/gone", 5, github=dict(github("CLOSED", head=OID), ended="2026-11-09T10:00:00Z"))
        lists = self.ask("waiting")["lists"]
        self.assertEqual([(r["branch"], r["said"], r["repository"]) for r in lists["blocked"]["rows"]],
                         [("bad", "blocked by the gate: test-deleted", "shop")])
        self.assertEqual({r["number"]: r["said"] for r in lists["history"]["rows"]}, {4: "merged on GitHub", 5: "closed on GitHub, not merged"})
        self.assertIn("closed on GitHub, not merged", self.run_cmd("pipeline history"))
        self.assertIn("Blocked 1 · History 2", " ".join(self.run_cmd("pipeline").split()))


class Follows(LookCase):
    def missing(self):
        self.card(1, head=A)
        self.card("feat/x", head=A)
        del self.hub.repos[SHOP]
        self.look()

    def test_one_that_github_does_not_find_can_be_left_and_comes_back_with_work(self):
        self.missing()
        [said] = self.box()["unchecked"]
        self.assertEqual((said["repo"], said["missing"], self.box()["certain"]), (SHOP, True, False))
        self.assertIn("Its 2 changes went to the history", commands.cmd_unfollow(SHOP))
        self.assertEqual({self.view(i) for i in self.cards()}, {("history", "left")})
        asked = len(self.hub.calls)
        self.later(4000)
        self.look(fresh=True)
        self.assertEqual((len(self.hub.calls), self.box()["certain"], self.box()["unchecked"]), (asked, True, []))
        pipeline.record_gate(pipeline.Ref(SHOP, self.root, "branch", branch="feat/x", head="c" * 40), "pass", "CLEAN")
        self.assertEqual((self.view("%s#branch:feat/x" % SHOP), self.view(self.pr(1))), (("moving", "branch"), ("history", "left")))
        self.hub.repos[SHOP] = [pull(1)]  # it is found again, and that one is open
        self.look()
        self.assertEqual(self.view(self.pr(1))[0], "moving")

    def test_one_that_github_answers_for_or_did_not_answer_now_is_not_left(self):
        self.card(1, head=A)
        self.hub.repos[SHOP] = [pull(1)]
        self.look()
        self.assertIn("Nothing was changed", commands.cmd_unfollow(SHOP))
        self.hub.fail = OSError("no network")
        self.later()
        self.look(fresh=True)
        self.assertFalse(self.box()["unchecked"][0]["missing"])
        self.assertIn("Nothing was changed", commands.cmd_unfollow(SHOP))
        self.assertEqual(self.view(self.pr(1))[0], "moving")

    def renamed(self, to="acme/store"):
        def edit(name, said):
            said["data"]["repository"]["nameWithOwner"] = to
            return 0, said, ""
        self.hub.edit = edit
        return to

    def test_a_renamed_one_is_followed_under_the_name_its_folder_has(self):
        self.card(1, head=A)
        new = self.renamed()
        self.hub.repos[SHOP] = self.hub.repos[new] = [pull(1, state="CLOSED", repo=new)]
        self.look()
        self.assertEqual((self.view(self.pr(1)), self.repos()[SHOP]["why"]), (("history", "closed"), None))
        self.card(2, head=A)
        self.hub.repos[new] = [pull(2, repo=new)]
        self.hub.repos[SHOP] = [pull(2, state="MERGED")]  # somebody else's by now
        pipeline._mutate(lambda data, meta: data["items"][1].update(github=dict(github(), repo=new)))
        self.later()
        self.look()
        self.assertEqual(self.view(self.pr(2))[0], "moving")
        self.assertIn("name=store", self.hub.calls[-1])

    def test_its_cards_take_the_new_name_when_no_folder_has_the_old_one(self):
        self.card(1, head=A)
        self.card("feat/x", head=A)
        self.card(1, repo="acme/store", head=A)  # made under the new name already
        self.assertTrue(pipeline.set_trials(SHOP, self.root, True))
        new = self.renamed()
        self.git("remote", "set-url", "origin", "https://github.com/%s.git" % new)
        pipeline._mutate(lambda data, meta: data["items"][0]["target"].update(url="https://github.com/%s/pull/1" % SHOP))
        self.hub.repos[SHOP] = self.hub.repos[new] = [pull(1, "one", state="MERGED", repo=new)]
        self.look()
        self.assertEqual(sorted(self.cards()), ["acme/store#branch:feat/x", "acme/store#pr:1"])
        self.assertEqual((self.view("acme/store#pr:1"), list(self.repos()), pipeline.trials()), (("history", "merged"), [new], [new]))

    def test_when_it_ended_is_githubs(self):
        self.card(1, head=A)
        self.hub.repos[SHOP] = [dict(pull(1, state="MERGED"), closedAt="2026-11-08T09:00:00Z")]
        self.look()
        self.assertEqual(inbox.ended(self.cards()[self.pr(1)]), "2026-11-08T09:00:00Z")


class ExceptionsThatAreGone(LookCase):
    def setUp(self):
        super().setUp()
        reconcile._reread.clear()
        self.git("checkout", "-q", "-b", "feat/x")
        self.line = "@pytest.mark." + "skip  # " + commands.MARKER + " slow\n"
        self.write("tests/test_x.py", "import pytest\n" + self.line + "def test_x(): assert True\n")
        commands.verdict(self.root)
        self.assertEqual([e["branch"] for e in grants.pending()], ["feat/x"])

    def clean(self):
        self.write("tests/test_x.py", "import pytest\ndef test_x(): assert True\n")

    def test_one_that_left_the_code_stops_waiting(self):
        self.look()
        self.assertEqual(len(grants.pending()), 1)  # it is there
        self.commit("marked")
        reconcile._reread.clear()
        self.look()
        self.assertEqual(len(grants.pending()), 1)  # and there once committed
        self.clean()
        self.commit("fixed")
        reconcile._reread.clear()
        self.look()
        self.assertEqual(grants.pending(), [])

    def test_a_verdict_ends_it_too_and_allows_nothing(self):
        self.clean()
        commands.verdict(self.root, record=False)
        self.assertEqual(len(grants.pending()), 1)  # what only reads
        commands.verdict(self.root)
        self.assertEqual((grants.pending(), grants._load()["granted"]), ([], {}))

    def test_on_another_branch_nothing_says_that_it_is_gone(self):
        self.commit("marked")
        self.git("checkout", "-q", "main")
        self.look()
        commands.verdict(self.root)
        self.assertEqual(len(grants.pending()), 1)

    def test_one_that_cannot_be_read_goes_on_waiting(self):
        self.clean()
        with mock.patch.object(detector, "scan_worktree", side_effect=lambda repo: detector.Report(repo.root, "worktree", findings=[], errors=["x"])):
            self.assertEqual(commands.verdict(self.root)["errors"], ["x"])
        self.assertEqual(len(grants.pending()), 1)

    def waits(self):
        reconcile._reread.clear()
        self.later()
        self.look()
        return len(grants.pending())

    def gate(self, command):
        out = gate.on_pre_tool_call("terminal", {"command": command, "workdir": self.root}, task_id="t", session_id="t")
        self.assertEqual(out["action"], "block")

    def test_what_only_a_command_showed_is_not_looked_for_in_this_branch(self):
        self.commit("marked")
        for item in grants.pending():
            grants.end([item["key"]])
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "other")
        self.write("app.py", "z = 3\n")
        self.commit("other")
        self.gate("git push origin feat/x")
        self.assertEqual((len(grants.pending()), self.waits()), (1, 1))
        self.write("app.py", "z = 4\n")
        self.git("add", "-A")
        self.gate("git commit -m 'uses ghp_%s %s'" % ("a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", commands.MARKER))
        self.assertEqual((len(grants.pending()), self.waits()), (2, 2))

    def test_one_the_gate_found_in_a_commit_ends_when_it_leaves_the_code(self):
        for item in grants.pending():
            grants.end([item["key"]])
        self.git("add", "-A")
        self.gate("git commit -m x")
        self.assertEqual(([e["branch"] for e in grants.pending()], self.waits()), (["feat/x"], 1))
        self.clean()
        self.assertEqual(self.waits(), 0)

    def test_a_push_of_another_branch_leaves_it_to_the_person(self):
        self.commit("marked")
        self.git("branch", "feat/z")
        self.git("checkout", "-q", "main")
        self.gate("git push origin feat/z")  # the same mark, there too
        self.git("checkout", "-q", "feat/x")
        self.clean()
        self.commit("fixed")
        self.assertEqual(self.waits(), 1)

    def test_a_read_does_not_claim_what_a_push_of_another_branch_showed(self):
        self.commit("marked")
        self.git("branch", "feat/y")
        for item in grants.pending():
            grants.end([item["key"]])
        self.git("checkout", "-q", "feat/y")
        self.gate("git push origin feat/x")
        commands.verdict(self.root)
        self.clean()
        self.commit("fixed")
        self.assertEqual(self.waits(), 1)

    def test_the_gate_does_not_forget_where_a_read_found_it(self):
        self.commit("marked")
        self.gate("git push origin feat/x")
        self.assertEqual([e["branch"] for e in grants.pending()], ["feat/x"])

    def test_one_on_two_branches_is_not_ended_by_one_of_them(self):
        self.commit("marked")
        other = os.path.join(self.tmp, "tree")
        self.git("worktree", "add", "-q", "-b", "feat/y", other)
        commands.verdict(other)
        self.assertEqual(len(grants.pending()), 1)
        self.write(os.path.join(other, "tests", "test_x.py"), "import pytest\ndef test_x(): assert True\n")
        self.look(other)
        commands.verdict(other)
        commands.verdict(other)
        self.assertEqual(len(grants.pending()), 1)

    def test_a_branch_is_read_again_once_a_minute(self):
        with mock.patch.object(commands, "verdict") as read_again:
            for _ in range(3):
                self.look()
        self.assertEqual(read_again.call_count, 1)

    def test_a_damaged_one_does_not_stop_the_others(self):
        data = grants._load()
        data["pending"]["f" * 64 + ":x"] = {"id": "x", "branch": ["a"], "repo": self.root, "created": time.time()}
        grants._save(data)
        self.clean()
        self.assertEqual(self.waits(), 1)

    def test_a_merged_pull_request_does_not_end_what_is_still_here(self):
        self.card(1, head=A)
        ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        self.hub.repos[SHOP] = [dict(pull(1, state="MERGED"), closedAt=ended)]
        self.assertEqual(self.waits(), 1)

    def test_it_ends_with_its_pull_request(self):
        self.commit("marked")
        self.git("checkout", "-q", "main")
        ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        self.card(1, head=A)
        self.hub.repos[SHOP] = [dict(pull(1, state="CLOSED"), closedAt="2020-01-01T00:00:00Z")]
        self.look()
        self.assertEqual(len(grants.pending()), 1)  # marked after that one ended: of the next one
        self.card(2, head=A)
        self.hub.repos[SHOP].append(dict(pull(2, state="MERGED"), closedAt=ended))
        self.later()
        self.look()
        self.assertEqual(grants.pending(), [])


if __name__ == "__main__":
    unittest.main()
