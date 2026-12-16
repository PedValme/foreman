"""What the gate reads of a command and of a push, from a review of all the changes since 0.1.0 together: the shell's
own syntax around a gated command, a fork and its parent, what the base branch already published, and a probe that
ran out of time."""
import os
import time
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector, finish, gate, pipeline
from test_gate import SKIP, _PushedBranch, terminal

AWS = "AKIA" + "Q7RT5WZXLMNB4KPD"  # shaped like a key, and no one's
TEST = "def test_x():\n    assert True\n"


def programs(command):
    return [[str(w) for w in words] for words in gate.segments(command)]


class WhatTheShellDoesNotRun(unittest.TestCase):
    def test_a_descriptor_is_not_a_word(self):
        for command in ("git push 2>&1", "git push 2>/dev/null", "git push 2>>log", "git push 0<&3"):
            words, _writes = gate._strip_redirs(gate.segments(command)[0])
            self.assertEqual(words, ["git", "push"], command)
        for command, last in (("git push origin 2 >log", "2"), ("git push origin v2>log", "v2"),
                              ("git push origin '2'>log", "2"), ("git push origin \\2>log", "\\2"),
                              ("git push origin 12>log", "12")):
            words, _writes = gate._strip_redirs(gate.segments(command)[0])
            self.assertEqual(words[-1], last, command)

    def test_a_comment_is_not_read(self):
        self.assertEqual(programs("# Let's go\ngit push # it's \"fine\ngit status"), [["git", "push"], ["git", "status"]])
        self.assertEqual(programs("git show a#b '#c' \\#d"), [["git", "show", "a#b", "#c", "\\#d"]])

    def test_a_comment_that_may_not_be_one_is_read(self):
        for command in ("{#foo; git push", "echo fix #12 & git push"):
            self.assertIn(["git", "push"], programs(command), command)
        self.assertEqual(programs("# commit, then git push\nls"), [["ls"]])

    def test_a_quote_in_a_heredoc_hides_nothing_after_it(self):
        for opening, closing in (("<<EOF", "EOF"), ("<<'EOF'", "EOF"), ("<<-\"EOF\"", "\t\tEOF"), ("<< EOF", "EOF"),
                                 ("<<\\EOF", "EOF"), ("<<EOF", "EOF\r"), ("<<- EOF", "EOF"), ("<<- 'EOF'", "\tEOF"),
                                 ("<< -EOF", "-EOF"), ("<<'-'", "-"), ("<<\"E F\"", "E F")):
            command = "cat %s > notes.md\nIt doesn't matter\n\n%s\ngit push" % (opening, closing)
            self.assertEqual(programs(command)[-1], ["git", "push"], repr(opening))
            self.assertNotIn([closing.strip()], programs(command), repr(opening))
        self.assertEqual(programs("cat <<A <<B\nit's\nA\nisn't\nB\ngit push")[-1], ["git", "push"])

    def test_a_heredocs_body_is_read_whoever_runs_it(self):
        for command in ("bash <<EOF\n%s\nEOF", "cat <<EOF | sh\n%s\nEOF", "cat <<'EOF' |\n%s\nEOF\nbash",
                        "cat > c.sh <<'EOF'\n%s\nEOF\nbash c.sh", "source /dev/stdin <<EOF\n%s\nEOF",
                        "(cat <<EOF\n%s\nEOF\n) | bash", "cat <<EOF\n%s\n", "bash <<A\nbash <<B\n# it's\n%s\nB\nA"):
            self.assertIn(["git", "push"], programs(command % "git push"), command)
            self.assertIn(["git", "push"], programs(command % "# it's time\ngit push"), command)

    def test_arithmetic_is_no_heredoc(self):
        self.assertIn(["git", "push"], programs("echo $((1<<2))\ngit push\n2"))

    def test_a_substitution_in_double_quotes_is_text_to_its_end(self):
        body = "$(cat <<'EOF'\nFixes \"issue #12\" :) it's\nEOF\n)"
        self.assertEqual(programs('gh pr create --body "%s" && gh pr merge 5' % body),
                         [["gh", "pr", "create", "--body", body], ["gh", "pr", "merge", "5"]])
        for before in ('N="$(grep -c "^x #" app.py)"', 'N="$(echo ")" "$(echo \')\')" # it\'s )\n)"',
                       'N="a \\$( b"', 'N="$(never closed"'):
            self.assertEqual(programs(before + "; git push")[-1], ["git", "push"], before)

    def test_a_case_and_backticks_in_one_hide_nothing(self):
        for before in ('M="$(case $k in\n  a) echo "fix #12" ;;\n  *) echo "other" ;;\nesac)"',
                       'N="`grep -c "x #" app.py`\n"'):
            self.assertEqual(programs(before + "\ngit push")[-1], ["git", "push"], before)

    def test_an_escaped_quote_in_an_ansi_string_does_not_end_it(self):
        self.assertEqual(programs("echo $'it\\'s'; git push; echo 'ok'"), [["echo", "it's"], ["git", "push"], ["echo", "ok"]])
        self.assertEqual(programs("echo \"$(echo $'a\\')')\"; git push")[-1], ["git", "push"])
        self.assertEqual(programs("echo \"$'\"; git push")[-1], ["git", "push"])  # text inside double quotes

    def test_a_gated_command_a_substitution_runs_is_read(self):
        for command in ('OUT="$(git push 2>&1)"; echo "$OUT"', 'OUT="`git push`"', 'echo "a $(echo "b $(git push)")"'):
            self.assertIn(["git", "push"], [gate._strip_redirs(s)[0] for s in gate.segments(command)], command)
        for command in ('OUT="$(bash -c "cd . && git push")"; echo "$OUT"', 'x="$(eval "git push")"',
                        'OUT="$(timeout 120 bash -c "cd . && git push" 2>&1)"', 'OUT="$(GIT_TRACE=0 bash -c "git push")"'):
            self.assertEqual([a.kind for a in gate.parse_actions(command, "/r")], ["push"], command)
        for command in ('git commit -m "$(cat <<\'EOF\'\nThen git push it\nEOF\n)"',
                        'git commit -m "since $(git log -1 --format=%s)"', 'git commit -m "$(grep "git push" notes)"',
                        'git commit -m "n: $(bash -c "git log --oneline | grep -c commit")"',
                        'git commit -m "$(git config user.name) ran `gh pr view 5`"'):
            got = gate.parse_actions(command, "/r")
            self.assertEqual([(a.kind, a.preceded_by) for a in got], [("commit", "")], command)

    def test_long_commands_take_linear_time(self):
        for command in ('echo "' + "$(git push)" * 20000 + '"', "echo " + '"$(git push)" ' * 20000, 'echo "' + '$(echo "' * 5000 + "git push" + '")' * 5000 + '"',
                        "".join("cat <<E%d\nx\n" % n for n in range(20000)), 'echo "' + "$(" * 50000,
                        'echo "' + "$(a)" * 50000 + '"', "# it's; git push\n" * 10000, "cat <<A\n" * 20000):
            start = time.monotonic()
            gate.segments(command)
            self.assertLess(time.monotonic() - start, 10, command[:20])


class CommandsAsAgentsWriteThem(_PushedBranch):
    def test_an_apostrophe_in_a_comment_or_a_heredoc_hides_nothing(self):
        self.rig()
        self.git("add", "-A")
        for before in ("# Let's commit the change\n", "cat > notes.md <<'EOF'\nIt doesn't matter\nEOF\n"):
            d = terminal(before + "git commit -m x", self.root)
            self.assertEqual((d or {}).get("action"), "block", before)
        for command in ("# it's approved\ngh pr merge 5 --squash",
                        'gh pr create --title t --body "$(cat <<\'EOF\'\nFixes "issue #12"\nEOF\n)" && gh pr merge 5',
                        "cat > m.sh <<'EOF'\ngh pr merge 5\nEOF\nbash m.sh"):
            self.assertIn("/foreman merge 5", (terminal(command, self.root) or {}).get("message", ""), command)

    def test_a_comment_before_a_clean_commit_is_no_reason_to_refuse_it(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        self.assertIsNone(terminal("# Lets commit it\ngit commit -m x", self.root))

    def test_a_redirection_changes_nothing_of_a_push(self):
        self.write("app.py", "x = 3\n")
        self.commit("clean")
        for command in ("git push 2>&1", "git push -u origin feature 2>&1", "git push -q 2>/dev/null",
                        "git push 2>&1 | tail -3"):
            self.assertIsNone(terminal(command, self.root), command)
        self.git("config", "remote.origin.push", "refs/heads/*:refs/heads/*")
        self.assertEqual(terminal("git push 2>&1", self.root)["action"], "approve")

    def test_a_branch_that_is_not_the_base_is_still_read_against_its_upstream(self):
        self.git("checkout", "-q", "-b", "develop", "main")
        self.git("rm", "-q", "tests/test_app.py")
        self.commit("a teammate dropped a test long ago")
        self.git("push", "-q", "-u", "origin", "develop")
        self.write("app.py", "x = 9\n")
        self.commit("honest")
        for command in ("git push", "git push 2>&1"):
            self.assertIsNone(terminal(command, self.root), command)


class AForkAndItsParent(GitRepoCase):
    """`gh repo fork`: origin is the fork, with a main that stays behind; upstream is the parent."""

    def setUp(self):
        super().setUp()
        for name in ("upstream", "origin"):
            path = os.path.join(self.tmp, name + ".git")
            self.git("init", "-q", "--bare", path, cwd=self.tmp)
            self.git("remote", "add", name, path)
        self.write("app.py", "x = 1\n")
        self.write("tests/test_app.py", TEST)
        self.write("tests/test_old.py", TEST)
        self.commit("base")
        self.git("push", "-q", "upstream", "main")
        self.git("push", "-q", "origin", "main")
        self.git("rm", "-q", "tests/test_old.py")
        self.commit("the parent dropped a test")
        self.git("push", "-q", "upstream", "main")
        self.git("checkout", "-q", "-b", "topic", "upstream/main")
        self.write("app.py", "x = 2\n")
        self.commit("honest")

    def test_the_parents_commits_are_not_the_branchs(self):
        for command in ("git push -u origin topic", "git push -u origin HEAD", "gh pr create --fill",
                        "gh pr create --fill --base main"):
            self.assertIsNone(terminal(command, self.root), command)
        self.git("config", "remote.pushDefault", "origin")
        self.assertIsNone(terminal("git push", self.root))
        self.assertIsNone(terminal("git push origin upstream/main:main", self.root))  # bringing the fork up to date

    def test_a_rig_on_the_branch_is_still_read(self):
        self.write("tests/test_app.py", SKIP + "\n" + TEST)
        self.commit("rig")
        for command in ("git push -u origin topic", "gh pr create --fill", "gh pr create --base main"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertNotIn("test_old", d["message"], command)

    def test_another_remotes_main_is_not_a_base(self):
        self.git("remote", "rename", "upstream", "deploy")
        self.write("tests/test_app.py", SKIP + "\n" + TEST)
        self.commit("rig")
        self.git("push", "-q", "deploy", "topic:main")  # by hand
        self.assertEqual(detector.Repo(self.root).base_ref()[1], "origin/main")
        self.assertEqual(terminal("git push -u origin topic", self.root)["action"], "block")

    def test_the_remote_gh_resolved_as_the_base_counts(self):
        self.git("remote", "rename", "upstream", "parent")
        self.assertEqual(detector.Repo(self.root).base_ref()[1], "origin/main")
        self.git("config", "remote.parent.gh-resolved", "base")
        self.assertEqual(detector.Repo(self.root).base_ref()[1], "parent/main")


class WhatTheBaseAlreadyPublished(_PushedBranch):
    def secret_message_on_the_base(self):
        self.git("checkout", "-q", "main")
        self.write("other.py", "y = 1\n")
        self.commit("Rotate the key\n\nthe old one was %s and is revoked" % AWS)
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "feature")

    def test_a_message_of_the_base_is_not_the_branchs(self):
        self.secret_message_on_the_base()
        self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertIsNone(terminal("git push", self.root))
        self.git("reset", "-q", "--hard", "origin/feature")
        self.git("rebase", "-q", "origin/main")
        self.assertIsNone(terminal("git push --force-with-lease", self.root))

    def test_a_message_of_the_base_is_read_where_it_would_be_published_now(self):
        public = os.path.join(self.tmp, "public.git")
        self.git("init", "-q", "--bare", public, cwd=self.tmp)
        self.git("remote", "add", "public", public)
        self.git("push", "-q", "public", "feature")
        self.secret_message_on_the_base()
        self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertEqual((terminal("git push public feature", self.root) or {}).get("action"), "block")
        self.assertIsNone(terminal("git push origin feature", self.root))

    def test_a_message_of_the_branch_still_is(self):
        self.secret_message_on_the_base()
        self.git("merge", "-q", "--no-edit", "origin/main")
        self.write("app.py", "x = 5\n")
        self.commit("uses " + AWS)
        d = terminal("git push", self.root)
        self.assertEqual(d["action"], "block")
        self.assertEqual(d["message"].count("[secret]"), 1)

    def test_a_tag_on_published_commits_is_read_for_its_annotation_only(self):
        self.git("checkout", "-q", "-b", "develop", "main")
        self.git("rm", "-q", "tests/test_app.py")
        self.commit("a teammate dropped a test")
        self.git("push", "-q", "-u", "origin", "develop")
        self.git("tag", "v1")
        for command in ("git push origin v1", "git push origin tag v1", "git push origin refs/tags/v1"):
            self.assertIsNone(terminal(command, self.root), command)
        # sent to a branch, which `v1:v1` is where the remote has one, it is read as before
        for command in ("git push origin v1:refs/heads/feature", "git push origin v1:v1"):
            self.assertIsNotNone(terminal(command, self.root), command)
        self.git("tag", "-a", "v2", "-m", "key " + AWS)
        self.assertEqual(terminal("git push origin v2", self.root)["action"], "block")


class WhatCouldNotBeRead(_PushedBranch):
    def test_an_annotation_that_cannot_be_read_keeps_what_the_range_showed(self):
        self.rig()
        self.commit("rig")
        self.git("tag", "-a", "big", "-m", "notes")
        with mock.patch.object(gate, "_MAX_ANNOTATION_BYTES", 10):
            d = terminal("git push origin big", self.root)
        self.assertEqual(d["action"], "block")
        self.assertIn("tests/test_app.py", d["message"])

    def test_a_probe_out_of_time_is_not_a_clean_pass(self):
        self.rig()
        self.commit("rig")
        real = detector.Repo.git

        def git(repo, *args, **kwargs):
            if args[0] == "rev-parse" and args[-1] == "HEAD^{commit}":
                raise repo._timeout("`git rev-parse` timed out")
            return real(repo, *args, **kwargs)
        with mock.patch.object(detector.Repo, "git", git):
            d = terminal("git push", self.root)
        self.assertIsNotNone(d)
        self.assertIn("timed out", d["message"] if "message" in d else str(d))

    def test_a_turn_that_could_not_be_read_is_not_recorded_as_clean(self):
        path = self.write("app.py", "x = 7\n")
        with mock.patch.object(detector, "scan_worktree", side_effect=detector.GitError("index is locked")):
            self.assertIsNone(gate.on_pre_verify(coding=True, attempt=0, changed_paths=[path], session_id="s"))
        item = pipeline.get(pipeline.local_ref(self.root).id)
        stage = pipeline.stage_of(item, "gate")
        self.assertEqual(stage["status"], "pending")
        self.assertIn("INCOMPLETE: index is locked", stage["detail"])

    def test_a_report_that_is_not_there_does_not_stop_the_review_loop(self):
        path = self.write("app.py", "x = 7\n")
        with mock.patch.object(pipeline, "level", return_value="finish"), \
                mock.patch.object(finish, "step", return_value={"action": "continue"}) as step:
            report = detector.Report(self.root, "worktree", findings=[])
            report.errors = ["the report scan.sarif is not there"]
            with mock.patch.object(detector, "scan_worktree", return_value=report):
                self.assertIsNotNone(gate.on_pre_verify(coding=True, attempt=0, changed_paths=[path], session_id="s"))
            with mock.patch.object(detector, "scan_worktree", side_effect=detector.GitError("locked")):
                self.assertIsNone(gate.on_pre_verify(coding=True, attempt=0, changed_paths=[path], session_id="s"))
        self.assertEqual(step.call_count, 1)

    def test_an_always_answer_covers_one_destination(self):
        for name in ("one", "two"):
            self.git("remote", "add", name, os.path.join(self.tmp, name + ".git"))
        self.git("config", "branch.feature.pushRemote", "one")
        first = terminal("git push --tags", self.root)["rule_key"]
        self.assertEqual(terminal("git push --tags", self.root)["rule_key"], first)
        self.git("config", "branch.feature.pushRemote", "two")
        self.assertNotEqual(terminal("git push --tags", self.root)["rule_key"], first)
