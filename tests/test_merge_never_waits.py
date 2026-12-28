"""A merge never waits for a model or calls one: it shows the stored review of that exact diff, or says that there is none.
What a person answers over a reviewer's block is held to that commit and that review, and "Review first" is a command of
its own. Fakes only: no model, no network."""
import json
import os
import shutil
import threading
import time
import types
import unittest
from unittest import mock

from test_board import KEYS, FakeCtx, pr_view
from test_merge_two_steps import OID, OTHER, MergeCase, Window
from test_ownership import Owned
from test_pipeline import FakeLlm, answer, finding
from foreman import act, board, commands, grants, panel_api, pipeline, review, running
from foreman_hosts import neutral, pi, standin

BLOCK = answer([finding("BLOCKING", "app.py", "y = 2\n+z = 3", "Wrong total", 2)], "BLOCK")


def two_lines_added():
    return ("diff --git a/app.py b/app.py\nindex 1111111..2222222 100644\n--- a/app.py\n+++ b/app.py\n@@ -1 +1,3 @@\n"
            " x = 1\n+y = 2\n+z = 3\n")


class Never:
    """A model nobody may ask."""

    def complete_structured(self, **_kw):
        raise AssertionError("a merge asked a model")


class NoWait(MergeCase):
    def setUp(self):
        super().setUp()
        self._review = review._CTX
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][:3] != ("pr", "diff", "7")]
        self.gh.add(["pr", "diff", "7"], two_lines_added())
        self.reader(Never())

    def tearDown(self):
        review._CTX = self._review
        super().tearDown()

    def pr(self, number=7, **changes):
        super().pr(number, **changes)
        self.gh.add(["pr", "diff", str(number)], two_lines_added())

    def reader(self, llm):
        review._CTX = types.SimpleNamespace(llm=llm, get_config=lambda key, default=None: default, has_capability=lambda c: False)

    def level(self, name):
        pipeline.SETTINGS_OVERRIDE = {"auto_review": name}

    def reviewed(self, parsed=None, exc=None, fresh=True):
        """The person's own review of the pull request, some other time."""
        llm = FakeLlm(parsed=parsed or answer(), exc=exc)
        self.reader(llm)
        try:
            return review.review_now("7", KEYS, None, self.root, fresh)
        finally:
            self.reader(Never())

    def card_of(self):
        [record] = self.cards()
        return record

    def terminal(self, choice):
        board.bind(FakeCtx(choice=choice))


class CallsNoModel(NoWait):
    def every_surface(self):
        """Merge and confirm from Desktop, a terminal, a messaging chat and an adapter; how many merges were sent."""
        # Raising is not enough: what fails in a review is caught and told. That nobody called them is what counts.
        with mock.patch.object(review, "run_review", side_effect=AssertionError("a merge ran a review")) as ran, \
                mock.patch.object(Never, "complete_structured", side_effect=AssertionError("a merge asked a model")) as asked:
            self.addCleanup(lambda: self.assertEqual((ran.call_count, asked.call_count), (0, 0)))
            board.bind(Window())
            self.slash("merge 7")
            sent = []
            out = self.slash("merge 7 --confirm " + self.card_of()["id"])
            sent += self.merges()
            self.assertIn("merged PR #7", out)
            for platform in ("local", "cli", "telegram"):
                self.terminal("merge")
                out = commands.handle_slash("merge 7", session_key=KEYS[0], platform=platform)
                self.assertIn("merged PR #7", out)
                sent += self.merges()
            request = {"event": "command", "args": "merge 7", "cwd": self.root, "session": "s", "attended": True}
            host = pi.host(request)
            before = (board._CTX, review._CTX)
            with mock.patch.object(standin.reviewer._Context, "complete_structured", side_effect=AssertionError("a session")) as session:
                self.gh.add(["pr", "merge"], "")
                q = neutral.answer(host, request)["question"]
                out = neutral.answer(host, dict(request, answer={"id": q["id"], "value": "merge"}))["reply"]
            self.assertEqual((session.call_count, ran.call_count, asked.call_count), (0, 0, 0))
            self.assertEqual((board._CTX, review._CTX), before)
            self.assertIn("merged PR #7", out)
            sent += [c for c in self.gh.calls if c[:2] == ["pr", "merge"]]
        return len(sent)

    def test_at_any_level(self):
        for name in ("off", "merge", "finish"):
            with self.subTest(level=name):
                self.level(name)
                self.gh.calls.clear()
                self.assertEqual(self.every_surface(), 5)

    def test_off_is_what_an_unset_or_unknown_level_is(self):
        for saved, counts in (({}, "off"), ({"auto_review": "nonsense"}, "off"), ({"auto_review": "merge"}, "merge"),
                              ({"auto_review": "finish"}, "finish")):
            pipeline.SETTINGS_OVERRIDE = saved
            self.assertEqual(pipeline.level(), counts)

    def test_what_is_said_and_offered_without_a_review(self):
        for name, values in (("off", ["merge", "cancel"]), ("merge", ["review", "merge", "cancel"]), ("finish", ["review", "merge", "cancel"])):
            with self.subTest(level=name):
                self.level(name)
                self.terminal("cancel")
                self.slash("merge 7")
                question, choices = board._CTX.asked[0]
                self.assertIn("No second model has reviewed this change.", question)
                self.assertEqual([c["value"] for c in choices], values)
                board.bind(Window())
                self.slash("merge 7")
                shown = self.card_of()["card"]["review"]
                self.assertEqual((shown["state"], shown["line"], shown["can"], shown["first"]),
                                 ("none", "No second model has reviewed this change.", True, name != "off"))

    def test_yes_covers_a_missing_review_only_at_off(self):
        self.terminal(None)
        out = self.slash("merge 7 --yes")
        self.assertIn("No second model has reviewed this change.", out)  # and the reply says it
        self.assertEqual(len(self.merges()), 1)
        self.level("merge")
        self.terminal(None)
        self.assertIn("/foreman merge 7 --without-review --head " + OID[:12], self.slash("merge 7 --yes"))
        self.assertEqual(self.merges(), [])

    def test_a_review_that_passed_is_shown_and_asks_nothing_more(self):
        self.level("merge")
        self.reviewed()
        self.slash("merge 7")
        self.assertEqual(self.card_of()["card"]["review"]["state"], "passed")
        self.terminal(None)
        self.assertIn("merged PR #7", self.slash("merge 7 --yes"))

    def test_the_gate_still_refuses_whatever_is_typed(self):
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][:2] != ("pr", "diff")]
        from test_board import diff_adding_skip
        self.gh.add(["pr", "diff", "7"], diff_adding_skip())
        for words in ("--yes", "--without-review --head " + OID, "--over-review r" + "0" * 11 + " --head " + OID):
            self.assertIn("it is BLOCKED", self.slash("merge 7 " + words))
        self.assertEqual(self.merges(), [])


class OverTheBlock(NoWait):
    def blocked(self):
        self.assertEqual(self.reviewed(BLOCK)["verdict"], "BLOCKED")

    def shown(self):
        board.bind(Window())
        self.slash("merge 7")
        return self.card_of()

    def test_a_stored_block_counts_at_every_level(self):
        self.blocked()
        for name in ("off", "merge", "finish"):
            self.level(name)
            for words in ("", " --yes"):
                self.terminal("cancel")
                self.slash("merge 7" + words)
                [(question, choices)] = board._CTX.asked
                for part in ("The second-model review blocks this change", "BLOCKING app.py:2 — Wrong total", "quote: ", "why: because",
                             "fix: do it right", "/foreman reject 7"):
                    self.assertIn(part, question)
                self.assertEqual([c["value"] for c in choices], ["cancel", "anyway"])  # a stray Enter changes nothing
                self.assertEqual(self.merges(), [])

    def test_the_card_shows_each_finding_and_an_older_desktop_too(self):
        self.blocked()
        card = self.shown()["card"]
        [found] = card["review"]["findings"]
        self.assertEqual((found["file"], found["line"], found["title"], found["why"], found["fix"]),
                         ("app.py", 2, "Wrong total", "because", "do it right"))
        self.assertIn("z = 3", found["quote"])
        self.assertIn("blocks this change", " ".join(card["notes"]))
        self.assertIn("Wrong total", " ".join(card["notes"]))

    def test_anyway_merges_that_commit_once_and_it_is_recorded(self):
        self.blocked()
        card = self.shown()
        self.assertIn("still open", self.slash("merge 7 --confirm " + card["id"]))  # what an older Desktop's button sends
        self.assertEqual(self.merges(), [])
        out = self.slash("merge 7 --anyway " + card["id"])
        self.assertIn("merged PR #7 (squash) over the reviewer's block", out)
        self.assertIn("Wrong total", out)
        self.assertEqual([m.split()[-1] for m in self.merges()], [OID])
        self.assertIn("no longer open", self.slash("merge 7 --anyway " + card["id"]))
        self.assertEqual(len(self.merges()), 1)
        item = pipeline.get("acme/widgets#pr:7")
        self.assertEqual(pipeline.stage_of(item, "owner")["detail"], "merged over the reviewer's block")
        self.assertIn("over the reviewer's block: BLOCKING app.py:2", item["events"][-1]["text"])

    def test_an_ordinary_merge_records_no_block(self):
        self.slash("merge 7 --yes")
        item = pipeline.get("acme/widgets#pr:7")
        self.assertNotIn("block", json.dumps(item))

    def test_not_of_another_commit(self):
        self.blocked()
        card = self.shown()
        self.pr(head=OTHER)
        self.assertIn("its head is now eeeeeee", self.slash("merge 7 --anyway " + card["id"]))
        self.assertEqual(self.merges(), [])

    def test_a_new_review_is_asked_about_again(self):
        self.blocked()
        card = self.shown()
        with mock.patch.object(review, "CLOCK", lambda: time.time() + 60):
            self.reviewed(BLOCK)  # the same words, another review
        self.slash("merge 7 --anyway " + card["id"])
        self.assertEqual(self.merges(), [])
        again = self.card_of()
        self.assertEqual(again["card"]["review"]["state"], "blocked")
        self.assertIn("merged PR #7", self.slash("merge 7 --anyway " + again["id"]))

    def test_a_block_that_lands_after_the_card_is_shown_not_merged(self):
        card = self.shown()
        self.assertEqual(card["card"]["review"]["state"], "none")
        self.blocked()
        self.slash("merge 7 --confirm " + card["id"])
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.card_of()["card"]["review"]["state"], "blocked")

    def test_nor_one_that_lands_while_a_terminal_asks(self):
        answers = ["merge", "cancel"]

        def pick(_choices):
            if len(answers) == 2:
                self.blocked()
            return answers.pop(0)
        self.terminal(pick)
        self.assertIn("cancelled", self.slash("merge 7"))
        self.assertEqual(len(board._CTX.asked), 2)
        self.assertIn("Wrong total", board._CTX.asked[1][0])
        self.assertEqual(self.merges(), [])

    def test_nobody_to_ask_gets_the_command_that_names_commit_and_block(self):
        self.blocked()
        for words in ("", " --yes", " --without-review --head " + OID):
            self.terminal(None)
            out = self.slash("merge 7" + words)
            self.assertEqual(self.merges(), [])
        typed = out.split("To confirm, type:")[1].strip().splitlines()[0]
        self.assertRegex(typed, r"^/foreman merge 7 --over-review r[0-9a-f]{11} --head f{12}$")
        self.assertNotIn("--yes", typed)
        for wrong in (typed.replace("--over-review r", "--over-review r0")[:-1], typed.split(" --head")[0],
                      typed.replace(OID[:12], OTHER[:12]), "/foreman merge 7 --over-review --head " + OID,
                      "/foreman merge 7 --over-review r" + "0" * 11 + " --head " + OID):
            self.slash(wrong[len("/foreman "):])
            self.assertEqual(self.merges(), [], wrong)
        self.assertIn("over the reviewer's block", self.slash(typed[len("/foreman "):]))
        self.assertEqual(len(self.merges()), 1)

    def test_a_block_by_another_reviewer_holds_and_its_pass_does_not_count(self):
        self.blocked()
        other = {"model": {"provider": "p", "default": "another"}}
        with mock.patch.object(review, "hermes_config", return_value=other):
            self.assertEqual(self.shown()["card"]["review"]["state"], "blocked")
            self.slash("merge 7 --cancel " + self.card_of()["id"])
        self.reviewed(answer())
        with mock.patch.object(review, "hermes_config", return_value=other):
            said = self.shown()["card"]["review"]
        self.assertEqual(said["state"], "none")
        self.assertIn("The reviewer you have now has not reviewed this change; an earlier one did", said["line"])

    def test_a_rejection_closes_the_card(self):
        self.blocked()
        self.shown()
        self.slash("reject 7 no")
        self.assertEqual((self.cards(), running._cards), ([], {}))


class OnlyWhoAskedDecides(Owned):
    def test_another_chat_and_another_user_cannot_merge_over_a_block(self):
        rec = {"verdict": "BLOCKED", "head": OID, "time": "t", "findings": BLOCK["findings"]}
        with mock.patch.object(review, "on_file", return_value=rec):
            record = self.card()
            self.assertEqual(record["card"]["review"]["state"], "blocked")
            typed = "merge 7 --anyway " + record["id"]
            self.assertRefused(record["id"], typed)
            self.assertIn("over the reviewer's block", self.say(typed))
        self.assertEqual(len(self.merges()), 1)


class ReviewFirst(NoWait):
    def click(self, action, **more):
        with running.called_by(window=True):
            return act.act(dict({"action": action, "cwd": self.root}, **more), KEYS[0])

    def ended(self, run_id):
        for _ in range(600):
            record = next(r for r in running.records() if r["id"] == run_id)
            if record["state"] != "running":
                return record
            time.sleep(0.05)
        self.fail("the review did not end")

    def test_in_desktop_it_is_a_review_of_its_own(self):
        self.level("merge")
        self.slash("merge 7 --repo acme/widgets")
        card = self.card_of()
        go, asked = threading.Event(), FakeLlm(parsed=answer())
        self.reader(types.SimpleNamespace(complete_structured=lambda **kw: go.wait(30) and asked.complete_structured(**kw)))
        posted = []
        board._CTX.post_message = lambda text: posted.append(text)
        began = time.monotonic()
        run = self.click("review_first", number=7, id=card["id"])["id"]
        self.assertLess(time.monotonic() - began, 5)  # at once: the reviewer has not answered yet
        self.assertEqual(self.cards(), [])
        self.assertEqual(next(r for r in running.records() if r["id"] == run)["state"], "running")
        self.assertEqual(board._merging, set())  # nothing is being merged meanwhile
        with self.assertRaises(act.Refused):
            self.click("review_first", number=7, id=card["id"])  # a second click starts no other
        go.set()
        record = self.ended(run)
        self.assertEqual((record["command"], self.merges()), ("/foreman review 7 --repo acme/widgets", []))
        [shown] = [c for c in panel_api.read_commands(running._dir()) if c["id"] == run]
        self.assertEqual({k: shown["then"][k] for k in ("number", "repo", "head", "blocked")},
                         {"number": 7, "repo": "acme/widgets", "head": OID, "blocked": False})
        for _ in range(100):
            if posted:
                break
            time.sleep(0.02)
        self.assertIn("`/foreman review 7 --repo acme/widgets` finished", posted[0])  # a review says that it ended
        self.reader(Never())
        self.slash("merge 7")
        self.assertEqual(self.card_of()["card"]["review"]["state"], "passed")

    def test_the_card_of_another_pull_request_starts_nothing(self):
        self.slash("merge 7")
        for wrong in ({"number": 8, "id": self.card_of()["id"]}, {"number": 7, "id": "0" * 12}):
            with self.assertRaises(act.Refused):
                self.click("review_first", **wrong)
        self.assertEqual(len(self.cards()), 1)

    def test_in_a_terminal_and_a_chat_it_runs_there_and_the_merge_asks_again(self):
        self.level("merge")
        for platform in ("telegram", "cli"):
            with self.subTest(platform=platform):
                shutil.rmtree(os.path.join(grants.store_dir(), "reviews"), ignore_errors=True)  # nothing answered before
                self.reviewed(exc=RuntimeError("no"), fresh=True)
                llm = FakeLlm(parsed=answer())
                self.reader(llm)
                answers, posted, printed = ["review", "merge"], [], []
                self.terminal(lambda _c: answers.pop(0))
                if platform == "telegram":
                    board._CTX.post_message = lambda text: posted.append((text, len(llm.calls)))
                with mock.patch("builtins.print", lambda text, **_kw: printed.append((text, len(llm.calls)))):
                    out = commands.handle_slash("merge 7", session_key=KEYS[0], platform=platform)
                [(said, calls)] = posted or printed
                self.assertIn("the second model is reviewing PR #7, 3 minutes at most", said)
                self.assertEqual((calls, len(llm.calls)), (0, 1))  # said before it began
                self.assertIn("could not run", board._CTX.asked[0][0])
                self.assertIn("Second-model review of this commit: PASS.", board._CTX.asked[1][0])
                self.assertIn("merged PR #7", out)
                self.assertEqual(len(self.merges()), 1)

    def test_a_diff_asked_for_twice_at_once_is_reviewed_once(self):
        go, began, calls = threading.Event(), threading.Event(), []

        def slow(**kw):
            calls.append(kw)
            began.set()
            go.wait(30)
            return FakeLlm(parsed=answer()).complete_structured(**kw)
        self.reader(types.SimpleNamespace(complete_structured=slow))
        got = []
        work = [threading.Thread(target=lambda: got.append(review.run_review("7", KEYS, None, where=self.root, fresh=True))) for _ in range(2)]
        work[0].start()
        self.assertTrue(began.wait(30))
        [ended], joined = review._asking.values(), threading.Event()
        waits = ended.wait
        ended.wait = lambda *a: (joined.set(), waits(*a))[1]
        work[1].start()
        self.assertTrue(joined.wait(30))  # the second one is waiting for the first, however slow the machine is
        go.set()
        for w in work:
            w.join(30)
        self.assertEqual((len(calls), [r["verdict"] for r in got]), (1, ["PASS", "PASS"]))
        self.assertEqual(review._asking, {})


class UnderWay(NoWait):
    def test_pressing_again_says_what_it_is_doing(self):
        said = {}
        real = board._terminal

        def sending(*args, **kwargs):
            said["again"] = self.slash("merge 7")  # the same words would join the run in progress
            return real(*args, **kwargs)
        with mock.patch.object(board, "_terminal", sending):
            self.slash("merge 7 --yes")
        self.assertIn("already working on the merge of PR #7: sending it to GitHub, for 0 s so far", said["again"])
        self.assertIn("You can leave it", said["again"])
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual((board._merging, board._doing), (set(), {}))

    def test_an_open_question_holds_no_other_merge(self):
        seen = []

        def pick(_choices):
            seen.append(set(board._merging))
            return "cancel"
        self.terminal(pick)
        self.slash("merge 7")
        self.assertEqual((seen, board._merging), ([set()], set()))

    def test_an_answer_that_comes_while_another_one_merges_does_nothing(self):
        def pick(_choices):
            board._merging.add((board._same_place(self.root), 7))
            return "merge"
        self.terminal(pick)
        self.assertIn("this answer merged nothing", self.slash("merge 7"))
        self.assertEqual(self.merges(), [])
        self.assertEqual(len(board._merging), 1)  # the other one's: it is not this one's to end


if __name__ == "__main__":
    unittest.main()
