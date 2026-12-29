"""The agent's own merge under an external check (``foreman/agent_merge.py``): off unless the base on GitHub says so, one exact
command, and everything that keeps it refused. A fake GitHub answers from the clone's own objects, never the network."""
import json
import os
import re
import subprocess
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from test_board import FakeCtx, clean_diff, pr_view
from foreman import agent_merge, board, commands, detector, gate, inbox, notify, pipeline, reconcile, review
from foreman_hosts import claude_code, codex, core, neutral, opencode, pi

SKIP = "@pytest.mark." + "skip"
APP, CHECK = 7654321, "independent-review"
ON = {"agent_merge": {"check": CHECK, "app": APP}}
REFUSED = "Merging is the user's decision. Ask them to run `/foreman merge %s`."
UNDER = "the check `independent-review` of the App 7654321"
OTHERWISE = "\nOtherwise merging is the user's decision. Ask them to run `/foreman merge %s`."
LETS = "This repository lets the agent merge its own pull request under %s. Not this one: " % UNDER


def run(id=1, conclusion="success", status="completed", suite=10, name=CHECK, app=APP, slug="acme-reviewer", **more):
    return dict({"id": id, "name": name, "status": status, "conclusion": conclusion, "app": {"id": app, "slug": slug},
                 "check_suite": {"id": suite}}, **more)


class GitHub:
    """One pull request of acme/widgets, as ``gh`` answers about it. A file is read from the commit that is asked for."""

    def __init__(self, case, base, head):
        self.case, self.calls, self.fail = case, [], {}
        self.default, self.base, self.head = base, base, head
        self.pr = {"state": "OPEN", "isCrossRepository": False, "viewerDidAuthor": True, "isMergeQueueEnabled": False, "baseRefName": "main"}
        self.view, self.runs, self.total, self.name = {}, [run()], None, "acme/widgets"

    def blob(self, expression):
        r = subprocess.run(["git", "cat-file", "blob", expression], cwd=self.case.root, capture_output=True)
        return None if r.returncode else {"oid": self.case.git("rev-parse", expression).strip(), "text": r.stdout.decode(), "isTruncated": False}

    def __call__(self, args, cwd, timeout):
        self.calls.append(list(args))
        if args[:2] == ["pr", "diff"]:
            return 0, clean_diff(), ""
        kind = "view" if args[:2] == ["pr", "view"] else "runs" if "/check-runs?" in args[1] else \
            "files" if any("fragment file" in a for a in args) else "pr"
        if kind in self.fail:
            if isinstance(self.fail[kind], Exception):
                raise self.fail[kind]
            return self.fail[kind]
        url = "https://github.com/%s/pull/7" % self.name
        if kind == "view":
            said = dict(pr_view(7, head=self.head), url=url, baseRefOid=self.base, baseRefName=self.pr["baseRefName"],
                        isCrossRepository=self.pr["isCrossRepository"])
            return 0, json.dumps(dict(said, **self.view)), ""
        if kind == "runs":
            asked = re.fullmatch(r"repos/acme/widgets/commits/(\w{40})/check-runs\?check_name=(.+)&app_id=(\d+)&filter=all&per_page=100", args[1])
            runs = [dict({"head_sha": asked.group(1)}, **r) for r in self.runs]
            return 0, json.dumps({"total_count": len(runs) if self.total is None else self.total, "check_runs": runs}), ""
        self.case.assertEqual(args[:4], ["api", "graphql", "--hostname", "github.com"])
        given = dict(a.split("=", 1) for a in args[5::2])
        if kind == "files":
            found = {k: self.blob(given[k]) for k in ("default", "base", "head")}
        else:
            self.case.assertEqual(given["number"], "7")
            found = {"defaultBranchRef": {"target": {"oid": self.default}},
                     "pullRequest": dict(self.pr, url=url, headRefOid=self.head, baseRefOid=self.base, baseRef={"target": {"oid": self.base}})}
        return 0, json.dumps({"data": {"repository": found}}), ""


class AgentMergeCase(GitRepoCase):
    OPTION = ON

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write("tests/test_x.py", "import pytest\ndef test_x(): assert True\n")
        if self.OPTION is not None:
            self.write(".foreman.json", json.dumps(self.OPTION))
        self.commit("base")
        self.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        base = self.sha()
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "x = 2\n")
        self.commit("change")
        self.hub = GitHub(self, base, self.sha())
        self.told = []
        for patch in (mock.patch.object(board, "GH_RUNNER", self.hub), mock.patch.object(board, "_CTX", FakeCtx()),
                      mock.patch.object(pipeline, "SETTINGS_OVERRIDE", {"notify": "on", "notify_to": "telegram"}),
                      mock.patch.object(pipeline, "NOTIFIER", lambda event: self.told.append(event) or True)):
            patch.start()
            self.addCleanup(patch.stop)

    def sha(self, rev="HEAD"):
        return self.git("rev-parse", rev).strip()

    def command(self, number=7, repo="github.com/acme/widgets", method="squash", head=None):
        return "gh pr merge %s --repo %s --%s --delete-branch --match-head-commit %s" % (number, repo, method, head or self.hub.head)

    def terminal(self, command=None, tool="terminal", **args):
        return gate.on_pre_tool_call(tool, dict({"command": command or self.command(), "workdir": self.root}, **args), task_id="t", session_id="s")

    def refused(self, *said, command=None, lets=True):
        got = self.terminal(command)
        self.assertEqual(got["action"], "block", got)
        self.assertNotIn("rule_key", got)
        self.assertTrue(got["message"] == REFUSED % 7 or got["message"].endswith(OTHERWISE % 7), got["message"])  # what is missing comes first
        for text in ((LETS,) if lets else ()) + said:
            self.assertIn(text, got["message"])
        return got["message"]

    def change(self, path, text, onto="feature"):
        """Another commit on ``onto``, on GitHub too when it is the pull request's."""
        self.git("checkout", "-q", onto)
        self.write(path, text)
        self.commit("more")
        if onto == "feature":
            self.hub.head = self.sha()

    def card(self):
        return next((i for i in pipeline.state()[0]["items"] if i["target"].get("number") == 7), None)


class Allowed(AgentMergeCase):
    def test_the_exact_command_goes_on_and_is_written_down(self):
        self.assertIsNone(self.terminal())
        card = self.card()
        text = "Foreman let the agent merge %s (squash), under %s (acme-reviewer)" % (self.hub.head[:7], UNDER)
        self.assertEqual(card["events"][-1]["text"], text)
        self.assertNotEqual(card["stage"], "merged")  # GitHub has not said so
        self.assertEqual(self.told, [])  # a hook sends nothing; the next command does
        commands.handle_slash("help", session_key="s")
        self.assertEqual([(e["kind"], e["summary"]) for e in self.told], [("agent_merge", text)])
        self.assertTrue(notify.render(self.told[0]).startswith("Foreman let the agent merge PR #7\n"))

    def test_nothing_is_asked_of_github_but_reads(self):
        self.terminal()
        self.assertEqual([c[:2] for c in self.hub.calls if c[0] != "api"], [["pr", "view"]])
        self.assertFalse([c for c in self.hub.calls if "-X" in c or "--method" in c or any("mutation" in a for a in c)])

    def test_each_method_and_without_deleting_the_branch(self):
        for method in ("squash", "merge", "rebase"):
            self.assertIsNone(self.terminal(self.command(method=method)), method)
        self.assertIsNone(self.terminal(self.command().replace(" --delete-branch", "") + "\n"))

    def test_a_marked_finding_only_with_the_persons_yes(self):
        self.change("tests/test_x.py", "import pytest\n%s  # %s flaky\ndef test_x(): assert True\n" % (SKIP, detector.MARKER))
        self.refused("Foreman's verdict is NEEDS YOUR OK")
        from foreman import grants
        [waiting] = grants.pending()
        commands.handle_slash("allow " + waiting["id"], session_key="s")
        self.assertIsNone(self.terminal())

    def test_a_newer_run_of_the_same_suite_counts(self):
        self.hub.runs = [run(2), run(1, "failure")]
        self.assertIsNone(self.terminal())

    def test_what_github_shows_afterwards_is_what_the_card_says(self):
        self.assertIsNone(self.terminal())
        ref = pipeline.pr_ref(self.root, {"name": "acme/widgets", "number": 7, "head_oid": self.hub.head, "state": "MERGED"})
        pipeline.record_seen_merged(ref)
        card = self.card()
        self.assertEqual((card["stage"], pipeline.stage_of(card, "owner")["status"]), ("merged", "skipped"))
        # not that the agent did it: a person may have, on GitHub and with the same account
        self.assertEqual(card["events"][-1]["text"], "Merged on GitHub, after Foreman let the agent merge it, under %s (acme-reviewer)" % UNDER)
        self.assertEqual(inbox.say(card, "merged"), "merged on GitHub, after Foreman let the agent merge it, under %s (acme-reviewer)" % UNDER)
        self.assertNotIn("by the agent", pipeline.format_item(card))

    def looked(self, head):
        """What the card says once a look found the pull request merged at ``head``."""
        self.assertIsNone(self.terminal())
        pr = {"number": 7, "title": "Change", "url": "https://github.com/acme/widgets/pull/7", "state": "MERGED", "isDraft": False,
              "mergeable": "UNKNOWN", "updatedAt": "2026-11-09T10:00:00Z", "isCrossRepository": False, "headRefName": "feature",
              "headRefOid": head, "baseRefName": "main", "baseRefOid": self.hub.base,
              "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}}

        def gh(args, cwd, timeout):
            found = {"nameWithOwner": "acme/widgets", "open": {"nodes": []}}
            found.update({a.split("=")[0]: pr for a in args if re.match(r"n\d+=7$", a)})
            found.update({a.split("=")[0]: {"nodes": [pr]} for a in args if re.match(r"b\d+=", a)})
            return 0, json.dumps({"data": {"repository": found}}), ""
        with mock.patch.object(board, "GH_RUNNER", gh):
            reconcile.look((self.root,), fresh=True)
        return inbox.say(self.card(), "merged")

    def test_a_look_says_it_too(self):
        self.assertEqual(self.looked(self.hub.head), "merged on GitHub, after Foreman let the agent merge it, under %s (acme-reviewer)" % UNDER)
        self.assertEqual(self.card()["stage"], "merged")

    def test_but_only_of_that_commit(self):
        self.assertEqual(self.looked("a" * 40), "merged on GitHub")

    def test_a_later_merge_by_the_person_is_the_persons(self):
        self.assertIsNone(self.terminal())
        ref = pipeline.pr_ref(self.root, {"name": "acme/widgets", "number": 7, "head_oid": self.hub.head, "state": "OPEN"})
        pipeline.record_merged(ref, "squash")
        self.assertEqual(inbox.say(self.card(), "merged"), "merged by you, from Foreman")

    def test_every_other_harness_has_it_from_the_same_gate(self):
        def by_code(module):
            def ask(command):
                request = {"event": "shell", "command": command, "cwd": self.root, "session": "s", "turn": "t"}
                return neutral.answer(module.host(request), request)
            return ask

        def by_hook(module):
            return lambda command: module.answer({"hook_event_name": "PreToolUse", "session_id": "s", "cwd": self.root, "tool_name": "Bash",
                                                  "tool_use_id": "c", "tool_input": {"command": command}}, {})
        for name, ask in (("pi", by_code(pi)), ("opencode", by_code(opencode)), ("claude", by_hook(claude_code)), ("codex", by_hook(codex))):
            with self.subTest(name):
                self.hub.runs = [run()]
                self.assertFalse(ask(self.command()))
                self.hub.runs = []
                self.assertIn(LETS + "that check has no run", json.dumps(ask(self.command())))

    def test_a_command_stored_to_run_later_stays_refused(self):
        self.assertEqual(core.pre_scheduled(pi.host({}), self.command(), self.root)["action"], "block")


class Off(AgentMergeCase):
    OPTION = {"check": "python -m unittest"}

    def test_the_old_refusal_word_for_word(self):
        for command in (self.command(), "gh pr merge 7", "gh pr merge 7 --squash"):
            self.assertEqual(self.terminal(command), {"action": "block", "message": REFUSED % 7}, command)

    def test_a_merge_typed_in_other_words_asks_github_nothing(self):
        self.terminal("gh pr merge 7 --squash")
        self.assertEqual(self.hub.calls, [])

    def test_nor_a_word_more_when_github_does_not_answer(self):
        for kind in ("pr", "files"):
            for failure in (subprocess.TimeoutExpired("gh", 5), (1, "", "HTTP 502"), (0, "null", ""), FileNotFoundError("gh")):
                self.hub.fail = {kind: failure}
                self.assertEqual(self.terminal(), {"action": "block", "message": REFUSED % 7}, (kind, failure))

    def test_a_file_that_github_cut_short_turns_nothing_on(self):
        blob = self.hub.blob
        with mock.patch.object(self.hub, "blob", lambda e: dict(blob(e), text=json.dumps(ON), isTruncated=True)):
            self.assertEqual(self.terminal(), {"action": "block", "message": REFUSED % 7})
        with mock.patch.object(self.hub, "blob", lambda e: dict(blob(e), text=json.dumps(ON))):
            self.assertIsNone(self.terminal())

    def test_no_way_for_the_change_to_turn_it_on(self):
        off = {"action": "block", "message": REFUSED % 7}
        with self.subTest("in the pull request"):
            self.change(".foreman.json", json.dumps(ON))
            self.assertEqual(self.terminal(), off)
        with self.subTest("in the working tree and the index"):
            self.write(".foreman.json", json.dumps(ON) + "\n")
            self.git("add", "-A")
            self.assertEqual(self.terminal(), off)
        with self.subTest("in the clone's main and origin/main"):
            self.git("stash", "-q")
            for ref in ("refs/heads/main", "refs/remotes/origin/main"):
                self.git("update-ref", ref, "HEAD")
            self.assertEqual(self.terminal(), off)
        with self.subTest("in the environment"), mock.patch.dict(os.environ, {"FOREMAN_AGENT_MERGE": json.dumps(ON["agent_merge"]),
                                                                              "AGENT_MERGE": CHECK}):
            self.assertEqual(self.terminal(), off)
        with self.subTest("in the plugin's settings"), mock.patch.object(pipeline, "SETTINGS_OVERRIDE", dict(ON)):
            self.assertEqual(self.terminal(), off)
        with self.subTest("in a base branch of its own"):
            self.hub.base, self.hub.pr["baseRefName"] = self.sha(), "agent/base"
            self.refused("the default branch's `.foreman.json` does not say the same as agent/base's")

    def test_a_file_that_is_no_json_object_turns_nothing_on(self):
        for text in ("{", "[]", '"agent_merge"', "config/foreman.json"):  # the last one: what a link holds
            self.git("checkout", "-q", "main")
            self.write(".foreman.json", text)
            self.commit("broken")
            self.hub.base = self.hub.default = self.sha()
            self.assertEqual(self.terminal(), {"action": "block", "message": REFUSED % 7}, text)


class NotTheChanges(AgentMergeCase):
    def test_a_pull_request_that_changes_the_option_is_a_persons(self):
        self.change(".foreman.json", json.dumps({"agent_merge": {"check": "lint", "app": 1}}))
        self.refused("its `.foreman.json` is not identical to main's. If it changes that file, a person merges it")
        self.change(".foreman.json", json.dumps(dict(ON, sarif_threshold="error")))  # anything in that file
        self.refused("a person merges it")
        self.git("rm", "-q", ".foreman.json")
        self.commit("gone")
        self.hub.head = self.sha()
        self.refused("a person merges it")

    def test_another_check_named_in_the_change_is_not_the_one_that_is_read(self):
        self.change(".foreman.json", json.dumps({"agent_merge": {"check": "lint", "app": 1}}))
        self.refused("under the check `independent-review` of the App 7654321")

    def test_a_base_that_names_another_check_than_the_default_branch(self):
        self.change(".foreman.json", json.dumps({"agent_merge": {"check": "lint", "app": 1}}), onto="main")
        self.hub.base, self.hub.pr["baseRefName"] = self.sha(), "agent/base"
        got = self.terminal()["message"]
        self.assertIn("the default branch's `.foreman.json` does not say the same as agent/base's", got)

    def test_taken_out_of_the_base_it_is_off_at_once(self):
        self.git("checkout", "-q", "main")
        self.git("rm", "-q", ".foreman.json")
        self.commit("off")
        self.hub.base = self.hub.default = self.sha()
        self.assertEqual(self.terminal(), {"action": "block", "message": REFUSED % 7})  # the clone's origin/main still has it


class Configuration(AgentMergeCase):
    def says(self, option):
        self.git("checkout", "-q", "main")
        self.write(".foreman.json", json.dumps({"agent_merge": option}))
        self.commit("option")
        self.hub.base = self.hub.default = self.sha()
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.hub.head = self.sha()
        return self.refused(lets=False)

    def test_one_that_is_not_whole_allows_nothing(self):
        for option in (True, "independent-review", {}, {"check": CHECK}, {"app": APP}, {"check": "", "app": APP}, {"check": CHECK, "app": "acme-reviewer"},
                       {"check": CHECK, "app": True}, {"check": CHECK, "app": -1}, {"check": [CHECK], "app": APP}, [CHECK, APP]):
            self.assertIn("is not valid, so it allows nothing: it needs `check`", self.says(option), option)

    def test_github_actions_is_refused_by_number_and_by_name(self):
        self.assertIn("names GitHub Actions, so it allows nothing", self.says({"check": CHECK, "app": agent_merge.ACTIONS_APP}))
        self.assertFalse([c for c in self.hub.calls if "/check-runs?" in c[1]])
        self.hub.runs = [run(app=42, slug="github-actions")]  # GitHub's own host has another number for it
        self.assertIn("names GitHub Actions, so it allows nothing", self.says({"check": CHECK, "app": 42}))


class Green(AgentMergeCase):
    def test_only_a_success_that_ended(self):
        for conclusion in ("failure", "neutral", "skipped", "cancelled", "stale", "timed_out", "action_required", "startup_failure", None):
            self.hub.runs = [run(conclusion=conclusion)]
            self.refused("that check ended as `%s` on %s" % (conclusion or "unknown", self.hub.head[:7]))
        for status in ("queued", "in_progress", "waiting", "requested", "pending", None):
            self.hub.runs = [run(status=status, conclusion=None)]
            self.refused("that check has not finished on %s" % self.hub.head[:7])

    def test_no_run_or_one_that_is_not_it(self):
        for runs in ([], [run(app=1)], [run(app=agent_merge.ACTIONS_APP, slug="github-actions")], [run(name="independent-review ")],
                     [run(head_sha="a" * 40)], [run(id="1")], [None], [run(app=None)]):
            self.hub.runs = [r or {} for r in runs]
            self.refused("that check has no run on its present commit, %s" % self.hub.head[:7])

    def test_runs_that_disagree(self):
        self.hub.runs = [run(1, suite=10), run(2, "failure", suite=11)]
        self.refused("that check ended as `failure` and `success`")
        self.hub.runs = [run(2, suite=10), run(1, "failure", suite=11)]
        self.refused("that check ended as `failure` and `success`")

    def test_the_latest_one_counts(self):
        self.hub.runs = [run(2, "failure"), run(1)]
        self.refused("that check ended as `failure`")

    def test_one_that_began_again(self):
        self.hub.runs = [run(1), run(2, None, "in_progress")]
        self.refused("that check has not finished")

    def test_one_left_open_that_a_newer_run_replaced(self):
        early, late = "2026-01-02T03:04:05Z", "2026-01-02T03:06:07Z"
        opened = run(1, None, "in_progress", started_at=early)
        self.hub.runs = [run(2, started_at=late), opened]  # the App opens one when it begins, and publishes its result as another
        self.assertIsNone(self.terminal())
        self.hub.runs = [run(2, started_at=early), opened]  # within the same second
        self.assertIsNone(self.terminal())
        self.hub.runs = [run(2, "failure", started_at=late), opened]
        self.refused("that check ended as `failure`")
        for runs in ([run(2, started_at=early), run(1, None, "in_progress", started_at=late)],  # it began again after the success
                     [run(2), opened], [run(2, started_at=late), run(1, None, "in_progress")],
                     [run(2, started_at=late), run(1, None, "queued", started_at="")], [run(2, started_at="9"), opened],
                     [run(2, started_at=late, suite=11), opened],  # of another suite
                     [run(2, None, "in_progress", started_at=late), opened], [run(3, None, "queued", started_at=late), run(2, started_at=late), opened]):
            self.hub.runs = runs
            self.refused("that check has not finished on %s" % self.hub.head[:7])

    def test_more_runs_than_were_read(self):
        self.hub.total = 101
        self.refused("Foreman could not read every run of that check")

    def test_a_commit_status_is_never_asked_for(self):
        self.hub.runs = []
        self.refused("that check has no run")
        self.assertFalse([c for c in self.hub.calls if any("/status" in a or "statuses" in a or "statusCheckRollup" in a for a in c) and c[0] == "api"])


class NotAnswered(AgentMergeCase):
    def test_a_question_github_does_not_answer(self):
        for kind in ("pr", "files", "runs", "view"):
            for failure in (subprocess.TimeoutExpired("gh", 5), (1, "", "HTTP 502"), (0, "null", ""), (0, "[", ""), (0, '{"data": null}', ""),
                            FileNotFoundError("gh"), (1, "", "gh: To get started with GitHub CLI, please run: gh auth login")):
                with self.subTest(kind=kind, failure=failure):
                    self.hub.fail = {kind: failure}
                    self.refused(lets=False)

    def test_what_did_not_answer_is_named(self):
        self.hub.fail = {"pr": subprocess.TimeoutExpired("gh", 5)}
        self.refused("Foreman could not check whether the agent may merge it: `gh api graphql` did not answer within", lets=False)

    def test_everything_together_has_the_hooks_time(self):
        with mock.patch.object(gate, "HOOK_BUDGET_SECONDS", 0.0):
            self.refused(lets=False)
        self.assertEqual(self.hub.calls, [])
        limits = []
        with mock.patch.object(board, "GH_RUNNER", lambda args, cwd, timeout: limits.append(timeout) or self.hub(args, cwd, timeout)):
            self.assertIsNone(self.terminal())
        self.assertLessEqual(max(limits), gate.HOOK_BUDGET_SECONDS)
        self.assertEqual(sorted(limits, reverse=True), limits)

    def test_an_option_the_clone_does_not_have_yet_is_known_once_github_said_it(self):
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.hub.fail = {"runs": (1, "", "HTTP 502")}
        self.refused("Foreman could not check whether the agent may merge it: `gh api repos/acme", lets=False)
        self.hub.fail = {"files": (1, "", "HTTP 502")}  # before that, not a word
        self.assertEqual(self.terminal(), {"action": "block", "message": REFUSED % 7})

    def test_a_check_that_ran_out_of_time_says_that(self):
        real = board.pr_verdict

        def late(*args):
            v = real(*args)
            detector.WITHIN.get().end = 0
            return v
        with mock.patch.object(board, "pr_verdict", late):  # not that the clone has no such commit, which is what git's silence reads as
            self.refused("the time for a command's check ran out", lets=False)

    def test_a_check_that_ended_late_allows_nothing(self):
        real = agent_merge._inspected

        def late(*args):
            v = real(*args)
            detector.WITHIN.get().end = 0
            return v
        with mock.patch.object(agent_merge, "_inspected", late):
            self.refused("the time for a command's check ran out", lets=False)
        self.assertIsNone(self.card())

    def test_a_fault_of_its_own_is_refused_and_never_put_to_an_approval(self):
        with mock.patch.object(agent_merge, "_permit", side_effect=RuntimeError("x")), self.assertLogs("foreman.agent_merge", "WARNING"):
            self.refused("Foreman could not check", lets=False)

    def test_one_that_cannot_be_written_down(self):
        with mock.patch.object(pipeline, "_write", side_effect=OSError("full")), self.assertLogs("foreman.pipeline", "WARNING"):
            self.refused("could not write it down")


class OneCommand(AgentMergeCase):
    def test_every_other_way_to_merge_stays_refused(self):
        exact = self.command()
        for command in (exact + " --admin", exact + " --auto", exact + " --subject x", exact + " --disable-auto", exact + " --squash",
                        exact + " && git push", exact + "; ls", "git push && " + exact, "cd . && " + exact, exact + " | cat", exact + " > out",
                        exact + " &", exact + "\nls", "GH_TOKEN=x " + exact, "env " + exact, "sudo " + exact, "bash -c '%s'" % exact, "(" + exact + ")",
                        "timeout 60 " + exact, "eval " + exact, exact.replace("7", "$N", 1), exact.replace(self.hub.head, "$(git rev-parse HEAD)"),
                        exact.replace("gh pr", "gh  pr"), exact.replace("gh pr", "/tmp/gh pr"), exact.replace("gh pr", "gh.exe pr"),
                        exact.replace(" --match-head-commit " + self.hub.head, ""), exact.replace(self.hub.head, self.hub.head[:12]),
                        exact.replace(" --repo github.com/acme/widgets", ""), exact.replace("github.com/", ""),
                        exact.replace("7", "https://github.com/acme/widgets/pull/7", 1), exact.replace("7", "feature", 1), exact + "\r", exact + " # x",
                        "gh api -X PUT repos/acme/widgets/pulls/7/merge -f sha=" + self.hub.head,
                        "gh api -X PUT repos/acme/widgets/pulls/7/merge-async", "gh api -X POST repos/acme/widgets/merges -f base=main -f head=feature",
                        "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { enqueuePullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query=\"$(cat q)\"", "gh $(echo pr) merge 7"):
            with self.subTest(command=command):
                got = self.terminal(command)
                self.assertEqual(got["action"], "block", command)
        self.assertIsNone(self.card())
        self.assertFalse([c for c in self.hub.calls if c[0] == "api"])

    def test_not_as_the_input_of_a_running_process(self):
        with mock.patch.object(gate, "_process_cwd", return_value=self.root):
            got = gate.on_pre_tool_call("process_manage", {"action": "submit", "session_id": "p", "data": self.command()}, task_id="t")
        self.assertEqual(got, {"action": "block", "message": REFUSED % 7})

    def test_the_refusal_prints_the_command_to_type(self):
        exact = self.command()
        kept = exact.replace(" --delete-branch", "")
        for command, typed in (("gh pr merge 7", kept), ("gh pr merge", kept), ("gh pr merge 7 --squash --delete-branch", exact), ("gh pr merge 7 -s -d", exact),
                               ("gh pr merge 7 --auto --squash", kept), ("gh pr merge 7 && ls", kept),
                               ("gh pr merge https://github.com/acme/widgets/pull/7", kept)):
            got = self.terminal(command)["message"]
            self.assertIn("type this command, as it is and alone in its call: `%s`." % typed, got)
        for method in ("rebase", "merge"):
            for word in ("--" + method, "-" + method[0]):
                self.assertIn(self.command(method=method).replace(" --delete-branch", ""), self.terminal("gh pr merge 7 " + word)["message"])
        self.assertIsNone(self.terminal(kept))
        self.assertIsNone(self.terminal(exact))

    def test_what_to_type_comes_before_whose_decision_it_is_otherwise(self):
        got = self.terminal("gh pr merge 7 --squash")["message"]
        self.assertTrue(got.startswith("Foreman did not run this merge as it was typed. This repository's `.foreman.json` may let the agent merge"), got)
        self.assertTrue(got.endswith(OTHERWISE % 7), got)

    def test_for_the_pull_request_that_was_named(self):
        self.terminal("gh pr merge 9 --repo acme/other --squash")
        self.assertEqual(self.hub.calls[-1][:5], ["pr", "view", "9", "--repo", "acme/other"])

    def test_or_its_form_when_github_does_not_answer(self):
        self.hub.fail = {"view": (1, "", "no")}
        self.assertIn("`gh pr merge <number> --repo <host>/<owner>/<name> --squash", self.terminal("gh pr merge 7")["message"])


class TheSamePullRequest(AgentMergeCase):
    def test_another_commit_than_the_present_one(self):
        old = self.hub.head
        self.change("app.py", "x = 3\n")
        got = self.refused("GitHub has it at another commit", command=self.command(head=old))
        self.assertIn("type: `%s`" % self.command(), got)
        kept = [self.command(head=h).replace(" --delete-branch", "") for h in (old, self.hub.head)]
        self.assertIn("type: `%s`" % kept[1], self.refused(command=kept[0]))

    def test_a_repository_that_has_another_name_now(self):
        self.hub.name = "acme/gadgets"
        self.refused("`gh pr merge 7 --repo github.com/acme/gadgets --squash")

    def test_a_clone_of_another_repository(self):
        self.hub.view = {"url": "https://github.com/acme/other/pull/7"}
        self.refused("the clone this runs in is another repository's")

    def test_no_clone(self):
        folder = os.path.join(self.tmp, "empty")
        os.makedirs(folder)
        for where in (folder, os.path.join(self.tmp, "gone")):
            got = gate.on_pre_tool_call("terminal", {"command": self.command(), "workdir": where}, task_id="t")
            self.assertEqual(got, {"action": "block", "message": REFUSED % 7})
        self.assertEqual(self.hub.calls, [])

    def test_a_fork_or_another_account(self):
        for change in ({"isCrossRepository": True}, {"viewerDidAuthor": False}, {"viewerDidAuthor": None}, {"isCrossRepository": None}):
            with mock.patch.dict(self.hub.pr, change):
                self.refused("That is a person's decision.")

    def test_a_merge_queue_or_an_unknown_one(self):
        for queue in (True, None):
            with mock.patch.dict(self.hub.pr, isMergeQueueEnabled=queue):
                self.refused("main merges through a queue")

    def test_closed_a_draft_or_in_conflict(self):
        for state in ("CLOSED", "MERGED"):
            with mock.patch.dict(self.hub.pr, state=state):
                self.refused("it is not open")
        for view, said in (({"isDraft": True}, "it is a draft"), ({"mergeable": "CONFLICTING"}, "it conflicts with main"),
                           ({"mergeable": "UNKNOWN"}, "still working out")):
            self.hub.view = view
            self.refused(said)

    def test_a_push_or_another_base_while_it_was_read(self):
        for view in ({"headRefOid": self.hub.base}, {"baseRefName": "other"}):
            self.hub.view = view
            self.refused("it changed while Foreman read it")


class TheVerdict(AgentMergeCase):
    def test_blocked_stays_refused(self):
        self.change("tests/test_x.py", "import pytest\n%s\ndef test_x(): assert True\n" % SKIP)
        self.refused("Foreman's verdict is BLOCKED: [test-skipped] tests/test_x.py:2")

    def test_incomplete_stays_refused(self):
        self.git("checkout", "-q", "main")
        self.write(".foreman.json", json.dumps(dict(ON, sarif="report.sarif")))
        self.commit("report")
        self.hub.base = self.hub.default = self.sha()
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.hub.head = self.sha()
        self.refused("Foreman's verdict is INCOMPLETE")

    def test_the_clones_own_base_is_not_believed(self):
        """A local ``origin/main`` moved onto the change would make it empty, and clean."""
        self.change("tests/test_x.py", "import pytest\n%s\ndef test_x(): assert True\n" % SKIP)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.refused("Foreman's verdict is BLOCKED")
        blob = self.hub.blob
        with mock.patch.object(self.hub, "blob", lambda e: blob("feature:.foreman.json")):
            self.hub.base = self.hub.default = "b" * 40  # GitHub's is not in the clone
            self.refused("the clone does not have its commits as GitHub has them. Run `git fetch origin`")

    def test_nor_an_older_base_than_githubs(self):
        old = self.hub.base
        self.git("checkout", "-q", "main")
        self.write("other.py", "z = 1\n")
        self.commit("main goes on")
        self.hub.base = self.sha()
        self.hub.view = {"baseRefOid": old}  # another answer than the one the option was read with
        self.refused("the clone does not have its commits as GitHub has them")
        self.hub.view = {}
        self.assertIsNone(self.terminal())

    def test_nor_the_parents_that_a_graft_gives_a_commit(self):
        """With the base made a child of the commit that skips the test, only the next one would be the change, and that is clean."""
        self.change("tests/test_x.py", "import pytest\n%s\ndef test_x(): assert True\n" % SKIP)
        skips = self.hub.head
        self.change("app.py", "x = 3\n")
        path = os.path.join(self.root, ".git", "info", "grafts")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="ascii", newline="\n") as fh:
            fh.write("%s\n%s %s\n" % (skips, self.hub.base, skips))
        self.assertEqual(self.git("merge-base", self.hub.base, self.hub.head).strip(), skips)  # what git says with it
        self.refused("Foreman's verdict is BLOCKED: [test-skipped]")

    def test_a_shallow_clone_is_told_what_brings_its_history(self):
        shallow = os.path.join(self.tmp, "shallow")
        self.git("clone", "-q", "--depth", "1", "--branch", "feature", "file://" + self.root.replace(os.sep, "/"), shallow)
        got = self.terminal(workdir=shallow)["message"]
        self.assertIn("it is a shallow one. Run `git fetch --unshallow origin`, then type the same command again.", got)
        self.git("fetch", "-q", "--unshallow", "origin", cwd=shallow)
        self.assertIsNone(self.terminal(workdir=shallow))

    def test_a_head_the_clone_does_not_have(self):
        blob = self.hub.blob
        self.hub.head = "c" * 40
        with mock.patch.object(self.hub, "blob", lambda e: blob("feature:.foreman.json")):
            self.refused("Run `git fetch origin`")  # GitHub's diff is clean, and its notes would be read by nobody


class TooLarge(AgentMergeCase):
    SAID = ("This change is too large, or has a line too long, for Foreman to read in the time that a command's check has, so it is the user's "
            "to merge.")
    QUOTES = '\\"' * 6000  # the slowest line known: 12,000 characters
    STEPS = "jobs:\n  a:\n    steps:\n      - run: "

    def giant(self, name="data.json"):
        self.change(name, '{"a": [\n%s{}]}\n' % ('{"id": 1, "name": "x"},\n' * 20000))  # 480 KB

    def test_a_giant_change_is_refused_without_being_read(self):
        self.giant()
        with mock.patch.object(agent_merge, "MOST_READ", 200000), mock.patch.object(detector, "detect", side_effect=AssertionError("read")):
            self.assertEqual(self.refused(lets=False), self.SAID + OTHERWISE % 7)
        self.assertIsNone(self.card())
        self.assertIsNone(self.terminal())  # under the real one it is read

    def test_all_the_answers_count_together(self):
        self.giant()  # it is in the diff, in the history and in the diff that is looked for among the reviews
        for most in (600000, 1000000):
            with mock.patch.object(agent_merge, "MOST_READ", most):
                self.assertIn(self.SAID, self.refused(lets=False), most)

    def test_an_answer_taken_for_nothing_there_is_no_way_around(self):
        """``try_git`` says None to what was too large, as to what is not there."""
        limit = detector.Deadline(60, 1000)
        token = detector.WITHIN.set(limit)
        try:
            self.giant()
            repo = detector.Repo(self.root)
            self.assertTrue(repo.try_git("rev-parse", "HEAD"))
            self.assertIsNone(repo.try_git("show", "HEAD:data.json"))
            with mock.patch.object(detector, "run", side_effect=AssertionError("asked")):  # nothing is asked after it
                self.assertIsNone(repo.try_git("rev-parse", "HEAD"))
                self.assertRaises(detector.GitError, repo.git, "rev-parse", "HEAD")
        finally:
            detector.WITHIN.reset(token)
        real = agent_merge._inspected

        def swallowed(*args):
            v = real(*args)
            detector.WITHIN.get().most = -1
            return v
        with mock.patch.object(agent_merge, "_inspected", swallowed):
            self.assertIn(self.SAID, self.refused(lets=False))

    def refused_unread(self, what):
        real = detector._one_line_finding

        def short(path, line, text, *more):
            self.assertLessEqual(len(text), detector.LONGEST_LINE, path)
            return real(path, line, text, *more)
        with mock.patch.object(detector, "_one_line_finding", short), \
                mock.patch.object(detector, "_soft_tests", side_effect=AssertionError("read")):
            self.assertEqual(self.refused(lets=False), self.SAID + OTHERWISE % 7, what)
        self.git("reset", "-q", "--hard", "HEAD~1")

    def test_a_long_line_is_refused_whatever_it_holds_and_wherever_it_is(self):
        for path, text in ((".github/workflows/w.yml", self.STEPS + "pytest " + self.QUOTES), ("src/a.js", "it.sk" + "ip('a', " + self.QUOTES + ")"),
                           ("data.json", "[" + "1," * 5000 + "1]"), ("a.md", "a" * 10001), ("Makefile", "x:\n\techo " + "a " * 5000),
                           ("a.js", "a\r" * 5001)):
            self.change(path, text + "\n")
            with mock.patch.object(detector, "detect", side_effect=AssertionError("read")):
                self.refused_unread(path)

    def test_nor_is_a_file_read_whole_that_has_one_elsewhere(self):
        """The change is far from it, so its diff does not show it."""
        far = "test:\n\tpytest\n" + "# more\n" * 20
        self.git("checkout", "-q", "main")
        self.write("Makefile", far + "x = %s\n" % self.QUOTES)
        self.commit("a long line at the base")
        self.hub.base = self.hub.default = self.sha()
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.change("Makefile", "# first\n" + far + "x = %s\n" % self.QUOTES)
        self.assertNotIn(self.QUOTES, self.git("diff", "main", "feature"))
        with mock.patch.object(detector, "_make_rules", side_effect=AssertionError("read")):
            self.assertIn(self.SAID, self.refused(lets=False))

    def test_so_is_one_that_several_lines_make(self):
        third = self.QUOTES[:4000]
        for path, text in ((".github/workflows/w.yml", self.STEPS + "|\n" + "".join("          pytest %s \\\n" % third for _ in range(3))),
                           (".github/workflows/w.yml", self.STEPS + ">\n" + "".join("          pytest %s\n" % third for _ in range(3))),
                           (".github/workflows/w.yml", self.STEPS + "|\n" + "".join("          pytest %s ||\n" % third for _ in range(3)))):
            self.change(path, text + "          true\n")
            self.refused_unread(text[:80])
        token = detector.WITHIN.set(detector.Deadline(60, 1 << 20))
        try:
            self.assertRaises(detector.GitError, detector._make_lines, "a: " + "b \\\n" * 5000)
        finally:
            detector.WITHIN.reset(token)

    def test_so_is_one_in_the_history_or_in_a_message(self):
        self.change("a.md", "a" * 10001 + "\n")
        self.change("a.md", "short\n")
        self.assertIn(self.SAID, self.refused(lets=False))
        self.git("reset", "-q", "--hard", "HEAD~2")
        self.write("app.py", "x = 4\n")
        self.commit("more\n\n" + "a" * 10001)
        self.hub.head = self.sha()
        self.assertIn(self.SAID, self.refused(lets=False))

    def test_a_line_of_that_length_is_still_read(self):
        self.change("a.md", "a" * (detector.LONGEST_LINE - 1) + "\n")
        self.assertIsNone(self.terminal())
        self.change("a.md", "a" * detector.LONGEST_LINE + "\n")  # with the sign that the diff puts before it
        self.assertIn(self.SAID, self.refused(lets=False))

    def test_an_include_that_would_take_minutes(self):
        self.change("a" * 120 + ".mk", "x = 1\n")
        self.change("Makefile", "include %sb.mk\ntest:\n\tpytest\n" % ("*a" * 5))  # eight take minutes; five, a second
        self.refused("a Makefile's `include` names files by a pattern with more than three `*`", lets=False)
        self.assertFalse(detector._glob_match("abc.mk", "*a*b*c*.mkx"))  # elsewhere it is read as ever

    def test_the_clock_is_read_between_the_pieces_of_a_file(self):
        from foreman import grants
        diff = ("diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1 +1 @@\n-def test_a(): pass\n"
                "+def _test_a(): pass\n")
        rows = list(detector._iter_new_side(diff))
        for read in (lambda: detector._tox_settings("[tox]\n"), lambda: detector._make_rules("a: b\n"), lambda: detector._make_lines("a\n"),
                     lambda: detector._logical_lines([("a", 0), ("\n", 0)]), lambda: detector._glob_match("a", "*"), grants._load,
                     lambda: detector._shell_commands("a"),
                     lambda: detector.message_secrets([("m", "a")]), lambda: detector._renamed_tests(rows, diff, None)):
            read()
            for limit, raised in ((detector.Deadline(-1, 1000), detector.GitTimeout), (detector.Deadline(60, -1), detector.GitError)):
                token = detector.WITHIN.set(limit)
                try:
                    self.assertRaises(raised, read)
                    limit.most = None  # another command's
                    read()
                finally:
                    detector.WITHIN.reset(token)

    def test_what_is_as_large_as_the_repository_does_not_count(self):
        """The names of its files, what a merge of the base brings, its own configuration, a report of one line, an image and how busy it is
        on GitHub: the change is one line."""
        report = json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "x"}}, "results": [], "properties": {"a": "b" * 15000}}]})
        self.git("checkout", "-q", "main")
        self.write("report.sarif", report)
        self.write(".foreman.json", json.dumps(dict(ON, sarif="report.sarif", note="n" * 30000)))
        for n in range(900):  # many, not long: Windows takes no path over 260 characters
            self.write("lib/%s/%d.py" % ("long-name" * 6, n), "")
        self.commit("the base grows")
        self.hub.base = self.hub.default = self.sha()
        self.git("checkout", "-q", "feature")
        self.write("blob.dat", "a\0b\n")
        with open(os.path.join(self.root, "logo.png"), "wb") as fh:
            fh.write(b"\x89PNG\0" + bytes(range(1, 256)) * 400)
        self.commit("an image")
        self.git("merge", "-q", "--no-edit", "main")
        self.hub.head = self.sha()
        self.hub.view = {"statusCheckRollup": [{"name": "x" * 60000, "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        listing = self.git("ls-tree", "-r", "--name-only", "HEAD")
        self.assertGreater(len(listing), 50000)
        with mock.patch.object(agent_merge, "MOST_READ", 40000):
            self.assertIsNone(self.terminal())

    def test_a_diff_that_gh_gives_counts(self):
        token = detector.WITHIN.set(detector.Deadline(60, 100))
        try:
            self.assertRaises(detector.GitError, board.gh, ["pr", "diff", "7"], self.root)
        finally:
            detector.WITHIN.reset(token)

    def test_both_limits_are_read_inside_a_line_too(self):
        self.change("data.json", "a\r" * 4000)  # one line for git, 4,000 to judge
        real = detector._one_line_finding
        for name, said in (("end", "time budget exhausted"), ("most", self.SAID)):
            judged = []

            def slow(*args):
                judged.append(1)
                if len(judged) == 10:
                    setattr(detector.WITHIN.get(), name, -1)
                return real(*args)
            with mock.patch.object(detector, "_one_line_finding", slow):
                self.refused(said, lets=False)
            self.assertEqual(len(judged), 10, name)

    def test_no_other_command_has_that_limit(self):
        self.giant()
        with mock.patch.object(agent_merge, "MOST_READ", 1):
            self.assertEqual(board.pr_verdict(self.root, 7)["verdict"], "CLEAN")
            self.assertIsNone(gate.on_pre_tool_call("terminal", {"command": "git push origin feature", "workdir": self.root}, task_id="t"))
        self.assertIsNone(detector.Deadline(5).most)


class TheReview(AgentMergeCase):
    def record(self, **more):
        v = board.pr_verdict(self.root, 7)
        t = {"kind": "pr", "ref": "7", "base": "main"}
        rec = {"schema": review.SCHEMA_VERSION, "slug": "acme/widgets", "repo": self.root, "head": self.hub.head, "target": t, "verdict": "BLOCKED", "time": "2026-11-09T10:00:00Z",
               "diff_sha": review.diff_sha(board.pr_diff(self.root, v)), "cache_key": "k", "who": "w", "run": "r", "model": {},
               "findings": [{"severity": "BLOCKING", "file": "app.py", "title": "x", "evidence": "x = 2"}]}
        return dict(rec, **more)

    def test_a_block_refuses_it(self):
        rec = self.record()
        review._settle_block(rec)
        self.assertTrue(review.blocks_of(rec["diff_sha"], review.commit_of(rec)))
        self.refused("a review stored in Foreman blocks this change, and only a person goes over it")

    def test_one_that_only_the_last_review_has(self):
        review.save(self.record())
        self.refused("a review stored in Foreman blocks this change")

    def test_a_pass_does_not_and_no_model_is_called(self):
        review.save(self.record(verdict="PASS", findings=[]))
        with mock.patch.object(review, "call_model", side_effect=AssertionError("a model was called")):
            self.assertIsNone(self.terminal())

    def test_none_that_could_be_read(self):
        rec = self.record()
        review._settle_block(rec)
        folder = review._blocks_dir()
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write("{")
        self.refused("a stored review could not be read")


if __name__ == "__main__":
    unittest.main()
