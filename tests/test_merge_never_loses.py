"""What a merge may not lose: a reviewer's block, a store that cannot be read, what changes while the person answers, and a
git that does not answer. Fakes only: no model, no network."""
import glob
import json
import os
import types
import unittest
from unittest import mock

from test_board import KEYS, FakeCtx
from test_merge_never_waits import BLOCK, NoWait, two_lines_added
from test_merge_two_steps import OTHER, Window
from test_pipeline import answer, finding
from foreman import board, detector, grants, pipeline, read, review
from foreman_hosts import standin

A = {"model": {"provider": "p", "default": "reviewer-a"}}
B = {"model": {"provider": "p", "default": "reviewer-b"}}


class Lost(NoWait):
    def by(self, config, parsed=None, exc=None, number="7"):
        with mock.patch.object(review, "hermes_config", return_value=config):
            llm_model = config["model"]["default"]
            llm = types.SimpleNamespace(complete_structured=lambda **_kw: self.said(llm_model, parsed, exc))
            self.reader(llm)
            return review.review_now(number, KEYS, None, self.root, True)

    def said(self, model, parsed, exc):
        if exc:
            raise exc
        return types.SimpleNamespace(text=json.dumps(parsed), parsed=parsed, provider="p", model=model)

    def shown(self, config=A):
        with mock.patch.object(review, "hermes_config", return_value=config):
            board.bind(Window())
            self.slash("merge 7")
            record = self.card_of()
            self.slash("merge 7 --cancel " + record["id"])
        return record["card"]["review"]


    def text(self, diff, number="7"):
        self.gh.responses[:] = [r for r in self.gh.responses if r[0][:3] != ("pr", "diff", number)]
        self.gh.add(["pr", "diff", number], diff)

    def titles(self, config=A):
        said = self.shown(config)
        return said["state"], [f["title"] for f in said["findings"]]


class ABlockIsNeverLost(Lost):
    def test_a_fresh_review_that_fails_leaves_it(self):
        self.by(A, BLOCK)
        r = self.by(A, exc=RuntimeError("HTTP 500 gone"))
        self.assertEqual(r["verdict"], "COULD NOT RUN")
        self.assertIn("still holds", review.format_review(r))
        said = self.shown()
        self.assertEqual(said["state"], "blocked")
        self.assertIn("the last try could not run", said["line"])
        self.assertEqual(pipeline.review_status(review.load("acme/widgets", "pr", "7"))[0], "fail")

    def test_nor_does_a_failure_replace_a_pass(self):
        self.by(A, answer())
        self.by(A, exc=RuntimeError("HTTP 500 gone"))
        said = self.shown()
        self.assertEqual(said["state"], "passed")
        self.assertIn("the last try could not run", said["line"])

    def test_another_reviewer_that_fails_or_passes_leaves_it(self):
        self.by(A, BLOCK)
        self.by(B, exc=RuntimeError("no quota"))
        self.assertEqual(self.shown(B)["state"], "blocked")
        self.by(B, answer())
        said = self.shown(B)
        self.assertEqual(said["state"], "blocked")
        self.assertIn("Wrong total", said["findings"][0]["title"])
        self.assertIn("reviewer-b", " ".join(said["notes"]))  # both are shown
        self.assertIn("PASS", " ".join(said["notes"]))
        self.assertEqual(self.shown(A)["state"], "blocked")

    def test_the_same_diff_at_a_new_head_leaves_it(self):
        self.by(A, BLOCK)
        self.pr(head=OTHER)
        self.assertEqual(self.shown(B)["state"], "blocked")
        self.assertEqual(self.shown(A)["state"], "blocked")

    def test_only_its_own_reviewer_ends_it(self):
        self.by(A, BLOCK)
        self.by(B, BLOCK)
        self.by(A, answer())
        said = self.shown(A)
        self.assertEqual((said["state"], len(said["findings"])), ("blocked", 1))
        self.by(B, answer())
        self.assertEqual(self.shown(A)["state"], "passed")

    def test_another_model_that_answers_for_it_does_not_end_it(self):
        with mock.patch.object(self, "said", lambda model, parsed, exc, real=self.said: real("reviewer-a", parsed, exc)):
            self.by(A, BLOCK)
        with mock.patch.object(self, "said", lambda model, parsed, exc, real=self.said: real("a-fallback", parsed, exc)):
            self.by(A, answer())
        self.assertEqual(self.shown(A)["state"], "blocked")

    def test_two_blocks_are_both_shown_and_answered_as_one_question(self):
        self.by(A, BLOCK)
        self.by(B, answer([finding("BLOCKING", "app.py", "y = 2\n+z = 3", "Another one", 3)], "BLOCK"))
        self.assertEqual({f["title"] for f in self.shown(A)["findings"]}, {"Wrong total", "Another one"})

    def test_an_answer_on_an_old_card_after_the_review_changed(self):
        with mock.patch.object(review, "hermes_config", return_value=A):
            self.by(A, BLOCK)
            board.bind(Window())
            self.slash("merge 7")
            old = self.card_of()
            self.by(A, exc=RuntimeError("gone"))
            self.assertIn("over the reviewer's block", self.slash("merge 7 --anyway " + old["id"]))
        self.assertIn("over the reviewer's block", pipeline.get("acme/widgets#pr:7")["events"][-1]["text"])

    def test_send_back_and_the_pane_have_it_though_another_reviewer_passed(self):
        self.by(A, BLOCK)
        self.by(B, answer())
        v = board.pr_verdict(self.root, 7)
        self.assertIn("Wrong total", "\n".join(board.review_to_post(v, self.root)))
        self.assertTrue(read._review(v, None, "acme/widgets", self.root)[1])


def local_text():
    """The same change as ``two_lines_added``, as a git with longer ids and another context writes it."""
    return two_lines_added().replace("index 1111111..2222222", "index " + "1" * 40 + ".." + "2" * 40)


class ACommitWrittenAnotherWay(Lost):
    """GitHub's diff, then the local git's: other text, the same commit."""
    def setUp(self):
        super().setUp()
        self.by(A, BLOCK)
        self.text(local_text())

    def test_a_merge_still_has_the_block(self):
        self.level("off")
        self.terminal(None)
        out = self.slash("merge 7 --yes")
        self.assertEqual(self.merges(), [])
        self.assertIn("Wrong total", out)
        self.assertNotIn("exact diff", " ".join(out.split()))
        for config in (A, B):
            self.assertEqual(self.titles(config), ("blocked", ["Wrong total"]))

    def test_what_is_shown_and_posted_has_it(self):
        self.by(B, answer())
        v = board.pr_verdict(self.root, 7)
        self.assertIn("Wrong total", "\n".join(board.review_to_post(v, self.root)))
        self.assertTrue(read._review(v, None, "acme/widgets", self.root)[1])

    def test_the_branch_with_nothing_uncommitted_is_that_commit(self):
        here = {"kind": "branch", "current": True, "head_oid": "f" * 40, "name_branch": "feature", "base": "origin/main"}
        self.assertEqual(len(read._held(here, "acme/widgets", self.root)), 1)
        self.assertEqual(read._held(dict(here, uncommitted_files=1), "acme/widgets", self.root), [])

    def test_another_reviewer_does_not_end_it(self):
        r = self.by(B, answer())
        self.assertIn("still holds: ", review.format_review(r))
        self.assertTrue(review._what_next(r)["blocked"])
        self.assertEqual(self.titles(B), ("blocked", ["Wrong total"]))

    def test_nor_does_a_failure(self):
        r = self.by(A, exc=RuntimeError("gone"))
        self.assertIn("still holds", review.format_review(r))
        self.assertEqual(self.titles(), ("blocked", ["Wrong total"]))
        self.assertEqual(pipeline.review_status(review.load("acme/widgets", "pr", "7"))[0], "fail")

    def test_its_own_reviewer_ends_it_for_both_texts(self):
        self.by(A, answer())
        self.assertEqual(self.titles()[0], "passed")
        self.assertNotIn(self.titles(B)[0], ("blocked", "unread"))
        self.text(two_lines_added())
        self.assertNotIn(self.titles(B)[0], ("blocked", "unread"))
        self.assertNotIn(self.titles()[0], ("blocked", "unread"))

    def test_its_own_reviewers_newer_block_is_the_one_shown(self):
        with mock.patch.object(review, "CLOCK", lambda: review.time.time() + 60):
            self.by(A, answer([finding("BLOCKING", "app.py", "y = 2\n+z = 3", "Another one", 3)], "BLOCK"))
        self.assertEqual(self.titles(), ("blocked", ["Another one"]))
        self.by(A, answer())
        self.text(two_lines_added())
        self.assertNotEqual(self.titles()[0], "blocked")

    def test_the_answers_over_it_go_on_covering_it(self):
        self.text(two_lines_added())
        with mock.patch.object(review, "hermes_config", return_value=A):
            board.bind(Window())
            self.slash("merge 7")
            card = self.card_of()
            named = card["card"]["review"].get("id") or board._review_for_merge(self.root, 7, board.pr_verdict(self.root, 7), KEYS, None)["id"]
            self.text(local_text())
            self.assertIn("over the reviewer's block", self.slash("merge 7 --anyway " + card["id"]))
            self.terminal(None)
            out = self.slash("merge 7 --over-review %s --head %s" % (named, "f" * 40))
            self.assertIn("over the reviewer's block", out)

    def test_another_commit_with_another_text_is_another_change(self):
        self.pr(head=OTHER)
        self.text(local_text())
        self.assertEqual(self.titles()[0], "none")


class OneCommitIntoTwoBases(Lost):
    """One head, a pull request into ``main`` and another into ``release``: two changes, each with its own diff."""
    THERE = two_lines_added().replace("+1,3 @@", "+1,4 @@") + "+w = total - 4\n"

    def setUp(self):
        super().setUp()
        self.level("off")
        self.git("branch", "release")
        self.pr(8, baseRefName="release")
        self.text(self.THERE, "8")
        self.by(A, BLOCK)

    def merge(self):
        self.terminal(None)
        return self.slash("merge 7 --yes")

    def test_a_pass_of_the_other_takes_nothing_back(self):
        self.by(A, answer(), number="8")
        out = self.merge()
        self.assertEqual(self.merges(), [])
        self.assertIn("Wrong total", out)
        self.assertEqual(self.titles(), ("blocked", ["Wrong total"]))

    def test_a_block_of_the_other_hides_nothing(self):
        with mock.patch.object(review, "CLOCK", lambda: review.time.time() + 60):
            self.by(A, answer([finding("BLOCKING", "app.py", "w = total - 4", "Another one", 4)], "BLOCK"), number="8")
        out = self.merge()
        self.assertEqual(self.merges(), [])
        self.assertIn("Wrong total", out)
        self.assertNotIn("Another one", out)
        self.text(local_text())
        self.assertEqual(self.titles(), ("blocked", ["Wrong total"]))

    def test_a_pull_request_that_changes_base_is_another_change_there_and_the_same_when_it_comes_back(self):
        self.pr(baseRefName="release")
        self.text(self.THERE)
        self.assertEqual(self.titles()[0], "none")
        self.by(A, answer())
        self.assertEqual(self.titles()[0], "passed")
        self.pr()
        self.text(local_text())
        self.assertEqual(self.titles(), ("blocked", ["Wrong total"]))


class WhatNamesACommit(Lost):
    def record(self, slug="acme/widgets", kind="pr", head="a" * 40, sha="1" * 64, who="x", block=True, base="main"):
        findings = [{"severity": "BLOCKING", "title": "t"}] if block else []
        return {"schema": review.SCHEMA_VERSION, "slug": slug, "head": head, "diff_sha": sha, "who": who, "findings": findings,
                "target": {"kind": kind, "ref": "7", "base": base}, "time": "2026", "run": slug + kind, "cache_key": "k", "error": None}

    def held(self, **kw):
        asked = self.record(**kw)
        return len(review.blocks_of(asked["diff_sha"], review.commit_of(asked)))

    def test_the_repository_too(self):
        review._settle_block(self.record())
        self.assertEqual(self.held(sha="2" * 64), 1)
        self.assertEqual(self.held(sha="2" * 64, slug="Acme/Widgets", kind="branch"), 1)
        self.assertEqual(self.held(sha="2" * 64, slug="other/widgets"), 0)
        self.assertEqual(self.held(sha="2" * 64, head="b" * 40), 0)

    def test_the_base_by_its_branch_name(self):
        review._settle_block(self.record(base="release/2"))
        for remote in ("origin", "upstream", "work"):
            self.assertEqual(self.held(sha="2" * 64, kind="branch", base=remote + "/release/2"), 1)
        for other in ("2", "main", "origin/release/2"):  # a pull request's base is a branch's whole name
            self.assertEqual(self.held(sha="2" * 64, base=other), 0)
        self.assertEqual(self.held(sha="2" * 64, kind="branch", base="origin/2"), 0)

    def test_with_no_known_base_only_the_diff_tells(self):
        for unknown in (None, ""):
            review._settle_block(self.record(base=unknown))
            self.assertEqual((self.held(sha="2" * 64, base=unknown), self.held(base=unknown)), (0, 1))

    def test_head_does_not_name_uncommitted_work(self):
        review._settle_block(self.record(kind="worktree"))
        self.assertEqual((self.held(sha="2" * 64), self.held()), (0, 1))
        review._settle_block(self.record(sha="3" * 64))
        self.assertEqual(self.held(sha="2" * 64, kind="worktree"), 0)
        review._settle_block(self.record(sha="2" * 64, kind="worktree", block=False))  # its pass takes back nothing of the commit
        self.assertEqual(self.held(sha="2" * 64), 1)

    def test_no_head_matches_nothing(self):
        review._settle_block(self.record(head=None))
        self.assertEqual(self.held(sha="2" * 64, head=None), 0)

    def test_a_pass_in_another_repository_takes_nothing_back(self):
        review._settle_block(self.record())
        review._settle_block(self.record(sha="2" * 64, slug="other/widgets", block=False))
        self.assertEqual(self.held(), 1)


class NotReadIsNotNone(Lost):
    LINE = "Foreman could not read whether a second model reviewed this change"

    def assertUnread(self):
        for level in ("off", "merge"):
            self.level(level)
            self.terminal(None)
            out = " ".join(self.slash("merge 7 --yes").split())
            self.assertIn(self.LINE, out)
            self.assertNotIn("could not run", out)
            self.assertEqual(self.merges(), [])
            self.terminal(None)
            self.slash("merge 7 --without-review --head " + "f" * 12)
            self.assertEqual(len(self.merges()), 1)
            self.terminal("cancel")
            self.slash("merge 7")
            self.assertEqual([c["label"] for c in board._CTX.asked[0][1]], ["Merge without review", "Cancel"])
        said = self.shown()
        self.assertEqual(said["state"], "unread")
        self.assertIn(self.LINE, said["line"])

    def test_the_diff(self):
        with mock.patch.object(board, "pr_diff", side_effect=board.GhError("disk")):
            self.assertUnread()

    def test_a_damaged_record(self):
        with mock.patch.object(review, "hermes_config", return_value=A):
            self.by(A, BLOCK)
            files = glob.glob(os.path.join(grants.store_dir(), "reviews", "**", "*.json"), recursive=True)
            self.assertTrue(files)
            for path in files:
                with open(path, encoding="utf-8") as fh:  # one at a time: the others are fine
                    before = fh.read()
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write('{"half')
                state = self.shown()["state"]
                self.assertIn(state, ("unread", "blocked"), path)  # never none
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(before)
            for path in files:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write('{"half')
            self.assertUnread()

    def test_a_disk_error(self):
        real = open

        def broken(path, *args, **kwargs):
            if "reviews" in str(path) and "r" in (args[0] if args else "r"):
                raise OSError(5, "Input/output error")
            return real(path, *args, **kwargs)
        self.by(A, BLOCK)
        with mock.patch("builtins.open", broken):
            self.assertUnread()

    def test_a_file_that_is_not_there_is_none(self):
        self.assertEqual(self.shown()["state"], "none")

    def test_yes_on_a_card_that_said_none_does_not_cover_it(self):
        board.bind(Window())
        self.slash("merge 7")
        card = self.card_of()
        with mock.patch.object(board, "pr_diff", side_effect=board.GhError("disk")):
            self.slash("merge 7 --confirm " + card["id"])
            self.assertEqual(self.merges(), [])
            again = self.card_of()
            self.assertEqual(again["card"]["review"]["state"], "unread")
            self.slash("merge 7 --confirm " + again["id"])
        self.assertEqual(len(self.merges()), 1)


class WhileThePersonAnswers(Lost):
    def test_an_allow_withdrawn_meanwhile(self):
        granted = [True]
        fingerprint = "a" * 64
        real = board.pr_verdict

        def verdict(root, number, record=True):
            v = real(root, number, record)
            item = {"fingerprint": fingerprint, "id": "aaaaaaaa", "rule": "secret", "location": "app.py:2", "message": "m", "fix": "f", "file": "app.py", "line": 2}
            v["allowed_by_user"], v["marked"] = ([item], []) if granted[0] else ([], [item])
            v["verdict"] = "CLEAN" if granted[0] else "NEEDS YOUR OK"
            return v

        def pick(_choices):
            granted[0] = False
            return "merge"
        with mock.patch.object(board, "pr_verdict", verdict), \
                mock.patch.object(grants, "is_granted", lambda fp, root=None, *a: granted[0] if fp == fingerprint else False):
            self.terminal(pick)
            self.assertIn("NEEDS YOUR OK", self.slash("merge 7"))
        self.assertEqual(self.merges(), [])

    def test_the_review_is_read_last_whoever_confirms(self):
        real = board._now

        def lands(root, number, on_repo, fields):
            if "baseRefName" in fields and not self.cache:
                self.cache.append(self.by(A, BLOCK))
            return real(root, number, on_repo, fields)
        for how in ("terminal", "card", "yes"):
            with self.subTest(how=how), mock.patch.object(board, "_now", lands), mock.patch.object(review, "hermes_config", return_value=A):
                self.cache = []
                for path in glob.glob(os.path.join(grants.store_dir(), "reviews", "**", "*.json"), recursive=True):
                    os.unlink(path)
                if how == "card":
                    board.bind(Window())
                    self.slash("merge 7")
                    self.slash("merge 7 --confirm " + self.card_of()["id"])
                    self.assertEqual(self.card_of()["card"]["review"]["state"], "blocked")
                else:
                    answers = ["merge", "cancel"] if how == "terminal" else ["cancel"]
                    self.terminal(lambda _c: answers.pop(0))
                    self.slash("merge 7" + (" --yes" if how == "yes" else ""))
                    self.assertIn("Wrong total", board._CTX.asked[-1][0])
                self.assertEqual(self.merges(), [])

    def test_another_merge_that_took_the_turn_keeps_it(self):
        self.by(A, BLOCK)
        mark = (board._same_place(self.root), 7)
        asked = []

        def pick(_choices):
            asked.append(1)
            if len(asked) == 1:
                self.by(A, BLOCK)  # another review: it asks again
                return "anyway"
            board._merging.add(mark)  # while the second question is open, another chat's merge begins
            return "cancel"
        with mock.patch.object(review, "hermes_config", return_value=A):
            self.terminal(pick)
            self.slash("merge 7")
        self.assertEqual((len(asked), board._merging), (2, {mark}))


class OfEachBlock(Lost):
    def test_two_reviews_with_the_same_words_are_two_questions(self):
        class Host:
            label, name = "pi", "pi"

            def attended(self):
                return True
        ids = []
        for _ in range(2):
            self.by(A, BLOCK)
            with mock.patch.object(review, "hermes_config", return_value=A):
                ctx = standin._Context(Host(), self.root, None)
                board.bind(ctx)
                with mock.patch.object(standin.core, "reword", lambda host, text: text), self.assertRaises(standin.core.Asking) as raised:
                    board.cmd_merge("7", KEYS, None)
                ids.append((raised.exception.question["id"], raised.exception.question["question"]))
        self.assertEqual(ids[0][1], ids[1][1])
        self.assertNotEqual(ids[0][0], ids[1][0])

    def test_the_id_names_the_repository_too(self):
        rec = [{"run": "1", "time": "t", "cache_key": "k"}]
        self.assertNotEqual(board._block_id("a/b", "f" * 40, rec), board._block_id("a/c", "f" * 40, rec))
        self.assertNotEqual(board._block_id("a/b", "f" * 40, rec), board._block_id("a/b", "e" * 40, rec))


class EveryFindingIsShown(Lost):
    def many(self, count):
        self.by(A, answer([finding("BLOCKING", "app.py", "y = 2\n+z = 3", "Problem %d " % n + "x" * 60, 2) for n in range(count)], "BLOCK"))

    def ask(self, platform):
        from foreman import commands
        with mock.patch.object(review, "hermes_config", return_value=A):
            self.terminal("cancel")
            return commands.handle_slash("merge 7", session_key=KEYS[0], platform=platform)

    def test_what_fits_is_asked_whole(self):
        self.many(3)
        self.ask("cli")
        question = board._CTX.asked[0][0]
        for n in range(3):
            self.assertIn("Problem %d %s" % (n, "x" * 60), " ".join(question.split()))

    def test_what_does_not_fit_is_not_offered_there(self):
        self.many(14)
        for platform in ("telegram", "cli"):
            out = self.ask(platform)
            self.assertEqual(board._CTX.asked, [])  # no "Merge anyway" over what was not shown
            self.assertIn("/foreman review 7", out)
            self.assertRegex(out, r"--over-review r[0-9a-f]{11} --head f{12}")
            for n in range(14):
                self.assertIn("Problem %d %s" % (n, "x" * 60), " ".join(out.split()))
        self.assertEqual(self.merges(), [])

    def test_desktop_shows_them_all_or_does_not_offer_it(self):
        self.many(14)
        said = self.shown()
        self.assertEqual((len(said["findings"]), said["all"]), (14, True))
        with mock.patch.object(board, "MOST_ON_A_CARD", 10):
            said = self.shown()
        self.assertFalse(said["all"])


class GitThatDoesNotAnswer(NoWait):
    def test_before_the_repository_is_known(self):
        slow = detector.GitTimeout("`git rev-parse` timed out")
        with mock.patch.object(detector, "find_repo", side_effect=slow):
            out = " ".join(board.cmd_merge("7", KEYS, "local").split())
        self.assertIn("Foreman merged nothing: `git rev-parse` timed out", out)
        self.assertIn("`/foreman merge 7`", out)

    def test_nor_while_it_merges(self):
        with mock.patch.object(board, "pr_verdict", side_effect=detector.GitTimeout("`git log` timed out")):
            out = " ".join(board.cmd_merge("7", KEYS, "local").split())
        self.assertIn("Foreman merged nothing: `git log` timed out", out)
        self.assertEqual(board._merging, set())

    def test_no_answer_is_not_no_remote(self):
        def git(repo, *args, **_kw):
            raise repo._timeout("`git remote` timed out")
        with mock.patch.object(detector.Repo, "git", git):
            self.assertIn("timed out", board._local_has_github(self.root))


if __name__ == "__main__":
    unittest.main()
