"""What a person decides without typing it, and saying no: rejecting from a form held to one commit, allowing or not a
marked finding in its own repository, the question in place, and the merge question on the phone."""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import test_act
from test_board import KEYS, OID, SKIP, BoardCase, FakeCtx, clean_diff, diff_adding_skip
from test_merge_two_steps import OTHER
from test_pipeline import FinishBase
from test_read import ReadCase
from foreman import act, board, commands, detector, gate, grants, pipeline, review, running

MARK = "  # " + detector.MARKER + " flaky"
NOTE = "**Please** fix --close it, @everyone\r\n\r\n- `--repo evil/x`\n- #12 --yes"
CLEANED = NOTE.replace("\r\n", "\n")
HEADING = "\n\n#### Note from the reviewer\n\n"


class ActCase(test_act.Actions):
    """``test_act``'s clicks, without running its tests a second time."""


for _name in [n for n in dir(test_act.Actions) if n.startswith("test_")]:
    setattr(ActCase, _name, None)


class Reject(ActCase):
    def blocked(self, head=OID):
        self.pr(head=head)
        self.gh.responses[:] = [r for r in self.gh.responses if r[0] != ("pr", "diff", "7")]
        self.gh.add(["pr", "diff", "7"], diff_adding_skip())

    def shown(self):
        v = board.pr_verdict(self.root, 7, record=False)
        return board.digest_of(board.reject_parts(v, board.review_to_post(v, self.root)), v)

    def form(self, **more):
        if "digest" not in more:
            more["digest"] = self.shown()
        return self.click("reject", **dict({"number": 7, "repo": "acme/widgets", "head": OID}, **more))[1]["text"]

    def test_a_comment_that_is_not_the_one_shown_is_not_posted(self):
        self.blocked()
        shown = self.shown()
        with mock.patch.object(board, "saved_review", return_value=["HIGH app.py:2 not seen"]):
            self.assertIn("its reasons are not the ones you saw", self.form(note="no", close=True, digest=shown))
        self.gh.responses[:] = [r for r in self.gh.responses if r[0] != ("pr", "diff", "7")]
        self.assertIn("its reasons are not the ones you saw", self.form(note="no", close=True, digest=shown))
        self.assertEqual(self.merges(), [])

    def test_the_note_is_only_a_note(self):
        self.blocked()
        out = self.form(note=NOTE)
        self.assertTrue(out.startswith("Foreman: posted this comment on PR #7 (acme/widgets):"), out)
        [ran] = self.merges()  # not closed, whatever the note says
        self.assertTrue(ran.startswith("gh pr comment 7 --repo github.com/acme/widgets --body-file "))
        self.assertIn(HEADING + CLEANED + "\n\n<sub>", board._CTX.bodies[0])
        self.assertEqual(pipeline.items_for("acme/widgets", self.root)[0]["stage"], "rejected")

    def test_the_same_comment_as_the_typed_command(self):
        self.blocked()
        self.form(note="fix it")
        self.slash("reject 7 fix it")
        self.assertEqual(board._CTX.bodies[0], board._CTX.bodies[1])

    def test_close_is_confirmed_by_the_form(self):
        self.blocked()
        self.assertIn("closed PR #7", self.form(close=True))
        self.assertEqual(self.merges()[1:], ["gh pr close 7 --repo github.com/acme/widgets"])
        self.assertEqual(board._CTX.asked, [])

    def test_only_true_closes(self):
        self.blocked()
        self.form(close="true")
        self.assertEqual(len(self.merges()), 1)

    def test_a_push_between_the_form_and_the_click_posts_nothing(self):
        self.blocked(head=OTHER)
        out = self.form(note="no", close=True)
        self.assertIn("posted nothing on PR #7: its head is now eeeeeee, not the fffffff you saw", out)
        self.assertEqual(self.merges(), [])

    def test_nor_does_a_push_while_the_verdict_is_worked_out(self):
        self.blocked()
        real = board.pr_verdict

        def slow(*args, **kwargs):
            v = real(*args, **kwargs)
            self.blocked(head=OTHER)
            return v
        with mock.patch.object(board, "pr_verdict", slow):
            self.assertIn("its head is now eeeeeee", self.form(note="no"))
        self.assertEqual(self.merges(), [])

    def test_a_head_that_cannot_be_read_posts_nothing(self):
        self.gh.responses[:] = [r for r in self.gh.responses if r[0] != ("pr", "view", "7")]
        self.assertIn("could not check that its head is still fffffff", self.form(note="no"))
        self.assertEqual(self.merges(), [])

    def test_a_clean_one_needs_a_note(self):
        self.assertIn("found no blockers in PR #7. To reject it, say why", self.form())
        self.assertIn("say why", self.form(note=" \n "))
        self.assertEqual(self.merges(), [])
        self.form(note="wrong approach")
        self.assertEqual(len(self.merges()), 1)

    def failing_close(self, result):
        self.blocked()
        ctx, real = board._CTX, board._CTX.dispatch_tool

        def dispatch(name, args, **kwargs):
            out = real(name, args, **kwargs)
            return json.dumps(result) if "pr close" in args["command"] else out
        ctx.dispatch_tool = dispatch

    def test_a_close_that_fails_after_the_comment_says_both(self):
        self.failing_close({"output": "GraphQL: no", "exit_code": 1})
        out = self.form(note="no", close=True)
        self.assertTrue(out.startswith("Foreman: posted this comment on PR #7 (acme/widgets), but did not close it:"), out)
        self.assertIn("`gh pr close 7 --repo github.com/acme/widgets` failed; the comment above was posted and the pull request was not closed.", out)
        self.assertNotIn("nothing was changed", out)
        item = pipeline.items_for("acme/widgets", self.root)[0]
        self.assertNotIn("Rejected and closed", [e["text"] for e in item["events"]][-1])

    def test_a_close_that_timed_out_is_not_known(self):
        self.failing_close({"output": "", "exit_code": 124, "error": "timed out"})
        self.assertIn("but it is not known whether it was closed", self.form(note="no", close=True).splitlines()[0])

    def test_what_is_not_a_form(self):
        for bad in ({"head": None}, {"head": OID[:12]}, {"head": OID.upper()}, {"head": OID + "\n"}, {"number": "7"},
                    {"note": 3}, {"note": "x" * 4001}, {"repo": "acme/widgets --close"}, {"digest": None}, {"digest": "0" * 63}):
            with self.subTest(bad=bad):
                self.refused("reject", **dict({"number": 7, "head": OID, "digest": "0" * 64}, **bad))
        self.assertEqual(self.merges(), [])

    def test_control_characters_and_half_an_emoji_do_not_stop_it(self):
        self.form(note="a\x1b[2Jb\u202ec\ud83d\nd")
        self.assertIn(HEADING + "a [2Jbc?\nd\n\n<sub>", board._CTX.bodies[0])

    def test_without_a_repository_nothing_is_posted_or_asked(self):
        board._save_store({"pins": {}, "recent": [self.root]})
        _got, record = self.click("reject", number=7, head=OID, digest="0" * 64, note="no", cwd=None)
        self.assertEqual((record["state"], self.merges()), ("done", []))


class Preview(ReadCase):
    def test_it_is_what_the_command_posts(self):
        self.one(diff=diff_adding_skip().replace("test_x.py", "test_@me.py"))
        self.review(findings=[{"severity": "HIGH", "file": "app.py", "line": 2, "title": "ask @someone", "why": "w", "fix": "f"}])
        got = self.ask("rejection", number=7, repo="acme/widgets")
        self.assertEqual({k: got[k] for k in ("number", "title", "head", "state", "verdict", "needs_note", "problem")},
                         {"number": 7, "title": "Change things", "head": OID, "state": "OPEN", "verdict": "BLOCKED",
                          "needs_note": False, "problem": None})
        self.assertIn("@\u200bsomeone", got["before"])
        self.assertNotIn("@me", got["before"])
        self.assertEqual(got["digest"], board.digest_of((got["before"], got["note_heading"], got["after"]), board.pr_verdict(self.root, 7, record=False)))
        for typed, body in (("reject 7", got["before"] + got["after"]),
                            ("reject 7 fix it", got["before"] + got["note_heading"] + "fix it" + got["after"])):
            board.bind(FakeCtx())
            commands.handle_slash(typed, session_key=KEYS[0])
            self.assertEqual(board._CTX.bodies, [body])

    def test_a_clean_one_needs_a_note(self):
        self.one()
        got = self.ask("rejection", number=7)
        self.assertEqual((got["verdict"], got["needs_note"]), ("CLEAN", True))

    def test_so_does_one_without_a_verdict(self):
        self.github()
        self.gh.add(["pr", "view", "7"], dict(self.view(), title="t"))
        self.gh.add(["pr", "diff", "7"], "", rc=1, err="boom")
        got = self.ask("rejection", number=7)
        self.assertEqual((got["verdict"], got["needs_note"], got["head"]), (None, True, OID))

    def view(self):
        from test_board import pr_view
        return pr_view(7)

    def test_one_that_cannot_be_read_has_no_form(self):
        self.github()
        self.assertIn("cannot read PR #7", self.ask("rejection", number=7)["problem"])

    def test_it_writes_nothing(self):
        self.one(diff=diff_adding_skip().replace(SKIP, SKIP + MARK))
        self.review()
        before = self.stored()
        self.assertEqual(self.ask("rejection", number=7)["verdict"], "NEEDS YOUR OK")
        self.assertEqual((self.stored(), board._CTX.dispatched, grants.pending()), (before, [], []))

    def test_what_is_not_a_question(self):
        for params in ({}, {"number": "7"}, {"number": 7, "repo": ""}, {"branch": "main"}):
            self.assertIn("refused", self.ask("rejection", **params))


class Marked(BoardCase):
    """A marked finding staged in the repository, and the agent's commit of it."""

    def setUp(self):
        super().setUp()
        self.mark()

    def mark(self, reason=MARK, root=None):
        path = os.path.join(root or self.root, "tests", "test_x.py")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("import pytest\n" + SKIP + reason + "\ndef test_x(): assert True\n")
        self.git("add", "-A", cwd=root or self.root)

    def commits(self, root=None):
        got = gate.on_pre_tool_call(tool_name="terminal", args={"command": "git commit -m x", "workdir": root or self.root},
                                    task_id="t1")
        return got and got["message"]

    def slash(self, text):
        return commands.handle_slash(text, session_key=KEYS[0])

    def waiting(self):
        return [e["id"] for e in grants.pending()]

    def second(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.git("init", "-q", cwd=other)
        self.mark(root=other)
        self.commits(other)
        return other


class AFindingWithoutAnId(ReadCase):
    """The pane shows a marked finding of an open change before anything recorded it as waiting: ``verdict`` records it."""

    def only(self, **change):
        [reason] = self.ask("change", **change)["reasons"]
        self.assertTrue(reason["marked"])
        return reason["id"]

    def checked(self, **change):
        self.assertIsNone(self.only(**change))
        self.assertIsNone(self.only(fresh=True, **change))  # reading never records it
        got = act.rpc(dict(change, action="verdict", cwd=self.root), session_id=test_act.SID)
        job = next(j for j in running._jobs.values() if j.record["id"] == got["id"])
        self.assertTrue(job.done.wait(30))
        [entry] = grants.pending()
        self.assertEqual(self.only(**change), entry["id"])  # at once: the record makes the older answer stale
        done = act.rpc({"action": "deny", "id": entry["id"], "path": entry["repo"]}, session_id=test_act.SID)
        self.assertTrue(next(j for j in running._jobs.values() if j.record["id"] == done["id"]).done.wait(30))
        self.assertEqual(self.ask("change", **change)["verdict"], "BLOCKED")

    def test_a_pull_request(self):
        self.one(diff=diff_adding_skip().replace(SKIP, SKIP + MARK))
        self.checked(number=7, repo="acme/widgets")

    def test_the_chats_branch_with_uncommitted_changes(self):
        self.marked()
        self.checked()

    def test_another_branch(self):
        self.git("checkout", "-q", "-b", "feature")
        self.marked()
        self.commit("mark it")
        self.git("checkout", "-q", "main")
        self.checked(branch="feature")


class SayingNo(Marked):
    def test_no_then_another_line_then_yes_after_all(self):
        self.assertIn("run `/foreman allow <id>`", self.commits())
        [short] = self.waiting()
        said = self.slash("allow --deny " + short)
        self.assertIn("you did not allow " + short, said)
        self.assertIn("`/foreman allow %s` allows it if you change your mind" % short, said)
        for _again in range(2):  # still blocked, not asked about again, and told why
            message = self.commits()
            self.assertIn("the user did not allow its `%s` mark, id %s: it has to be fixed" % (detector.MARKER, short), message)
            self.assertIn("Fix: ", message)
            self.assertNotIn("/foreman allow", message)
            self.assertEqual(self.waiting(), [])
        self.assertIn("Foreman: BLOCKED", self.slash("status"))  # nothing waits: it is a blocker in every view
        self.assertEqual(self.waiting(), [])
        self.mark(MARK + " still")  # another line is another question
        self.assertIn("run `/foreman allow <id>`", self.commits())
        [other] = self.waiting()
        self.assertNotEqual(other, short)
        self.mark()
        self.assertIn("allowed " + short, self.slash("allow " + short))
        self.assertIsNone(self.commits())

    def test_a_no_takes_back_a_yes(self):
        self.commits()
        [short] = self.waiting()
        self.slash("allow " + short)
        self.assertIsNone(self.commits())
        self.assertIn("did not allow", self.slash("allow %s --deny" % short))
        self.assertIn("the user did not allow", self.commits())

    def test_twice(self):
        self.commits()
        [short] = self.waiting()
        for words in ("allow --deny " + short, "allow " + short):
            self.slash(words)
            before = grants._load()
            self.assertIn("No pending finding", self.slash(words))
            self.assertEqual(grants._load(), before)

    def test_an_option_it_does_not_know_never_allows(self):
        self.commits()
        [short] = self.waiting()
        for words in ("allow %s deny" % short, "allow no " + short, "allow %s --deny please" % short, "allow %s --den" % short,"allow --no " + short, "allow %s -deny" % short):
            self.assertIn("Nothing was changed", self.slash(words))
        self.assertEqual(self.waiting(), [short])
        self.assertIn("at least 4 characters", self.slash("allow --deny"))
        self.assertIn("did not allow", self.slash("allow %s \u2014deny" % short))  # a phone's keyboard

    def test_every_verdict_calls_it_a_blocker(self):
        self.git("checkout", "-q", "-b", "feature")
        self.git("commit", "-q", "-m", "mark it")
        self.git("checkout", "-q", "main")
        verdicts = (lambda: board.branch_verdict(self.root, "feature")["verdict"],
                    lambda: review.local_target(self.root, "feature", (), None).det_verdict,
                    lambda: next(l for l in board.local_branches(self.root, time.monotonic() + 60) if "feature" in l))
        for verdict in verdicts:
            self.assertIn("NEEDS YOUR OK", verdict())
        grants.deny(grants.pending()[0]["key"])
        for verdict in verdicts:
            self.assertIn("BLOCKED", verdict())
        self.assertEqual(self.waiting(), [])


class AtTheEndOfATurn(FinishBase):
    def test_a_denied_finding_is_sent_back(self):
        self.path = self.write("tests/test_calc.py", "from app.calc import add\n\n\n" + SKIP + MARK +
                               "\ndef test_add():\n    assert add(2, 2) == 4\n")
        self.assertIsNone(self.verify(0))  # it waits for the person
        grants.deny(grants.pending()[0]["key"])
        got = self.verify(0)
        self.assertEqual(got["action"], "continue")
        self.assertIn("the user did not allow", got["message"])
        self.assertNotIn("foreman_review", got["message"])  # never on to the review as if it were clean


class Store(Marked):
    def write_store(self, **sections):
        with open(grants.store_path(), "w", encoding="utf-8") as fh:
            json.dump(sections, fh)

    def test_an_older_store_has_no_denials(self):
        self.commits()
        data = grants._load()
        self.write_store(pending=data["pending"], granted={})
        self.assertIn("run `/foreman allow <id>`", self.commits())
        self.assertIn("did not allow", self.slash("allow --deny " + self.waiting()[0]))

    def test_a_damaged_one_grants_nothing(self):
        self.commits()
        [key] = grants._load()["pending"]
        for denied in ([], "x", {key: 3}, {key: {"denied_at": "soon", "expires": 9e12}}, {key: {}}):
            with self.subTest(denied=denied):
                self.write_store(pending={}, granted={}, denied=denied)
                self.assertIsNotNone(self.commits())
                self.assertFalse(grants.is_granted(key.partition(":")[0], self.root))
                self.slash("allow")

    def test_a_scan_that_began_before_the_no_does_not_ask_again(self):
        self.commits()
        [key] = grants._load()["pending"]
        grants.deny(key)
        grants.record_pending([detector.Finding("test-skipped", "tests/test_x.py", 2, "m", "f", allowed=True,
                                                fingerprint=key.partition(":")[0])], self.root)
        self.assertEqual(self.waiting(), [])

    def test_another_process_does_not_undo_the_no(self):
        self.commits()
        [key] = grants._load()["pending"]
        grants.grant(key)
        # The other process has read the store, with the yes in it, and is about to write it back.
        other = subprocess.Popen([sys.executable, "-c", """if True:
            import sys, time
            sys.path[:0] = sys.argv[1:2]
            from foreman import detector, grants
            grants.STORE_DIR_OVERRIDE = sys.argv[2]
            save = grants._save
            def slow(data):
                print("read", flush=True)
                time.sleep(0.5)
                save(data)
            grants._save = slow
            grants.record_pending([detector.Finding("r", "f", 1, "m", "f", allowed=True, fingerprint="e" * 64)], sys.argv[3])
            """, os.path.dirname(os.path.dirname(grants.__file__)), grants.store_dir(), self.root], stdout=subprocess.PIPE, text=True)
        with other:
            self.assertEqual(other.stdout.readline().strip(), "read")
            self.assertTrue(grants.deny(key)[0])
        data = grants._load()
        self.assertEqual((other.returncode, key in data["denied"], key in data["granted"], len(data["pending"])), (0, True, False, 1))
        self.assertIsNotNone(self.commits())

    def test_git_is_not_waited_for_with_the_lock_held(self):
        held = []
        with mock.patch.dict(grants._TAGS, clear=True), mock.patch.object(
                detector.Repo, "try_git", side_effect=lambda *_a, **_k: held.append(grants._lock.locked())):
            grants.record_pending([detector.Finding("r", "f", 1, "m", "f", allowed=True, fingerprint="e" * 64)], self.root)
            grants._TAGS.clear()
            grants.deny("e" * 64, self.root)
        self.assertTrue(held)
        self.assertNotIn(True, held)

    def test_a_lock_that_does_not_come_loses_no_answer(self):
        self.commits()
        [key] = grants._load()["pending"]
        with mock.patch.object(grants, "_try_lock", return_value=False), mock.patch.object(grants, "LOCK_SECONDS", 0.05):
            self.assertTrue(grants.deny(key)[0])
        with mock.patch.object(grants, "_try_lock", side_effect=OSError("no locks here")):
            self.assertTrue(grants.grant(key)[0])

    def test_the_newest_denials_are_kept(self):
        self.commits()
        [key] = grants._load()["pending"]
        old = {"%064x:tag" % n: {"denied_at": n} for n in range(grants.MAX_DENIED + 5)}
        self.write_store(pending=grants._load()["pending"], granted={}, denied=old)
        grants.deny(key)
        denied = grants._load()["denied"]
        self.assertLessEqual(len(denied), grants.MAX_DENIED + 1)
        self.assertEqual((key in denied, "%064x:tag" % 0 in denied), (True, False))


class Clicks(ActCase):
    commits, mark, second, waiting = Marked.commits, Marked.mark, Marked.second, Marked.waiting

    def setUp(self):
        super().setUp()
        self.mark()
        self.commits()

    def test_one_repository_of_two_with_the_same_finding(self):
        [short] = self.waiting()
        other = self.second()
        self.assertEqual(len(set(self.waiting())), 2)
        # the id of the card, drawn before the second one waited: its path says which
        self.assertIn("allowed", self.click("allow", id=short, path=other)[1]["text"])
        self.assertIsNone(self.commits(other))
        self.assertIsNotNone(self.commits())
        [left] = self.waiting()
        wrong = self.click("deny", id=left, path=other)[1]["text"]
        self.assertIn("No pending finding", wrong)
        self.assertIn("did not allow", self.click("deny", id=left, path=self.root)[1]["text"])
        self.assertIsNone(self.commits(other))
        self.assertIn("the user did not allow", self.commits())

    def test_twice(self):
        [short] = self.waiting()
        self.assertIn("allowed", self.click("allow", id=short, path=self.root)[1]["text"])
        self.assertIn("No pending finding", self.click("allow", id=short, path=self.root)[1]["text"])
        self.assertIn("did not allow", self.click("deny", id=short, path=self.root)[1]["text"])
        self.assertIn("No pending finding", self.click("deny", id=short, path=self.root)[1]["text"])

    def test_clicks_about_different_things_are_different_runs(self):
        [short] = self.waiting()
        go, seen = threading.Event(), []

        def slow(*args, **_kwargs):
            seen.append(args)
            go.wait(30)
            return "done"
        clicks = [("allow", {"id": short, "path": self.root}), ("allow", {"id": short, "path": self.tmp}),
                  ("reject", {"number": 7, "head": OID, "digest": "0" * 64, "note": "one"}),
                  ("reject", {"number": 7, "head": OID, "digest": "0" * 64, "note": "two"})]
        with mock.patch.object(commands, "decide", slow), mock.patch.object(board, "reject", slow):
            ids = [act.rpc(dict(params, action=action, cwd=self.root), session_id=test_act.SID)["id"]
                   for action, params in clicks + clicks]
            jobs = list(running._jobs.values())
            go.set()
            self.assertTrue(all(job.done.wait(30) for job in jobs))
        self.assertEqual((len(set(ids)), len(seen)), (4, 4))  # and each one clicked twice is one

    def test_what_names_no_finding(self):
        [short] = self.waiting()
        for bad in ({"id": short}, {"path": self.root}, {"id": "--deny", "path": self.root}, {"id": short[:4], "path": self.root},
                    {"id": short + " x", "path": self.root}, {"id": short, "path": "repo"}, {"id": short, "path": ""},
                    {"id": short, "path": self.root + "\n"}):
            for action in ("allow", "deny"):
                self.refused(action, **bad)
        self.assertEqual(self.waiting(), [short])


class AskedInPlace(Marked):
    def ask(self, choice, **ctx):
        board.bind(FakeCtx(choice=choice, **ctx))
        return self.slash("allow")

    def test_yes_no_and_not_now(self):
        self.commits()
        [short] = self.waiting()
        plain = self.ask(None, can_ask=False)
        self.assertIn(short, plain)
        for choice in ("later", None):
            self.assertEqual(self.ask(choice), plain)
            self.assertEqual(self.waiting(), [short])
        [(question, choices)] = board._CTX.asked
        self.assertEqual([c["label"] for c in choices], ["Allow it", "Do not allow", "Not now"])
        for words in ("\n  | " + SKIP.strip().splitlines()[0].strip(),"[test-skipped] tests/test_x.py:2", "test skipped or isolated", "in repo", commands._covers("test-skipped")):
            self.assertIn(words, question)
        self.assertIn("did not allow " + short, self.ask("deny"))
        self.assertIn("the user did not allow", self.commits())
        self.slash("allow " + short)
        self.assertIsNone(self.commits())
        self.assertIn("nothing is waiting", self.ask("allow"))
        self.assertEqual(board._CTX.asked, [])

    def test_the_oldest_of_two_that_look_alike(self):
        self.commits()
        other = self.second()
        data = grants._load()
        for key, entry in data["pending"].items():
            entry["created"] -= 600 if key.endswith(grants.repo_tag(other)) else 0
        grants._save(data)
        out = self.ask("allow")
        [(question, _choices)] = board._CTX.asked
        self.assertIn("2 findings wait for you. The oldest still there:", question)
        self.assertIn("in other. Allow it", question)
        self.assertIn("waiting for you", out)  # what is left
        self.assertIsNone(self.commits(other))
        self.assertIsNotNone(self.commits())

    def test_a_mark_that_was_reworded_is_not_the_one_asked_about(self):
        self.commits()
        data = grants._load()
        for entry in data["pending"].values():
            entry["created"] -= 600
        grants._save(data)
        self.mark(MARK + " again")
        self.commits()
        self.ask("allow")
        self.assertIn(MARK + " again", board._CTX.asked[0][0])
        self.assertIsNone(self.commits())  # the yes was for the line that is there
        self.ask("later")
        self.assertIn("Its line cannot be shown", board._CTX.asked[0][0])

    def test_a_desktop_window_only_lists(self):
        class Window(FakeCtx):
            def session_viewers(self):
                return [{"kind": "desktop"}]
        self.commits()
        board.bind(Window(choice="allow"))
        out = commands.handle_slash("allow", session_key=KEYS[0], platform="local")
        self.assertIn(self.waiting()[0], out)
        self.assertEqual(board._CTX.asked, [])


class OnThePhone(BoardCase):
    def question(self, *kinds, checks=(), text="merge 7"):
        class Seen(FakeCtx):
            def session_viewers(self):
                return [{"kind": k} for k in kinds]
        if not self.gh.responses:
            self.github()
        self.gh.responses[1:] = []
        from test_board import pr_view
        self.gh.add(["pr", "view", "7"], dict(pr_view(7, closes=(3,)), statusCheckRollup=list(checks)))
        self.gh.add(["pr", "diff", "7"], clean_diff())
        self.gh.add(["api", "repos/acme/widgets/rules/branches/main"], [])
        board.bind(Seen(choice="merge"))
        out = commands.handle_slash(text, session_key=KEYS[0], platform="local")
        return board._CTX.asked[0][0] if board._CTX.asked else out

    PASSING = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}
    FAILING = dict(PASSING, conclusion="FAILURE")

    def test_the_short_question_and_the_same_merge(self):
        self.assertEqual(self.question("mobile", checks=[self.PASSING]),
                         "Merge PR #7 of acme/widgets (fffffff, squash) into main?\nChange things\n"
                         "No second model has reviewed this change.\nCloses: #3\nIts branch on GitHub is deleted (a fork's stays).")
        self.assertEqual([a["command"] for _n, a in board._CTX.dispatched],
                         ["gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch --match-head-commit " + OID])
        self.assertTrue(self.question("mobile", checks=[self.FAILING]).startswith("WARNING: CI failing (1 of 1)."))

    def test_the_long_one_everywhere_else(self):
        for kinds in (("tui",), ()):
            question = self.question(*kinds, checks=[self.PASSING])
            self.assertTrue(question.endswith("\nCloses: #3 · CI passing\nWill run: gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch "
                                              "(pinned to fffffff)\nChoose Merge PR #7 to merge, or Cancel."), question)
        with mock.patch("foreman.running.SLOW_GRACE_SECONDS", 60):  # a card, also when a phone shows the chat too
            self.assertIn("Will run: gh pr merge 7 --repo", self.question("mobile", "desktop"))


if __name__ == "__main__":
    unittest.main()
