"""The panel pi and OpenCode share (``adapters/shared/panel.ts``): what is on it, what each key does, and what it does
not do when answers cross. Driven by node or bun with a stand-in for the harness (``tests/shared_panel.mjs``), against
the real Python side with the board's fake gh and a fake reviewer (no network, no model), or against answers the
scenario gives. How each harness draws it was seen in its own terminal (``adapters/pi/README.md``,
``adapters/opencode/README.md``)."""
import io
import json
import os
import re
import subprocess
import sys
import unittest

import test_hosts_opencode as base
import test_hosts_opencode_tui as tui
from tests_support import ROOT

from foreman_hosts import opencode, pi

HOOK = tui.FAKE_HOOK.replace('gh.add(["pr", "view", "7"]', 'gh.add(["pr", "list"], [tb.pr_item(7, "Change things", "feature", (3,))])\n'
                             'gh.add(["issue", "list"], [])\ngh.add(["pr", "view", "7"]')


@unittest.skipUnless(base.RUNTIME, "needs bun, or node 22.6 or newer, to run the panel's TypeScript")
class SharedPanel(tui.Writes):
    # the inherited tests are the TUI's own
    test_merge_asks_and_only_the_pick_starts_the_merge_of_the_commit_reviewed = None
    test_reject_close_asks_first_and_a_closed_dialog_posts_nothing = None

    def panel(self, scenario, real=True, **env):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home, exist_ok=True)
        extra = [self.hook(HOOK, tests=tui.TESTS, log=self.log), sys.executable] if real else []
        r = subprocess.run(base.RUNTIME + [os.path.join(tui.TESTS, "shared_panel.mjs"), os.path.realpath(self.root), scenario, *extra],
                           capture_output=True, env=dict(os.environ, HOME=home, USERPROFILE=home, **env), timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        out = json.loads(r.stdout.decode())
        self.assertTrue(out["attended"])
        return out

    def test_the_inbox_counts_past_the_cut_and_only_an_open_panel_looks(self):
        out = self.panel("inbox", real=False)
        self.assertEqual((out["baseline"], out["increase"]), (0, 1))
        self.assertEqual([(r["what"], r.get("look")) for r in out["local"]], [("waiting", None)])
        self.assertEqual([(r["what"], r.get("look")) for r in out["open"]], [("waiting", True), ("repository", None)])
        self.assertEqual(out["home"]["lines"][0], "Decisions: 18")
        self.assertEqual(out["home"]["blocks"][0]["heading"]["count"], 18)
        self.assertEqual(out["status"], "Foreman: 18 waiting for you")
        self.assertEqual(out["brief"][-1], "and 17 more")
        row = out["home"]["blocks"][1]
        self.assertIn("ready · CI failing", row["lines"][0])
        self.assertIn("m", row["keys"])
        self.assertEqual(out["cancelled"], 0)
        self.assertEqual([d[1] for d in out["dialogs"]], [["cancel", "yes"]] * 3)
        self.assertEqual([(r["action"], r["number"], r["repo"], r["head"]) for r in out["actions"]],
                         [(a, 3, "/r", "a" * 40) for a in ("later", "now")])
        self.assertEqual(out["uncertain"], ["Not checked", "Foreman: inbox incomplete"])

    def test_what_was_already_there_is_no_news_and_a_closed_panel_shows_no_verdict(self):
        out = self.panel("news", real=False)
        self.assertEqual(out["told"], [0, 0, 1, 5])
        self.assertEqual(out["status"], "Foreman: 3 waiting for you")
        self.assertEqual(out["fresh"], [[True, None], [True, True]])
        self.assertIn("CLEAN", out["inside"][0])
        self.assertEqual(out["outside"], ["6 things"] * 2)

    def test_what_is_not_the_persons_turn_is_folded_and_says_why(self):
        out = self.panel("lists", real=False)
        home = out["folded"]
        self.assertEqual(home["lines"][:2], ["Nothing needs your decision", "checked 2 min ago"])
        self.assertEqual([b["lines"][0] for b in home["blocks"]], ["? acme/gone not found", "? acme/slow not checked", "▸ Blocked 1 · the agent's turn",
                                                                  "▸ History 200", "▸ Trials 2 · not counted"])
        self.assertEqual([b["keys"] for b in home["blocks"]], [["f"], [], ["enter"], ["enter"], ["enter"]])
        shown = {b.get("id"): b for b in out["unfolded"]["blocks"]}
        self.assertEqual(shown["row:blocked:acme/web#9"]["lines"], ["  web #9 T9", "  why 9 · 2 h ago"])
        self.assertEqual(len([i for i in shown if i and i.startswith("row:history")]), 20)
        self.assertIn(["  and 180 more"], [b["lines"] for b in out["unfolded"]["blocks"]])
        self.assertEqual(shown["allow:/r#abcd1234"]["keys"], ["a", "n"])
        self.assertEqual(out["acts"], [["unfollow", "acme/gone", None, True], ["trials", "/w", True, True], ["trials", "acme/demo", False, True]])
        self.assertEqual(out["again"], [])

    def test_a_merge_is_confirmed_in_the_dialog_and_merges_the_commit_reviewed(self):
        out = self.panel("merge", FAKE_PR="clean")
        self.assertIn(["▸ Other pull requests here 1"], [b["lines"] for b in out["home"]["blocks"]])
        self.assertEqual(out["change"]["title"], "#7 Change things")
        self.assertIn("m", out["change"]["keys"])
        self.assertEqual([d[1] for d in out["cancelled"]["dialogs"]], [["cancel", "merge", "review"]])  # it starts on doing nothing
        self.assertIn("Merge PR #7 of acme/widgets", out["cancelled"]["dialogs"][0][0])
        self.assertNotIn("was not merged", "".join(out["read"]))      # read: it leaves the panel
        self.assertIn("Merge #7", "".join(out["running"]["lines"]))   # in view from its start
        self.assertNotIn("m", sum((b["keys"] for b in out["running"]["blocks"]), []))
        self.assertIn("merged PR #7 (squash) in acme/widgets", "".join(out["merged"]["screen"]["lines"]))
        self.assertEqual(self.writes(), [tui.MERGE])                  # one gh write, pinned to the commit

    def test_the_reviewer_is_picked_from_the_persons_models(self):
        out = self.panel("pick", real=False)
        self.assertEqual(out["page"]["keys"], ["c", "e", "t", "f", "d", "n", "escape"])
        self.assertEqual(out["closed"], ["reply to reviewer"])  # closed without picking: nothing changes
        for name in ("none", "broken"):
            self.assertIn("could not be listed", "".join(out[name]))
        self.assertEqual(out["picked"], ["reply to reviewer p/big high"])
        self.assertEqual(out["sent"], ["reviewer", "reviewer p/big high"])
        self.assertEqual(out["opencode"], ["", "p/a", "p/b#high", "p/b", None, None])
        self.assertEqual(out["offered"], [["p/a", "p/b"], ["p/a", "p/b"], ["", "#high"]])

    def test_a_rejection_posts_the_comment_the_form_showed(self):
        out = self.panel("reject", FAKE_PR="blocked")
        self.assertNotIn("m", out["blocked"]["keys"])                 # a blocked change offers no merge
        self.assertEqual(out["form"]["keys"], ["e", "c", "p", "escape"])
        self.assertEqual(out["kept"], "Reject #7")                    # Cancel leaves the form as it was
        self.assertEqual([d[1] for d in out["posted"]["dialogs"][1:]], [["cancel", "yes"]] * 2)
        self.assertEqual([w[:2] for w in self.writes()], [["pr", "comment"], ["pr", "close"]])
        shown = " ".join(" ".join(out["form"]["blocks"][0]["lines"]).split())
        self.assertIn("say why in two lines", shown)
        self.assertIn(shown, " ".join(" ".join(out["posted"]["screen"]["lines"]).split()))  # the reply repeats what was posted

    def test_an_exception_is_allowed_only_after_the_dialog(self):
        self.write("tests/test_cart.py", base.MARKED)
        self.git("add", "-A")
        home = os.path.join(self.tmp, "home")
        os.makedirs(home, exist_ok=True)
        request = {"event": "shell", "command": "git commit -m x", "cwd": os.path.realpath(self.root), "session": "s1", "turn": ""}
        hook = self.hook(HOOK, tests=tui.TESTS, log=self.log)
        subprocess.run([sys.executable, "-I", hook, "opencode"], input=json.dumps(request).encode(), check=True, capture_output=True,
                       env=dict(os.environ, HOME=home, USERPROFILE=home))
        out = self.panel("allow", FAKE_PR="clean")
        self.assertEqual([b["keys"] for b in out["home"]["blocks"] if (b.get("id") or "").startswith("allow:")], [["a", "n"]])
        self.assertEqual(out["stillWaits"], 1)
        self.assertEqual([d[1] for d in out["dialogs"]], [["cancel", "yes"]] * 2)
        self.assertIn("tests/test_cart.py", out["dialogs"][0][0])
        self.assertRegex(out["after"]["lines"][0], "^Nothing needs your decision")

    def test_answers_that_cross_and_keys_pressed_twice(self):
        out = self.panel("races", real=False)
        self.assertEqual(out["newest"], ["change:/r#2", "change:/r#3"])
        self.assertEqual(out["selected"], "change:/r#3")
        self.assertEqual(out["beside"], {"more": [], "keys": ["enter"], "title": "Foreman"})
        self.assertIsNone(out["exclusive"])
        self.assertIn("Merge #3", out["status"])
        self.assertEqual(out["later"]["dialogs"], 0)                  # nothing opened over the person's typing
        self.assertIn("needs your answer", out["later"]["notice"][0][0])
        self.assertEqual(out["later"]["status"], "Foreman: needs your answer")
        self.assertEqual(out["later"]["first"]["id"], "question")
        self.assertEqual(out["dismissed"]["sent"], 0)                 # a closed question sends nothing
        self.assertEqual(out["dismissed"]["dialogs"], [["Merge PR #3?\nmore", ["cancel", "merge"]]])
        self.assertIn("It is not known whether it merged", "".join(out["unknown"]))

    def test_a_question_waits_when_the_person_went_on_and_a_session_that_was_left_breaks_nothing(self):
        out = self.panel("left", real=False)
        self.assertEqual(out["wentOn"]["dialogs"], 0)                 # an Enter meant for #1 cannot answer about #2
        self.assertEqual(out["wentOn"]["title"], "#1")
        self.assertIn("needs your answer", out["wentOn"]["notice"][0][0])
        self.assertEqual(out["arrived"], [0, 1, 0])                   # told once, and not after a look that failed
        self.assertEqual(out["gone"], 0)                              # read while the session was left: dropped, not thrown

    def test_a_late_answer_or_a_failed_one_is_not_taken_for_another(self):
        out = self.panel("late", real=False)
        self.assertEqual(out["title"], "Reject #2")
        shown = json.dumps(out["failed"])
        self.assertIn("python3 is gone", shown)
        self.assertNotIn("Nothing waits", shown)
        self.assertEqual(out["moved"]["count"], 0)
        self.assertEqual(out["moved"]["blocks"]["lines"], ["Reading…"])
        self.assertEqual(out["unread"]["lines"], ["Foreman could not run: python3 is gone"])

    def test_long_lists_are_cut_out_loud_and_text_carries_no_terminal_codes(self):
        out = self.panel("words", real=False)
        shown = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("\\u001b", shown)
        self.assertNotIn("\u202e", shown)
        self.assertEqual(out["home"]["blocks"][0]["heading"], {"title": "WAITING FOR YOU", "count": 9})
        self.assertIn(["and 2 more"], [b["lines"] for b in out["home"]["blocks"]])
        self.assertEqual((len(out["brief"]), out["brief"][-1]), (5, "and 5 more"))
        self.assertEqual(out["plain"], "a[2J  b\nc1m")
        self.assertEqual((out["closed"], out["unknown"]), (1, False))


class Files(unittest.TestCase):
    """Without a build step, a file loads only where its imports exist: each harness gives its own library to its view."""

    def test_each_file_imports_only_what_its_harness_gives(self):
        allowed = {"shared/panel.ts": (), "pi/panel.ts": ("@earendil-works/pi-tui", "../shared/panel.ts"),
                   "opencode/panel.tsx": ("solid-js", "../shared/panel.ts")}
        for name, given in allowed.items():
            with open(os.path.join(ROOT, "adapters", *name.split("/")), encoding="utf-8") as fh:
                found = re.findall(r'(?m)^import (?!type )[^"]*"([^"]+)"', fh.read())
            self.assertEqual(sorted(found), sorted(given), name)


class Route(base.OpenCodeCase):
    """``view`` and ``act`` through the entry point pi and OpenCode run."""

    def answer(self, dialect, **request):
        out = io.StringIO()
        code = dialect.main(io.StringIO(json.dumps(dict({"cwd": self.root, "session": "s1"}, **request))), out)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_a_view_answers_and_an_act_needs_the_json_true(self):
        for dialect in (pi, opencode):
            self.assertEqual(self.answer(dialect, event="view", what="waiting")["changes"], [])
            for attended in ({}, {"attended": "true"}, {"attended": 1}):
                self.assertIn("nobody is attending", self.answer(dialect, event="act", action="allow", id="abcd1234", path=self.root, **attended)["refused"])
            self.assertIn("refused", self.answer(dialect, event="act", action="merge", attended=True))

    def test_only_the_person_can_put_off_or_restore_a_pull_request(self):
        for dialect in (pi, opencode):
            for action in ("later", "now"):
                self.assertIn("nobody is attending", self.answer(dialect, event="act", action=action, attended=False)["refused"])
            for action in ("trials", "unfollow"):
                self.assertIn("nobody is attending", self.answer(dialect, event="act", action=action, on=True, repo="a/b", attended=False)["refused"])
            for args in ("later 3", "later 3 --undo", "trials on", "trials off --repo a/b", "trials --repo a/b on", "trials --repo=a/b  off",
                         "trials     on", "trials\non", "trials --repo a/b\non", "trials --repo a/b \\\n on",
                         "unfollow a/b"):
                self.assertIn("nobody is attending", self.answer(dialect, event="command", args=args)["reply"])
                command = '%s "/foreman %s"' % (dialect.host({}).cli[0], args)
                for event in ("shell", "scheduled"):
                    self.assertEqual(self.answer(dialect, event=event, command=command)["action"], "block")

    def test_the_agents_check_is_of_the_folder_it_names_or_of_none(self):
        self.write("tests/test_cart.py", base.SKIPPED)
        for dialect in (pi, opencode):
            for path in (None, "", "tests", os.path.join("tests", "test_cart.py"), self.root):
                self.assertEqual(self.answer(dialect, event="check", path=path)["verdict"], "BLOCKED", path)
            for path in ("gone", os.path.join(self.root, "gone"), self.tmp, 7):  # never another repository's verdict
                self.assertIn("refused", self.answer(dialect, event="check", path=path), path)

    def test_a_worktree_git_cannot_read_is_not_the_repository_around_it(self):
        with open(os.path.join(self.root, ".git", "info", "exclude"), "a", encoding="utf-8") as fh:
            fh.write("left/\nsub/\n")
        self.write("left/tests/test_cart.py", base.SKIPPED)
        self.write("left/.git", "gitdir: %s\n" % os.path.join(self.tmp, "gone"))
        os.makedirs(os.path.join(self.root, "sub"))
        before = os.getcwd()
        os.chdir(self.root)  # where OpenCode's server runs, which is not where its session is
        try:
            for cwd, path in ((os.path.join(self.root, "sub"), os.path.join(self.root, "left")), (os.path.join(self.root, "left"), None)):
                self.assertIn("refused", self.answer(opencode, event="check", cwd=cwd, path=path), path)
        finally:
            os.chdir(before)


if __name__ == "__main__":
    unittest.main()
