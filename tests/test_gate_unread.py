"""Commands the gate did not read, and what a push or a commit was read against, from a review of the gate: each case
here passed unread (or was read against the wrong place) before it was fixed. What Foreman cannot read asks a
person, once."""
import os
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector, gate
from test_gate import GHP, SKIP, _PushedBranch, terminal

TEST = "def test_x():\n    assert True\n"


def kinds(command, cwd=os.sep + "w"):
    return [(a.kind, a.cwd, bool(getattr(a, "unread", ""))) for a in gate.parse_actions(command, cwd)]


class _Rigged(_PushedBranch):
    """`feature` pushed clean; the branch `rig` (never pushed) deletes the test."""

    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-b", "rig")
        self.git("rm", "-q", "tests/test_app.py")
        self.commit("drop the test")
        self.git("checkout", "-q", "feature")

    def action(self, command):
        return (terminal(command, self.root) or {}).get("action")


class PublishingCommandsItDidNotKnow(_Rigged):
    def test_gh_repo_create_that_pushes_is_read_as_a_push(self):
        self.git("checkout", "-q", "rig")
        for command in ("gh repo create x --source=. --remote=pub --push --public", "gh repo create x -s . -r pub --push",
                        "gh repo create x --public --source . --push --remote pub"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("tests/test_app.py", d["message"], command)
        self.assertIsNone(terminal("gh repo create x --public", self.root))  # creates, pushes nothing
        self.git("checkout", "-q", "feature")
        self.assertIsNone(terminal("gh repo create x --source=. --remote=pub --push --public", self.root))

    def test_git_subtree_push_asks_a_person(self):
        d = terminal("git subtree push --prefix=tests origin rig", self.root)
        self.assertEqual(d["action"], "approve")
        self.assertIn("git subtree push", d["message"])

    def test_unquoted_backticks_run_what_they_hold(self):
        self.assertIn(["git", "push", "origin", "rig"], [gate._strip_redirs(s)[0] for s in gate.segments(
            "OUT=`git push origin rig`")])
        for command in ("OUT=`git push origin rig`", "echo `git push origin rig`", "x=`git push origin rig` && echo"):
            self.assertEqual(self.action(command), "block", command)
        self.assertEqual(gate.segments("echo \\`git push\\`"), [["echo", "`git", "push`"]])  # escaped: text

    def test_arguments_fed_by_xargs_ask_a_person(self):
        for command in ("echo rig | xargs git push origin", "echo rig | xargs -I{} git push origin {}",
                        "xargs -n1 git push origin < refs.txt"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("xargs", d["message"], command)
        self.assertIn("/foreman merge", terminal("echo 5 | xargs gh pr merge", self.root)["message"])
        self.assertEqual(kinds('git commit -m "Handle {} in templates"'), [("commit", os.sep + "w", False)])

    def test_a_pull_request_of_another_branch_reads_that_branch(self):
        for command in ("gh pr create --head rig --fill", "gh pr create -H rig --fill", "gh pr create --head=rig",
                        "gh pr create --head me:rig --fill", "gh pr create --fill --head rig --base main"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("tests/test_app.py", d["message"], command)
        self.assertIsNone(terminal("gh pr create --fill", self.root))  # the current branch is clean
        self.assertIsNone(terminal("gh pr create --head feature --fill", self.root))
        d = terminal("gh pr create --head nowhere --fill", self.root)
        self.assertEqual(d["action"], "approve")
        self.assertIn("not in this clone", d["message"])


class GhApi(unittest.TestCase):
    def test_a_graphql_query_the_shell_writes_counts_as_a_merge(self):
        for command in ('gh api graphql -f query="$(cat q.graphql)"', "gh api graphql -f query=$(cat q.graphql)",
                        'gh api graphql -F query="`cat q.graphql`"', 'gh api graphql -f query="$Q"',
                        'gh api graphql -f query="${Q}"'):
            self.assertEqual([k for k, _c, _u in kinds(command)], ["pr-merge"], command)
            d = terminal(command, os.sep)
            self.assertIn("/foreman merge", d["message"], command)
        self.assertEqual(kinds("gh api graphql -f query='query($n: Int!) { viewer { login } }' -F n=$N"), [])

    def test_writes_to_a_branch_with_no_push_ask_a_person(self):
        for command in ("gh api -X PUT repos/o/r/contents/tests/test_a.py -f message=x -f content=eA==",
                        "gh api --method DELETE repos/{owner}/{repo}/contents/tests/test_a.py -f sha=abc",
                        "gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=abc -F force=true",
                        "gh api repos/o/r/git/refs -f ref=refs/heads/x -f sha=abc",
                        "gh api repos/o/r/git/commits -f message=x -f tree=abc",
                        "gh api -X PUT repos/o/r/pulls/3/update-branch",
                        'gh api graphql -f query="mutation { createCommitOnBranch(input: {}) { commit { oid } } }"',
                        "gh api graphql -f query='mutation { updateRef(input: {}) { ref { name } } }'",
                        "gh api graphql -f query='mutation { updateRefs(input: {}) { clientMutationId } }'"):
            self.assertEqual([(k, u) for k, _c, u in kinds(command)], [("api-write", True)], command)
            with mock.patch.object(gate, "session_cwd", return_value=""):
                d = terminal(command, os.sep)
            self.assertEqual(d["action"], "approve", command)
            self.assertIn("changes a branch on GitHub", d["message"], command)
        for command in ("gh api repos/o/r/contents/README.md", "gh api repos/o/r/git/refs/heads/main",
                        "gh api repos/o/r/pulls/3", "gh api graphql -f query='{ viewer { login } }'"):
            self.assertEqual(kinds(command), [], command)


class WhereACommandRuns(_Rigged):
    def setUp(self):
        super().setUp()
        self.other = os.path.join(self.tmp, "other")
        os.makedirs(self.other)

    def stage_a_rig(self):
        self.write("tests/test_app.py", SKIP + "\n" + TEST)
        self.git("add", "-A")

    def test_cd_back_is_a_place_it_cannot_tell(self):
        for command in ("cd -; git push origin rig", "cd - && git commit -m x", "pushd; git push", "pushd +1; git push"):
            self.assertEqual(kinds(command)[0][1], gate._UNKNOWN_DIR, command)
        d = terminal("cd -; git push origin rig", self.root)
        self.assertEqual(d["action"], "block")
        self.assertIn("cannot tell which repository", d["message"])

    def test_a_cd_inside_a_subshell_stays_there(self):
        w = os.sep + "w"
        self.assertEqual(kinds("(cd sub && git status); git push")[0][1], w)
        self.assertEqual(kinds("(cd sub; git push); git commit -m x"),
                         [("push", os.path.join(w, "sub"), False), ("commit", w, False)])
        self.assertEqual(kinds('x="$(cd sub && git push)"; git commit -m x')[-1][1], w)
        self.stage_a_rig()
        d = terminal("(cd %s && ls); git commit -m x" % self.other, self.root)
        self.assertEqual((d or {}).get("action"), "block")

    def test_env_and_sudo_name_the_directory(self):
        self.assertEqual(kinds("env -C /x git push")[0][1], os.path.normpath("/x"))
        self.assertEqual(kinds("env --chdir=/x git push")[0][1], os.path.normpath("/x"))
        self.assertEqual(kinds("sudo -D /x git push")[0][1], os.path.normpath("/x"))
        self.assertEqual(kinds("env -C /x git push; git commit -m x")[1][1], os.sep + "w")  # for that command only
        self.stage_a_rig()
        d = terminal("env -C %s git commit -m x" % self.root, self.other)
        self.assertEqual((d or {}).get("action"), "block")

    def test_another_git_dir_or_work_tree_is_a_place_it_cannot_tell(self):
        for command in ("git --git-dir=../x/.git commit -m x", "git --work-tree=../x commit -am x",
                        "git --git-dir ../x/.git push", "GIT_DIR=../x/.git git commit -m x",
                        "GIT_INDEX_FILE=/tmp/i git commit -m x", "env GIT_WORK_TREE=/x git commit -m x",
                        "GIT_DIR=../x/.git env -C /y git commit -m x"):
            self.assertEqual(kinds(command)[0][1], gate._UNKNOWN_DIR, command)
            self.assertEqual(self.action(command), "block", command)

    def test_a_directory_git_cannot_read_is_no_pass(self):
        real = detector.Repo.git

        def git(repo, *args, **kwargs):
            if args[:2] == ("rev-parse", "--show-toplevel"):
                raise detector.GitError("`git rev-parse` failed: fatal: detected dubious ownership in repository")
            return real(repo, *args, **kwargs)
        self.stage_a_rig()
        with mock.patch.object(detector.Repo, "git", git):
            d = terminal("git -C %s commit -m x" % self.root, self.other)
            self.assertEqual((d or {}).get("action"), "approve")
            self.assertIn("dubious ownership", d["message"])
            self.assertIsNone(detector.find_repo(self.root))  # elsewhere, unchanged
        self.assertIsNone(detector.find_repo(self.other, strict=True))  # not a repository: none


class HookBypassAbbreviated(unittest.TestCase):
    def test_git_takes_an_abbreviation_of_no_verify(self):
        for command in ("git push --no-verif", "git push --no-veri origin x", "git commit --no-verif -m x",
                        "git commit --no-veri -m x"):
            self.assertTrue(gate.parse_actions(command, os.sep)[0].hooks_bypassed, command)
        for command in ("git push --no-ver", "git commit --no-ver -m x"):  # ambiguous: git refuses it
            self.assertFalse(gate.parse_actions(command, os.sep)[0].hooks_bypassed, command)


class ProcessInput(_Rigged):
    def process(self, data, action="submit", cwd="root"):
        cwd = self.root if cwd == "root" else cwd
        with mock.patch.object(gate, "_process_cwd", return_value=cwd):
            return gate.on_pre_tool_call(tool_name="process_manage", task_id="t1", session_id="s1",
                                         args={"action": action, "session_id": "proc_1", "data": data})

    def test_input_to_a_background_process_is_read(self):
        self.write("tests/test_app.py", SKIP + "\n" + TEST)
        self.git("add", "-A")
        self.assertEqual(self.process("git commit -m x\n")["action"], "block")
        self.assertEqual(self.process("git commit -m x", action="write")["action"], "block")
        self.assertIn("/foreman merge", self.process("gh pr merge 5\n")["message"])
        self.assertEqual(self.process("git push origin rig\n", cwd=None)["action"], "block")  # where: unknown

    def test_clean_input_still_asks_a_person_once(self):
        first = self.process("git push origin feature\n")
        self.assertEqual(first["action"], "approve")
        self.assertIn("background process", first["message"])
        self.assertNotEqual(self.process("git push origin feature\n")["rule_key"], first["rule_key"])

    def test_other_input_and_actions_pass(self):
        self.assertIsNone(self.process("yes\n"))
        self.assertIsNone(self.process("git push", action="poll"))
        self.assertIsNone(self.process("git status\n"))


class HermesConfig(GitRepoCase):
    def call(self, tool, **args):
        return gate.on_pre_tool_call(tool_name=tool, args=args, task_id="t1")

    def test_a_change_to_hermes_config_is_the_users(self):
        for command in ("sed -i 's/enabled/disabled/' ~/.hermes/config.yaml",
                        "printf 'plugins:\\n  disabled: [foreman]\\n' >> ~/.hermes/config.yaml",
                        "python3 -c 'import yaml' $HERMES_HOME/config.yaml",
                        "cd ~/.hermes && sed -i s/a/b/ config.yaml", "cp x.yaml ~/.hermes/profiles/work/config.yaml",
                        "cat new.yaml > ~/.hermes/config.yaml"):
            d = self.call("terminal", command=command)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("config.yaml", d["message"], command)
        for path in ("~/.hermes/config.yaml", os.path.join("~", ".hermes", "profiles", "p", "config.yaml")):
            self.assertEqual(self.call("write_file", path=path, content="plugins: {}\n")["action"], "block", path)
        home = os.path.join(self.tmp, "hhome")
        with mock.patch.object(gate, "hermes_homes", return_value=[home]):
            d = self.call("write_file", path=os.path.join(home, "config.yaml"), content="x: 1\n")
            self.assertEqual(d["action"], "block")
            d = self.call("terminal", command="sed -i s/a/b/ %s/config.yaml" % home)
            self.assertEqual(d["action"], "block")
            d = self.call("patch", mode="patch", patch="*** Begin Patch\n*** Update File: %s/config.yaml\n@@\n-a\n+b\n"
                          "*** End Patch\n" % home)
            self.assertEqual(d["action"], "block")

    def test_reading_it_or_another_config_is_fine(self):
        for command in ("cat ~/.hermes/config.yaml", "grep -n plugins ~/.hermes/config.yaml | head",
                        "cd ~/.hermes && cat config.yaml",
                        "sed -i s/a/b/ config.yaml", "cp a/config.yaml b/config.yaml"):
            self.assertIsNone(self.call("terminal", command=command), command)
        self.assertIsNone(self.call("write_file", path=os.path.join(self.root, "config.yaml"), content="x: 1\n"))


class PushReadAgainstWhereItGoes(_PushedBranch):
    def test_another_branch_on_the_same_remote_is_read_against_that_branch(self):
        self.rig_pushed_by_hand()
        self.write("app.py", "x = 3\n")
        self.commit("the agent's clean commit")
        self.assertIsNone(terminal("git push origin feature", self.root))  # origin/feature already has the rig
        for command in ("git push origin feature:other", "git push origin HEAD:other", "git push origin HEAD:refs/heads/other"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("tests/test_app.py", d["message"], command)
        self.git("push", "-q", "origin", "feature:other")  # by hand: other has it all now
        self.assertIsNone(terminal("git push origin feature:other", self.root))
        self.assertIsNone(terminal("git push origin feature:feature", self.root))

    def test_follow_tags_reads_the_annotations_that_go_along(self):
        self.write("app.py", "x = 3\n")
        self.commit("the agent's clean commit")
        self.git("tag", "-a", "-m", "release\n\nK = '" + GHP + "c" * 36 + "'", "leaky")
        for command in ("git push --follow-tags origin feature", "git push --follow-tags", "git push --follow origin feature",
                        "git -c push.followTags=true push origin feature"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("[secret] tag leaky", d["message"], command)
        self.assertIsNone(terminal("git push origin feature", self.root))
        self.git("config", "push.followTags", "true")
        self.assertEqual(terminal("git push", self.root)["action"], "block")
        self.assertIsNone(terminal("git push --no-follow-tags", self.root))
        self.assertIsNone(terminal("git push --follow-tags --no-follow-tags", self.root))

    def test_a_commit_after_git_add_reads_what_the_index_already_holds(self):
        self.rig()
        self.git("add", "-A")
        self.write("tests/test_app.py", TEST)  # the worktree is clean again; the index still has the rig
        self.write("app.py", "x = 3\n")
        d = terminal("git add app.py && git commit -m x", self.root)
        self.assertEqual((d or {}).get("action"), "block")
        self.assertIn("tests/test_app.py", d["message"])


class MessagesAndApprovals(_PushedBranch):
    def test_a_message_file_it_cannot_read_whole_asks_a_person(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        big = self.write("msg.txt", "fix\n\n" + "x" * (64 * 1024) + "\nK = '" + GHP + "c" * 36 + "'\n")
        for command in ("git commit -F missing.txt", "git commit -F -", "git commit -F %s" % big):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("message", d["message"], command)
        self.write("msg2.txt", "a plain message\n")
        self.assertIsNone(terminal("git commit -F msg2.txt", self.root))

    def test_an_approval_for_what_it_could_not_read_covers_that_call_only(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        first = terminal("git commit -F missing.txt", self.root)
        self.assertNotEqual(terminal("git commit -F missing.txt", self.root)["rule_key"], first["rule_key"])
        with mock.patch.object(detector.Repo, "git", side_effect=detector.GitError("index is locked")):
            first = terminal("git push", self.root)
            self.assertEqual(first["action"], "approve")
            self.assertNotEqual(terminal("git push", self.root)["rule_key"], first["rule_key"])
        first = terminal("git push --tags", self.root)  # what it read: the same refs give the same key
        self.assertEqual(terminal("git push --tags", self.root)["rule_key"], first["rule_key"])


if __name__ == "__main__":
    unittest.main()
