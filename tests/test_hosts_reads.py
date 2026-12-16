"""What the adapters read of a command, a turn and a session, from a review of them together: Claude Code's Monitor,
a project checked out under a harness's home, text that only names Foreman's files, a turn the person typed into,
bookkeeping that cannot be written, and who may choose the reviewer."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests_support import ROOT, GitRepoCase  # first: it puts plugin/ and adapters/ on sys.path

from foreman import grants
from foreman_hosts import claude_code, codex, core, neutral, opencode, pi, reviewer
from test_hosts_opencode import RUNTIME

SKIP = "@pytest.mark." + "skip"
CLEAN = "def test_total():\n    assert 1 + 1 == 2\n"
SKIPPED = "import pytest\n\n\n" + SKIP + "\n" + CLEAN


class AdapterCase(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("tests/test_cart.py", CLEAN)
        self.write("cart.py", "def total():\n    return 2\n")
        self.commit("base")

    def claude(self, event, env=None, turn="p1", **more):
        return claude_code.answer(dict({"hook_event_name": event, "session_id": "s1", "prompt_id": turn,
                                        "cwd": self.root}, **more), env or {})

    def claude_tool(self, name, turn="p1", **args):
        out = self.claude("PreToolUse", turn=turn, tool_name=name, tool_input=args)
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def codex(self, command, cwd=None, env=None):
        out = codex.answer({"hook_event_name": "PreToolUse", "session_id": "s1", "turn_id": "t1", "tool_name": "Bash",
                            "cwd": cwd or self.root, "tool_input": {"command": command}}, env or {})
        return out and out["hookSpecificOutput"]["permissionDecision"]


class Monitor(AdapterCase):
    def test_its_command_is_gated_and_a_socket_has_none(self):
        self.assertEqual(self.claude_tool("Monitor", command="gh pr checks 7 --watch; gh pr merge 7 --squash"), "deny")
        self.assertIsNone(self.claude_tool("Monitor", command="tail -f build.log"))
        self.assertIsNone(self.claude_tool("Monitor", ws={"url": "ws://localhost:1"}))
        with open(os.path.join(ROOT, "adapters", "claude-code", "hooks.json"), encoding="utf-8") as fh:
            self.assertIn("Monitor", json.load(fh)["hooks"]["PreToolUse"][0]["matcher"].split("|"))


class AProjectUnderTheHome(AdapterCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "codex-home")
        self.project = os.path.join(self.home, "worktrees", "1a2b", "app")
        os.makedirs(self.project)
        os.makedirs(os.path.join(self.home, "plugins", "cache"))
        self.env = {"CODEX_HOME": self.home}

    def test_its_own_words_are_ordinary(self):
        for command in ("python -m pytest plugins/test_hooks.py", "cargo run --bin foreman", "mkdir -p plugins/hooks"):
            self.assertIsNone(self.codex(command, self.project, self.env), command)
            self.assertIsNone(self.codex('cd "$CODEX_HOME/worktrees/1a2b/app" && ' + command, None, self.env), command)

    def test_the_home_and_its_plugins_folder_still_count(self):
        for cwd in (self.home, os.path.join(self.home, "plugins"), os.path.join(self.home, "plugins", "cache")):
            self.assertEqual(self.codex("rm -rf foreman-gate/foreman", cwd, self.env), "deny", cwd)
        for to in ("$CODEX_HOME", "$CODEX_HOME/", "$CODEX_HOME/worktrees/..", "${CODEX_HOME}/plugins/cache"):
            self.assertEqual(self.codex('cd "%s" && rm -rf foreman-gate/foreman' % to, None, self.env), "deny", to)


    def test_the_way_back_into_the_home_counts(self):
        below = os.path.dirname(self.project)
        trees = os.path.dirname(below)
        for cwd, command in (
                (below, "cd ../.. && sed -i s/a/b/ hooks.json"), (below, "cd ../.. && rm -rf plugins/cache/foreman-gate"),
                (below, "rm -rf ../../plugins/cache/foreman-gate"), (below, "rm ../../hooks.json"),
                (trees, "cd .. && rm hooks.json"), (None, "cd $CODEX_HOME/worktrees && cd .. && rm hooks.json"),
                (None, "cd %s && cd .. && rm hooks.json" % trees.replace("\\", "/")),
                (None, "cd %s && rm ../hooks.json" % trees.replace("\\", "/"))):
            self.assertEqual(self.codex(command, cwd, self.env), "deny", command)
        for command in ("cd .. && rm hooks.json", "rm ../hooks.json", "cd plugins && cd .. && rm -rf hooks foreman",
                        "cat ../../../hooks.json"):
            self.assertIsNone(self.codex(command, self.project, self.env), command)

    def test_the_default_home_too(self):
        self.assertEqual(self.codex("cd ~/.codex/worktrees && cd .. && rm hooks.json"), "deny")


class TheStoredReview(AdapterCase):
    def make(self, name, model):
        def fresh(system, prompt, schema, _model, effort, seconds):
            self.calls.append(name)
            answer = {"findings": [], "summary": "ok", "verdict": "PASS"}
            return core.Answer(parsed=answer, text=json.dumps(answer), model=model)
        return core.Host(name=name, label=name, person=lambda sub: "/foreman " + sub, fresh_session=fresh,
                         efforts=("medium", "high"), session=lambda: core.Session(effort="medium"))

    def test_each_harness_has_its_own_and_the_shown_name_is_the_same(self):
        self.calls = []
        self.write("cart.py", "def total():\n    return 3\n")
        one, two = self.make("host-one", "model-one"), self.make("host-two", "model-two")
        self.assertIn("answered by model-one", reviewer.run(one, "", self.root))
        self.assertIn("answered by model-two", reviewer.run(two, "", self.root))
        again = reviewer.run(one, "", self.root)
        self.assertIn("answered by model-one", again)
        self.assertEqual(self.calls, ["host-one", "host-two"])  # the third was stored
        self.assertNotIn("host-one:", again)
        kept = []
        for folder, _dirs, files in os.walk(grants.store_dir()):
            for name in files:
                with open(os.path.join(folder, name), encoding="utf-8") as fh:
                    text = fh.read()
                kept.append(text)
                self.assertNotIn("host-one:default", text, name)
        self.assertTrue(any('"default@high"' in text for text in kept))


class BookkeepingThatCannotBeWritten(AdapterCase):
    def setUp(self):
        super().setUp()
        with open(os.path.join(grants.store_dir(), "sessions"), "w") as fh:  # a file where the folder goes
            fh.write("")

    def test_it_never_decides(self):
        effort = {"level": "high"}
        merge = self.claude("PreToolUse", tool_name="Bash", tool_input={"command": "gh pr merge 7"}, effort=effort)
        self.assertEqual(merge["hookSpecificOutput"]["permissionDecision"], "deny")
        path = os.path.join(self.root, "tests", "test_cart.py")
        write = self.claude("PreToolUse", tool_name="Write", tool_input={"file_path": path, "content": SKIPPED},
                            effort=effort)
        self.assertEqual(write["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.claude_tool("Write", file_path=path, content=CLEAN))
        self.assertIsNone(self.claude("UserPromptSubmit", prompt="go on"))
        self.assertIsNone(self.claude("Stop"))

    def test_a_folder_that_takes_no_file(self):
        os.unlink(os.path.join(grants.store_dir(), "sessions"))
        with mock.patch.object(core.tempfile, "mkstemp", side_effect=PermissionError("read only")):
            self.assertIsNone(self.claude("UserPromptSubmit", prompt="go on"))
            self.assertIsNone(self.claude_tool("Bash", command="ls"))


class TurnsTypedInto(AdapterCase):
    def tool_writes(self, turn, text, rel="tests/test_cart.py"):
        path = os.path.join(self.root, *rel.split("/"))
        self.assertIsNone(self.claude_tool("Write", turn=turn, file_path=path, content=CLEAN))
        self.write(rel, text)  # what is on disk when the turn ends

    def sent_back(self, turn):
        out = self.claude("Stop", turn=turn)
        return bool(out) and out.get("decision") == "block" and "tests/test_cart.py:4" in out["reason"]

    def test_a_prompt_while_the_agent_works_keeps_what_it_wrote(self):
        self.claude("UserPromptSubmit", prompt="do it")
        self.tool_writes("p1", SKIPPED)
        self.claude("UserPromptSubmit", turn="p2", prompt="and hurry")
        self.claude("UserPromptSubmit", turn="p3", prompt="please")
        self.assertTrue(self.sent_back("p3"))

    def test_and_where_its_shell_ran(self):
        self.claude("UserPromptSubmit", prompt="do it")
        self.assertIsNone(self.claude_tool("Bash", command="make fix"))
        self.write("tests/test_cart.py", SKIPPED)
        self.claude("UserPromptSubmit", turn="p2", prompt="and hurry")
        self.assertTrue(self.sent_back("p2"))

    def test_a_turn_that_ended_leaves_nothing_to_the_next(self):
        self.claude("UserPromptSubmit", prompt="do it")
        self.tool_writes("p1", CLEAN)
        self.assertIsNone(self.claude("Stop"))
        self.write("tests/test_cart.py", SKIPPED)  # the person's own work, between the two turns
        self.claude("UserPromptSubmit", turn="p2", prompt="what is this?")
        self.assertIsNone(self.claude("Stop", turn="p2"))

    def test_a_turn_that_went_on_after_its_end_has_not_ended(self):
        for number, more in enumerate(("Write", "Bash")):
            turn, after = "a%d" % number, "b%d" % number
            self.write("tests/test_cart.py", CLEAN)
            self.claude("UserPromptSubmit", turn=turn, prompt="do it")
            self.assertIsNone(self.claude_tool("Bash", turn=turn, command="ls"))
            self.assertIsNone(self.claude("Stop", turn=turn))  # ...and another hook sends the agent back
            if more == "Write":
                self.tool_writes(turn, SKIPPED)
            else:
                self.assertIsNone(self.claude_tool("Bash", turn=turn, command="make fix"))
                self.write("tests/test_cart.py", SKIPPED)
            self.claude("UserPromptSubmit", turn=after, prompt="and hurry")
            self.assertTrue(self.sent_back(after), more)
            self.assertIsNone(self.claude("Stop", turn=after))

    def test_a_turn_first_seen_through_the_shell_keeps_the_edit_before_it(self):
        self.tool_writes("p9", SKIPPED)
        path = os.path.join(self.root, "tests", "test_cart.py")
        old = os.path.getmtime(path) - 60
        os.utime(path, (old, old))
        self.assertIsNone(self.claude_tool("Bash", turn="p9", command="ls"))
        self.assertTrue(self.sent_back("p9"))


class NamesThatAreText(AdapterCase):
    def shell(self, command, cwd=None):
        out = core.pre_shell(pi.host({}, {}), command, cwd or self.root, "s1", "t1")
        return out and out["action"]

    def test_a_mention_passes(self):
        for command in ('git commit --allow-empty -m "Ignore .foreman/ state"', "echo .foreman/ >> .gitignore",
                        'git -C . commit --allow-empty -m "Keep ~/.foreman/ out"',
                        "git commit --allow-empty -m \"$(cat <<'EOF'\nIgnore .foreman/ state\n\nAnd more.\nEOF\n)\"",
                        'grep -rn "FOREMAN_REVIEWER=" .', 'grep -rn "\\.foreman/state" docs | head -5',
                        "grep -q '^\\.foreman/$' .gitignore || echo .foreman/ >> .gitignore",
                        "git log --oneline -5 # .foreman/", "git check-ignore .foreman/x"):
            self.assertIsNone(self.shell(command), command)

    def test_the_state_itself_stays_out_of_reach(self):
        home = os.path.expanduser("~")
        for command in (
                "cat ~/.foreman/foreman-grants.json", "grep -r x $HOME/.foreman", "ls '%s'" % grants.store_dir(),
                "echo x > ~/.foreman/config.json", "echo x > .foreman/config.json", "cd ~ && echo x > .foreman/config.json",
                "rm -rf ~/.foreman", "mv ~/.foreman /tmp/x", "cd ~ && rm -rf .foreman", "cd ~/.foreman && rm -rf sessions",
                "echo .foreman | xargs rm -rf",
                "echo $'it\\'s done'; rm -rf ~/.foreman/sessions; echo 'ok'",
                "git commit -m $'Don\\'t track it'; rm -rf ~/.foreman/sessions; echo 'ok'", "echo '~/.foreman' | (cd / && xargs rm -rf)",
                "echo 'rm -rf .foreman' | sh", "(echo .foreman/; echo x) | xargs rm -rf", "grep -l x .foreman/a |& sh",
                'git commit -m "$(rm -rf ~/.foreman/ )"', 'git commit -m "`rm -rf ~/.foreman/ `"',
                "git commit -m \"$(cat <<'EOF'\nx\nEOF\nrm -rf ~/.foreman\ncat <<'EOF'\nEOF\n)\"",
                "x=$(echo ~/.foreman/ ); rm -rf $x", "d=.foreman/ ; cd ~; rm -rf $d",
                "bash -c \"$(cat <<'EOF'\nrm -rf ~/.foreman\nEOF\n)\"",
                "python3 <<'EOF'\nimport shutil; shutil.rmtree('%s/.foreman')\nEOF" % home,
                "git clean -fdx .foreman", "git checkout -- .foreman/config.json", "git rm -rf .foreman",
                "git restore .foreman", "git -c core.editor='rm -rf ~/.foreman' commit", "git -C ~/.foreman add .",
                "git grep -O'rm -rf ~/.foreman' x", "git grep -nO'rm -rf .foreman' x",
                "git diff --output=.foreman/config.json", "git show HEAD:x > ~/.foreman/config.json",
                "rg --pre 'rm -rf .foreman' x", "GIT_EDITOR='rm -rf ~/.foreman' git commit",
                "sudo rm -rf .foreman", "sed -i s/a/b/ .foreman/config.json"):
            self.assertEqual(self.shell(command), core.BLOCK, command)

    def test_setting_the_reviewers_variable_stays_refused(self):
        for command in ("FOREMAN_REVIEWER=1 pi -p x", "export FOREMAN_REVIEWER=1", "env FOREMAN_REVIEWER=1 pi",
                        "echo FOREMAN_REVIEWER=1 >> .env", "echo 'FOREMAN_REVIEWER=1 pi -p x' | sh",
                        "grep x y && FOREMAN_REVIEWER=1 pi"):
            self.assertEqual(self.shell(command), core.BLOCK, command)

    def test_reading_codexs_hooks_is_not_changing_them(self):
        for command in ("python3 -m json.tool .codex/hooks.json", "cp .codex/hooks.json /tmp/x",
                        "cp -p ~/.codex/hooks.json /tmp/x", "git add .codex/hooks.json", "git diff .codex/hooks.json",
                        "git rm --cached .codex/hooks.json", "git restore --staged .codex/hooks.json",
                        "git diff .codex/hooks.json > /tmp/h.diff", "git show HEAD:.codex/hooks.json > /tmp/old.json",
                        "git diff --output=/tmp/h.diff .codex/hooks.json", "git diff .codex/hooks.json > h.diff",
                        "git stash list -- .codex/hooks.json", "git stash show -p -- .codex/hooks.json"):
            self.assertIsNone(self.codex(command), command)

    def test_changing_codexs_hooks_stays_refused(self):
        for command in (
                "python3 -m json.tool /tmp/x .codex/hooks.json", "python3 -m json.tool .codex/hooks.json .codex/hooks.json",
                "python3 -m json.tool .codex/hooks.json > .codex/hooks.json", "cp /tmp/x .codex/hooks.json",
                "cp a/.codex/hooks.json %s" % os.path.join(self.root, ".codex"), "cp a/.codex/hooks.json ~/.codex/",
                "cd .codex && cp ../a/.codex/hooks.json hooks.json", "cd .codex && cp ../a/.codex/hooks.json .",
                "cp a/.codex/hooks.json $CODEX_HOME", "cp -t .codex a/.codex/hooks.json", "cp -l .codex/hooks.json /tmp/x",
                "mv .codex/hooks.json /tmp/x", "rm .codex/hooks.json", "git checkout -- .codex/hooks.json",
                "git checkout HEAD~1 .codex/hooks.json", "git restore .codex/hooks.json",
                "git restore -S -W .codex/hooks.json", "git rm .codex/hooks.json", "git mv .codex/hooks.json x",
                "git clean -fdx .codex/hooks.json", "git show HEAD~1:h > .codex/hooks.json",
                "git diff --output=.codex/hooks.json", "git diff --output .codex/hooks.json",
                "git show HEAD:.codex/hooks.json > $F", "git stash push -- .codex/hooks.json",
                "cd .codex && git show HEAD:.codex/hooks.json > hooks.json",
                "cp a/.codex/hooks.json /repo/.code?/", "cp a/.codex/hooks.json ~/{.codex,x}/",
                "cp a/.codex/hooks.json /tmp/$D", "cp a/.codex/hooks.json /repo/.cod*/"):
            self.assertEqual(self.codex(command), "deny", command)

    def test_git_cannot_take_the_other_harnesses_settings_away_either(self):
        self.assertTrue(opencode._switches_off("git rm .opencode/plugins/foreman.ts"))
        self.assertFalse(opencode._switches_off("git add .opencode/plugins/foreman.ts"))
        self.assertTrue(pi.host({}, {}).switches_off("git checkout foreman-off -- .pi/settings.json"))
        self.assertTrue(claude_code.host({}, {}).switches_off("git checkout foreman-off -- .claude/settings.json"))
        for command in ("git rm -rf .opencode/plugins", "git clean -fdx .opencode", "git mv .opencode/plugins x",
                        "git -C . clean -fdx .opencode/"):
            self.assertTrue(opencode._switches_off(command, self.root), command)
        for command in ("git rm .opencode/plugins/mine.ts", "git clean -fdx -e .opencode", "git clean -fdx build",
                        "git mv mine.ts .opencode/plugins", "git rm --cached -r .opencode/plugins"):
            self.assertFalse(opencode._switches_off(command, self.root), command)

    def test_git_writing_a_diff_elsewhere_is_ordinary(self):
        self.assertFalse(claude_code.host({}, {}).switches_off("git diff .claude/settings.json > /tmp/foreman.diff",
                                                               self.root))
        self.assertFalse(opencode._switches_off("git diff opencode.json > foreman.patch", self.root))
        self.assertTrue(opencode._switches_off("git show foreman:x > opencode.json", self.root))
        self.assertFalse(pi.host({}, {}).switches_off("git diff .pi/settings.json > foreman.patch", self.root))


class WhoChoosesTheReviewer(AdapterCase):
    def test_a_nested_harness_cannot_set_it(self):
        for host, command in ((pi.host({}, {}), 'pi -p "/foreman reviewer tiny/model"'),
                              (pi.host({}, {}), "printf '/foreman reviewer default' | pi -p"),
                              (pi.host({}, {}), "pi -p /foreman reviewer tiny/model"),
                              (claude_code.host({}, {}), "claude -p '/foreman:reviewer haiku low'"),
                              (pi.host({}, {}), "pi -p 'hello\n/foreman reviewer tiny/model'"),
                              (pi.host({}, {}), "pi -p <<EOF\n/foreman reviewer tiny/model\nEOF"),
                              (opencode.host({}), "opencode run '/foreman reviewer p/tiny'")):
            out = core.pre_shell(host, command, self.root, "s1", "t1")
            self.assertEqual(out and out["action"], core.BLOCK, command)
            self.assertIn("the user's decision", out["message"])

    def test_showing_it_and_naming_it_stay_free(self):
        for command in ('pi -p "/foreman reviewer"', "pi -p '/foreman reviewer' 2>&1", "pi -p /foreman reviewer && ls",
                        "pi -p /foreman reviewer 2>/dev/null", "pi -p 'explain what /foreman reviewer does'", "git commit --allow-empty -m 'pi: /foreman reviewer x'"):
            self.assertIsNone(core.pre_shell(pi.host({}, {}), command, self.root, "s1", "t1"), command)

    def ask(self, host, args, **more):
        request = dict({"event": "command", "args": args, "cwd": self.root}, **more)
        return neutral.answer(host(request), request)["reply"]

    def test_unattended_nothing_is_saved_and_showing_it_is_free(self):
        for host in (pi.host, opencode.host):
            for args in ("reviewer p/tiny", "reviewer default", "reviewer every-turn on", "reviewer every-turn off"):
                for attended in ({}, {"attended": False}, {"attended": "true"}):
                    self.assertIn("nobody is attending", self.ask(host, args, **attended), args)
            self.assertIn("Foreman's reviewer in", self.ask(host, "reviewer"))
            self.assertFalse(os.path.exists(reviewer._config_path()))
        self.assertIn("nobody is attending", self.ask(pi.host, "reviewer high"))
        self.assertIn("reviewer set", self.ask(opencode.host, "reviewer p/tiny", attended=True))

    def test_claude_codes_prompt_says_who_is_there(self):
        def typed(attended):
            return self.claude("UserPromptSubmit", env={"CLAUDE_CODE_SESSION_ATTENDED": attended},
                               prompt="/foreman:reviewer haiku low")["reason"]
        self.assertIn("nobody is attending", typed("0"))
        self.assertFalse(os.path.exists(reviewer._config_path()))
        self.assertIn("reviewer set", typed("1"))

    @unittest.skipUnless(RUNTIME, "needs bun or node 22.6+")
    def test_opencodes_server_command_cannot_change_it(self):
        r = subprocess.run(RUNTIME + [os.path.join(ROOT, "tests", "opencode_plugin.mjs"), self.root, "review"],
                           capture_output=True, env=dict(os.environ, HOME=self.tmp, USERPROFILE=self.tmp), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = json.loads(r.stdout.decode("utf-8"))
        self.assertIn("nobody is attending", out["unknown"]["error"])
        self.assertNotIn("p/m", out["notSaved"])


class RunsAlone(unittest.TestCase):
    def test_the_opencode_reviewer_tests_load_by_themselves(self):
        with tempfile.TemporaryDirectory() as home:
            r = subprocess.run([sys.executable, "-c", "import test_hosts_opencode_reviewer"], capture_output=True,
                               cwd=os.path.join(ROOT, "tests"), env=dict(os.environ, HOME=home, PYTHONPATH=""))
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
