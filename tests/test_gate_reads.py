"""What the gate reads of a command and of a push, from a review of all the changes since 0.1.0 together: the shell's
own syntax around a gated command, a fork and its parent, what the base branch already published, and a probe that
ran out of time."""
import os
import unittest
from unittest import mock

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector, gate, pipeline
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
                              ("git push origin '2'>log", "2"), ("git push origin \\2>log", "\\2")):
            words, _writes = gate._strip_redirs(gate.segments(command)[0])
            self.assertEqual(words[-1], last, command)

    def test_a_comment_is_not_read(self):
        self.assertEqual(programs("# Let's go\ngit push # it's \"fine\ngit status"), [["git", "push"], ["git", "status"]])
        self.assertEqual(programs("git show a#b '#c' \\#d"), [["git", "show", "a#b", "#c", "\\#d"]])

    def test_a_heredoc_body_is_not_read(self):
        for opening, closing in (("<<EOF", "EOF"), ("<<'EOF'", "EOF"), ("<<-\"EOF\"", "\t\tEOF"), ("<< EOF", "EOF"),
                                 ("<<\\EOF", "EOF"), ("<<EOF", "EOF\r")):
            command = "cat %s > notes.md\nIt doesn't matter; git push\n%s\ngit status" % (opening, closing)
            self.assertEqual(programs(command)[1:], [["git", "status"]], repr(opening))
        two = "cat <<A <<B\nit's\nA\nisn't\nB\ngit status"
        self.assertEqual(programs(two)[1:], [["git", "status"]])

    def test_a_heredoc_that_may_be_a_script_or_never_closes_is_read(self):
        for command in ("bash <<EOF\ngit push\nEOF", "cat <<EOF | sh\ngit push\nEOF", "cat <<EOF\ngit push\n",
                        "echo $((1<<2))\ngit push"):
            self.assertIn(["git", "push"], programs(command), command)

    def test_many_heredocs_take_linear_time(self):
        command = "".join("cat <<E%d\nx\n" % n for n in range(20000))
        self.assertEqual(len(gate.segments(command)), 40000)


class CommandsAsAgentsWriteThem(_PushedBranch):
    def test_an_apostrophe_in_a_comment_or_a_heredoc_hides_nothing(self):
        self.rig()
        self.git("add", "-A")
        for before in ("# Let's commit the change\n", "cat > notes.md <<'EOF'\nIt doesn't matter\nEOF\n"):
            d = terminal(before + "git commit -m x", self.root)
            self.assertEqual((d or {}).get("action"), "block", before)
        d = terminal("# it's approved\ngh pr merge 5 --squash", self.root)
        self.assertIn("/foreman merge 5", d["message"])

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
        # sent to a branch it is not a tag any more, and is read as before
        self.assertIsNotNone(terminal("git push origin v1:refs/heads/feature", self.root))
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

    def test_an_always_answer_covers_one_destination(self):
        for name in ("one", "two"):
            self.git("remote", "add", name, os.path.join(self.tmp, name + ".git"))
        self.git("config", "branch.feature.pushRemote", "one")
        first = terminal("git push --tags", self.root)["rule_key"]
        self.assertEqual(terminal("git push --tags", self.root)["rule_key"], first)
        self.git("config", "branch.feature.pushRemote", "two")
        self.assertNotEqual(terminal("git push --tags", self.root)["rule_key"], first)
