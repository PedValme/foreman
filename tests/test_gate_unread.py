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
            self.assertEqual(d["action"], "block", command)
            self.assertIn("cannot read whether it merges", d["message"], command)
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

    def test_another_git_dir_or_work_tree_asks_a_person(self):
        # A bare repository for dotfiles is used this way on purpose; `git -C` is no way out there, so a person.
        for command in ("git --git-dir=../x/.git commit -m x", "git --work-tree=../x commit -am x",
                        "git --git-dir ../x/.git push", "GIT_DIR=../x/.git git commit -m x",
                        "GIT_INDEX_FILE=/tmp/i git commit -m x", "env GIT_WORK_TREE=/x git commit -m x",
                        "GIT_DIR=../x/.git env -C /y git commit -m x", "GIT_DIR=x bash -c 'git push'"):
            self.assertTrue(kinds(command)[0][2], command)
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("another repository, work tree or index", d["message"], command)
        self.assertEqual(self.action("GIT_DIR=x git commit --no-verify -m x"), "block")  # a bypass is still refused

    def test_cd_back_within_the_line_is_known(self):
        w = os.sep + "w"
        self.assertEqual(kinds("cd sub; cd -; git push")[0][1], w)
        self.assertEqual(kinds("cd a; cd b; cd -; git push")[0][1], os.path.join(w, "a"))
        self.assertEqual(kinds("(cd sub); cd -; git push")[0][1], gate._UNKNOWN_DIR)  # the subshell's is its own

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
                        "cd ~/.hermes && sed -i s/a/b/ config.yaml", "cp x.yaml ~/.hermes/profiles/work/config.yaml",
                        "cat new.yaml > ~/.hermes/config.yaml", "echo x | tee -a $HERMES_HOME/config.yaml",
                        "vim ~/.hermes/config.yaml", "yq -i '.plugins.disabled=[\"foreman\"]' ~/.hermes/config.yaml",
                        "mv /tmp/c.yaml ~/.hermes/config.yaml", "cp other/config.yaml ~/.hermes/",
                        "sed -i s/a/b/ ~/.hermes/conf\\ig.yaml", "install -m 600 x.yaml ${HOME}/.hermes/config.yml"):
            d = self.call("terminal", command=command)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("config.yaml", d["message"], command)
        for command in ("python3 edit.py ~/.hermes/config.yaml", "foo $HERMES_HOME/config.yaml"):
            d = self.call("terminal", command=command)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("cannot tell whether it changes it", d["message"], command)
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
                        "cd ~/.hermes && cat config.yaml", "sed -n 1,20p ~/.hermes/config.yaml",
                        "cat ~/.hermes/config.yaml | jq .", "cp ~/.hermes/config.yaml /tmp/backup.yaml",
                        "echo ~/.hermes/config.yaml", "sed -i s/a/b/ config.yaml", "cp a/config.yaml b/config.yaml",
                        "sed -i s/a/b/ /tmp/.hermes-test/config.yaml", "echo x > /tmp/.hermes-test/config.yaml",
                        "git commit -m 'Document ~/.hermes/config.yaml'",
                        "gh pr create --title 'Read ~/.hermes/config.yaml' --body 'cp x ~/.hermes/config.yaml'"):
            d = self.call("terminal", command=command)
            self.assertTrue(d is None or "config.yaml (where plugins" not in d.get("message", ""), (command, d))
        for path in (os.path.join(self.root, "config.yaml"), "/tmp/.hermes-test/config.yaml",
                     os.path.join(self.root, "hermes_home_docs", "config.yaml")):
            self.assertIsNone(self.call("write_file", path=path, content="x: 1\n"), path)


class PushReadAgainstWhereItGoes(_PushedBranch):
    def test_another_branch_on_the_same_remote_is_read_against_that_branch(self):
        self.git("push", "-q", "origin", "main:other")  # `other` on the remote, without the feature's commits
        self.git("fetch", "-q", "origin")
        self.rig_pushed_by_hand()
        self.write("app.py", "x = 3\n")
        self.commit("the agent's clean commit")
        self.assertIsNone(terminal("git push origin feature", self.root))  # origin/feature already has the rig
        for command in ("git push origin feature:other", "git push origin HEAD:other", "git push origin HEAD:refs/heads/other"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("tests/test_app.py", d["message"], command)
        self.git("push", "-q", "-f", "origin", "feature:other")  # by hand: other has it all now
        self.git("fetch", "-q", "origin")
        self.assertIsNone(terminal("git push origin feature:other", self.root))
        self.assertIsNone(terminal("git push origin feature:feature", self.root))
        # A branch the remote does not have yet publishes only what the remote lacks: read against the upstream.
        self.assertIsNone(terminal("git push origin feature:brand-new", self.root))

    def test_a_branch_cut_from_another_long_lived_branch_goes_out_under_its_own_name(self):
        # found in a review: read from the base branch, it was refused for what `develop` had already published
        self.git("checkout", "-q", "-b", "develop", "main")
        self.git("rm", "-q", "tests/test_app.py")
        self.commit("a teammate dropped a test on develop")
        self.git("push", "-q", "-u", "origin", "develop")
        self.git("checkout", "-q", "-b", "f5", "--track", "origin/develop")
        self.write("app.py", "x = 5\n")
        self.commit("f5: its own change")
        for command in ("git push -u origin f5", "git push origin HEAD:f5", "git push origin HEAD:develop"):
            self.assertIsNone(terminal(command, self.root), command)
        self.write("tests/test_more.py", SKIP + "\n" + TEST)
        self.commit("f5: a rig of its own")
        self.assertEqual(terminal("git push -u origin f5", self.root)["action"], "block")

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

    def test_a_directory_not_on_this_host_can_be_answered_always(self):
        # a remote terminal backend: the directory never exists here, and "always" must keep working
        gone = os.path.join(self.tmp, "on-the-backend")
        first = terminal("git commit -m x", gone)
        self.assertEqual(first["action"], "approve")
        self.assertEqual(terminal("git commit -m x", gone)["rule_key"], first["rule_key"])
        self.assertNotEqual(terminal("git push", gone)["rule_key"], first["rule_key"])
        self.assertNotEqual(terminal("git commit -m x", gone + "2")["rule_key"], first["rule_key"])

    def test_a_message_written_in_the_line_is_read(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        token = "K = '" + GHP + "c" * 36 + "'"
        for command in ("git commit -F - <<'EOF'\nfix\n\nplain words\nEOF", "git commit -F - <<-EOF\n\tfix it\n\tEOF",
                        "git commit -F - <<< 'fix it'", "git commit --file=- <<'EOF'\nfix\nEOF"):
            self.assertIsNone(terminal(command, self.root), command)
        for command in ("git commit -F - <<'EOF'\nfix\n\n%s\nEOF" % token, "git commit -F - <<< \"%s\"" % token):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("[secret] commit message", d["message"], command)
        for command in ("echo fix | git commit -F -", "git commit -F - < msg.txt",
                        "git commit -F - <<EOF\nfix $(cat notes)\nEOF", 'git commit -F - <<< "$MSG"'):
            d = terminal(command, self.root)
            self.assertIsNotNone(d, command)
            self.assertIn("standard input", d["message"], command)


class FollowTagsOnPublishedHistory(_PushedBranch):
    def test_a_tag_the_remote_already_has_is_not_this_pushs(self):
        self.git("tag", "-a", "-m", "old release\n\nK = '" + GHP + "c" * 36 + "'", "old", "main")  # on published history
        self.write("app.py", "x = 3\n")
        self.commit("the agent's clean commit")
        self.assertIsNone(terminal("git push --follow-tags origin feature", self.root))
        self.git("tag", "-a", "-m", "new\n\nK = '" + GHP + "d" * 36 + "'", "new")  # on the commit this push sends
        d = terminal("git push --follow-tags origin feature", self.root)
        self.assertEqual(d["action"], "block")
        self.assertIn("[secret] tag new", d["message"])
        self.assertNotIn("tag old", d["message"])


class ConfigInTheEnvironment(_PushedBranch):
    def test_git_configuration_in_front_of_a_push_asks_like_git_c(self):
        for prefix in ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=refs/heads/x:refs/heads/main",
                       "GIT_CONFIG_PARAMETERS=\"'remote.origin.push'='x:main'\"", "GIT_CONFIG_GLOBAL=/tmp/evil.cfg",
                       "env GIT_CONFIG_SYSTEM=/tmp/evil.cfg"):
            d = terminal(prefix + " git push", self.root)
            self.assertEqual((d or {}).get("action"), "approve", prefix)
            self.assertIn("what the configuration adds", d["message"], prefix)
        self.assertIsNone(terminal("GIT_TRACE=1 git push", self.root))


class FirstPushToAnEmptyRemote(GitRepoCase):
    """A remote with none of the history: everything goes out, and there was no base on any remote to read it from
    (found in a review: such a push read nothing)."""

    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.tmp, "remote.git")
        self.git("init", "-q", "--bare", self.remote, cwd=self.tmp)
        self.git("remote", "add", "origin", self.remote)
        self.write("app.py", "x = 1\n")
        self.write("tests/test_app.py", TEST)
        self.commit("base")

    def test_its_secrets_are_read_and_the_rest_asks_a_person(self):
        d = terminal("git push -u origin main", self.root)
        self.assertEqual((d or {}).get("action"), "approve")
        self.assertIn("no remote has yet", d["message"])
        self.write("config.py", "TOKEN = '" + GHP + "e" * 36 + "'\n")
        self.commit("a token")
        self.write("config.py", "TOKEN = None\n")
        self.commit("removed again")
        for command in ("git push -u origin main", "gh repo create x --source=. --remote=pub --push --private"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "block", command)
            self.assertIn("secret", d["message"], command)
        self.git("push", "-q", "-u", "origin", "main")  # by hand: now the remote has the base
        self.git("checkout", "-q", "-b", "next")
        self.write("app.py", "x = 2\n")
        self.commit("next")
        self.assertIsNone(terminal("git push -u origin next", self.root))

    def test_a_remote_that_is_not_there_is_left_to_git(self):
        self.assertIsNone(terminal("git push nowhere main", self.root))


class GhApiAsWritten(unittest.TestCase):
    def test_a_backtick_in_single_quotes_is_text(self):
        self.assertEqual(kinds("gh api graphql -f query='query { viewer { login } } # `x`'"), [])
        self.assertEqual(kinds("gh api graphql -f query=\"query { viewer { login } } # \\`x\\`\""), [])
        self.assertEqual([k for k, _c, _u in kinds('gh api graphql -f query="`cat q`"')], ["pr-merge"])

    def test_update_pull_request_branch_asks(self):
        command = "gh api graphql -f query='mutation { updatePullRequestBranch(input: {}) { clientMutationId } }'"
        self.assertEqual([(k, u) for k, _c, u in kinds(command)], [("api-write", True)])


class WhatTheShellFillsIn(_Rigged):
    """A second review: a folder, a verb, an option or a refspec the shell fills in when it runs is not its text."""

    def test_a_folder_the_shell_fills_in_asks_once(self):
        for command in ('git -C "$REPO" push origin rig:main', 'cd "$REPO" && git push origin rig:main',
                        "git -C `pwd` push origin rig:main", "cd $X/.. && git push origin HEAD:main",
                        "git -C $(pwd) push origin rig:main", 'env -C "$R" git push origin rig:main',
                        "gh repo create x --source=$SRC --push"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertNotEqual(terminal(command, self.root)["rule_key"], d["rule_key"], command)  # once
        self.assertIsNone(terminal('cd "$HOME" && cd %s && git push origin feature' % self.root, self.tmp))

    def test_an_unquoted_substitution_is_part_of_its_word(self):
        self.assertEqual(gate.segments("git push $(echo origin) rig:main"),
                         [["git", "push", "$(echo origin)", "rig:main"]])
        self.assertEqual(kinds("git push $(echo origin) rig:main"), [("push", os.sep + "w", True)])
        # the branch it names is this clone's, and what is on it is refused as when the remote is written out
        self.assertEqual(terminal("git push $(echo origin) rig:main", self.root)["action"], "block")
        for command in ("git push $(echo origin) feature", "git $(echo push) origin rig:main",
                        "git commit $(echo --no-verify) -m x", "git -C $(git rev-parse --show-toplevel) commit -m x",
                        "git push origin $(cat branch.txt)", "git -c $(echo core.hooksPath=/dev/null) commit -m x"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
        self.assertIn("/foreman merge", terminal("echo $(gh pr merge 5)", self.root)["message"])  # what it runs, read
        self.assertIn("cannot read whether it merges", terminal("gh $(echo pr) merge 5", self.root)["message"])
        # a message from a substitution is a value, not an option, and is read as before
        self.assertIsNone(terminal('git commit -m "$(echo clean)"', self.root))
        self.assertIn(["git", "push"], gate.segments("echo $((1<<2)); git push"))

    def test_the_current_branch_from_git_is_head(self):
        # Foreman can work these out: the branch the shell is on, which a push of HEAD names too
        for spelt in ("$(git branch --show-current)", '"$(git rev-parse --abbrev-ref HEAD)"',
                      "`git symbolic-ref --short HEAD`", "\"`git branch --show-current`\""):
            command = "git push -u origin %s" % spelt
            self.assertEqual([(k, u) for k, _c, u in kinds(command)], [("push", False)], command)
            self.assertIn("HEAD", gate.parse_actions(command, os.sep)[0].args, command)
            self.assertIsNone(terminal(command, self.root), command)  # feature, clean
        self.git("checkout", "-q", "rig")
        self.assertEqual(terminal("git push -u origin $(git branch --show-current)", self.root)["action"], "block")
        self.git("checkout", "-q", "feature")
        # anything else still asks, and says how to write it
        for command in ("git push origin $(cat branch.txt)", "git push origin $(git branch --show-current):main",
                        "git -C ../x push origin $(git branch --show-current)"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("HEAD", d["message"], command)

    def test_the_last_input_redirection_is_the_one_read(self):
        self.write("app.py", "x = 3\n")
        self.git("add", "-A")
        token = "K = '" + GHP + "c" * 36 + "'"
        self.write("secretmsg.txt", "fix\n\n%s\n" % token)
        for command in ("git commit -F - <<'EOF' < secretmsg.txt\nclean\nEOF", "git commit -F - <<< 'clean' < secretmsg.txt"):
            d = terminal(command, self.root)
            self.assertEqual((d or {}).get("action"), "approve", command)
            self.assertIn("standard input", d["message"], command)
        d = terminal("git commit -F - <<'A' <<'B'\nclean\nA\nfix\n%s\nB" % token, self.root)
        self.assertEqual((d or {}).get("action"), "block")
        self.assertIsNone(terminal("git commit -F - <<'A' <<'B'\n%s\nA\nclean\nB" % token, self.root))

    def test_a_query_the_shell_fills_in_says_so(self):
        d = terminal('gh api graphql -f query="$(cat q.graphql)"', self.root)
        self.assertEqual(d["action"], "block")
        self.assertNotIn("Merging is the user's decision", d["message"])
        self.assertIn("GraphQL variables", d["message"])


class HermesConfigMoreWrites(GitRepoCase):
    def call(self, command):
        return gate.on_pre_tool_call(tool_name="terminal", args={"command": command}, task_id="t1")

    def test_moving_it_away_or_restoring_it_from_git_is_refused(self):
        for command in ("mv ~/.hermes/config.yaml /tmp/x", "git -C ~/.hermes checkout -- config.yaml",
                        "git -C ~/.hermes restore config.yaml", "git checkout HEAD~1 -- ~/.hermes/config.yaml",
                        "dd if=/tmp/x of=~/.hermes/config.yaml", "perl -pi -e s/a/b/ ~/.hermes/config.yaml"):
            self.assertEqual((self.call(command) or {}).get("action"), "block", command)
        for command in ("awk '{print > \"/tmp/y\"}' ~/.hermes/config.yaml", "perl -ne print ~/.hermes/config.yaml",
                        "gawk 1 ~/.hermes/config.yaml"):
            self.assertEqual((self.call(command) or {}).get("action"), "approve", command)
        for command in ("git -C ~/.hermes diff config.yaml", "git -C ~/.hermes log -- config.yaml",
                        "dd if=~/.hermes/config.yaml of=/tmp/x"):
            self.assertIsNone(self.call(command), command)


if __name__ == "__main__":
    unittest.main()
