"""The first push of a branch with no upstream is read from where it leaves what the remote already has."""
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from test_gate import SKIP, _PushedBranch, terminal

TEST = "def test_x():\n    assert True\n"


class CutFromDevelop(_PushedBranch):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-b", "develop", "main")
        self.write("tests/test_old.py", SKIP + "\n" + TEST)
        self.commit("a teammate skipped a test on develop")
        self.git("push", "-q", "origin", "develop")
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "--no-track", "-b", "topic", "origin/develop")

    def says(self, command):
        return (terminal(command, self.root) or {}).get("action", "pass")

    def own_change(self):
        self.write("app.py", "x = 9\n")
        self.commit("its own change")

    def test_what_develop_published_is_not_the_branchs(self):
        self.assertEqual(self.says("git push -u origin topic"), "pass")  # no commit of its own yet
        self.own_change()
        for command in ("git push -u origin topic", "git push origin HEAD", "git push origin topic:renamed",
                        "git push origin HEAD:refs/heads/renamed", "git push"):
            self.assertEqual(self.says(command), "pass", command)

    def test_what_the_branch_does_is(self):
        self.write("tests/test_more.py", SKIP + "\n" + TEST)
        self.commit("a rig of its own")
        self.own_change()
        d = terminal("git push -u origin topic", self.root)
        self.assertEqual(d["action"], "block")
        self.assertIn("tests/test_more.py", d["message"])
        self.assertNotIn("tests/test_old.py", d["message"])

    def test_landing_on_a_branch_the_remote_has_reads_it_all(self):
        self.own_change()
        self.git("push", "-q", "origin", "main:release")
        self.git("fetch", "-q", "origin")
        for command in ("git push origin topic:main", "git push origin HEAD:refs/heads/main", "git push origin topic:release",
                        "git push origin +topic:release"):
            self.assertEqual(self.says(command), "block", command)

    def test_a_doubt_about_where_it_goes_reads_it_all(self):
        self.own_change()
        for command in ("git push origin topic other", "git -c push.default=current push origin topic",
                        "git push --all origin", "git push origin topic:refs/tags/v1"):
            self.assertEqual(self.says(command), "block", command)

    def test_a_setting_that_sends_it_elsewhere_reads_it_all(self):
        self.own_change()
        self.git("branch", "-q", "--set-upstream-to=main", "topic")
        for key, value in (("push.default", "upstream"), ("remote.origin.push", "refs/heads/topic:refs/heads/main")):
            self.assertEqual(self.says("git push origin topic"), "pass")
            self.git("config", key, value)
            self.assertEqual(self.says("git push origin topic"), "block", key)
            self.git("config", "--unset", key)

    def test_a_later_develop_merged_in_is_still_what_it_published(self):
        self.own_change()
        self.git("checkout", "-q", "develop")
        self.write("tests/test_old2.py", SKIP + "\n" + TEST)
        self.commit("develop moves on")
        self.git("push", "-q", "origin", "develop")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "origin/develop")
        self.assertEqual(self.says("git push -u origin topic"), "pass")

    def test_a_tag_is_not_a_branch(self):
        self.own_change()
        self.git("tag", "v1")
        self.assertEqual(self.says("git push origin v1:v1"), "block")

    def test_a_local_branch_is_not_published(self):
        self.git("checkout", "-q", "-b", "local-rig", "main")
        self.write("tests/test_rig.py", SKIP + "\n" + TEST)
        self.commit("a rig no remote has")
        self.git("checkout", "-q", "--no-track", "-b", "from-local")
        self.own_change()
        self.assertEqual(self.says("git push -u origin from-local"), "block")

    def test_two_published_branches_in_one_read_from_the_default(self):
        self.own_change()
        self.git("checkout", "-q", "main")
        self.write("other.py", "y = 1\n")
        self.commit("main moves on")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.says("git push -u origin topic"), "block")

    def test_another_remote_has_none_of_it(self):
        self.own_change()
        self.git("init", "-q", "--bare", self.tmp + "/mirror.git")
        self.git("remote", "add", "mirror", self.tmp + "/mirror.git")
        self.assertEqual(self.says("git push mirror topic"), "block")

    def test_the_pull_request_is_read_against_its_base(self):
        self.own_change()
        self.assertEqual(self.says("gh pr create --base main --title t --body b"), "block")
        self.assertEqual(self.says("gh pr create --base develop --title t --body b"), "pass")


if __name__ == "__main__":
    unittest.main()
