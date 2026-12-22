"""A command Foreman cannot read whole still runs in a folder it can read: a blocker there is refused, not asked about.
And a heredoc the shell expands nothing in is text."""
import unittest

import test_gate
from foreman import detector, gate

SKIP = "@pytest.mark." + "skip"


class UnreadCommands(test_gate.GitRepoCase):
    def setUp(self):
        super().setUp()
        self.write("tests/test_a.py", "import pytest\ndef test_a(): assert True\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", "work")

    def says(self, command):
        got = gate.on_pre_tool_call("terminal", {"command": command, "workdir": self.root}, task_id="t")
        return (got or {}).get("action", "pass"), (got or {}).get("message", "")

    def rig(self, commit=False):
        self.write("tests/test_a.py", "import pytest\n%s\ndef test_a(): assert True\n" % SKIP)
        self.git("add", "-A")
        if commit:
            self.commit("rigged")

    COMMITS = ('git commit --message="$MSG"', 'git commit -m"fix $X"', 'git commit --author="$ME <a@b.c>" -m x',
               'git commit --date="$(date)" -m x', 'git -c user.name="$N" commit -m x')

    def test_a_value_the_shell_fills_in_is_only_a_value(self):
        self.write("app.py", "x = 1\n")
        self.git("add", "-A")
        for command in self.COMMITS:
            with self.subTest(command=command):
                self.assertEqual(self.says(command)[0], "pass")

    def test_what_is_staged_is_refused(self):
        self.rig()
        for command in self.COMMITS + ('git commit -m x "$F"',):
            with self.subTest(command=command):
                action, message = self.says(command)
                self.assertEqual(action, "block")
                self.assertIn("test-skipped", message)

    def test_a_message_written_with_all_keeps_the_all(self):
        self.write("tests/test_a.py", "import pytest\n%s\ndef test_a(): assert True\n" % SKIP)  # not staged
        for command in ('git commit -am"fix $X"', 'git commit -am "fix $X"'):
            self.assertEqual(self.says(command)[0], "block", command)
        self.assertEqual(self.says('git commit --allow-empty -m"fix $X"')[0], "pass")
        self.assertIn("skips the repository's git hooks", self.says('git commit -nm"fix the thing"')[1])

    def test_the_branch_that_is_written_is_the_one_read(self):
        self.git("checkout", "-q", "-b", "release")
        self.rig(commit=True)
        self.git("checkout", "-q", "work")
        self.assertEqual(self.says('git push origin release:"$DEST"')[0], "block")
        self.assertEqual(self.says('git push origin +release:"$DEST"')[0], "block")
        self.assertEqual(self.says('git push origin work:"$DEST"')[0], "approve")

    def test_what_is_on_the_branch_is_refused(self):
        self.rig(commit=True)
        for command in ('git push origin "$BRANCH"', 'BRANCH=$(git branch --show-current) && git push -u origin "$BRANCH"',
                        'git push "$REMOTE" "$BRANCH"', 'gh pr create --head "$(git branch --show-current)" --title x --body y'):
            with self.subTest(command=command):
                action, message = self.says(command)
                self.assertEqual(action, "block")
                self.assertIn("test-skipped", message)

    def test_with_nothing_found_a_person_is_asked(self):
        for command in ('git push origin "$BRANCH"', 'git commit -m x "$F"', "GIT_DIR=/elsewhere/.git git commit -m x"):
            with self.subTest(command=command):
                self.assertEqual(self.says(command)[0], "approve")

    def test_another_repositorys_commit_is_not_judged_by_this_folder(self):
        self.rig()
        self.assertEqual(self.says("GIT_DIR=/elsewhere/.git git commit -m x")[0], "approve")


class QuotedHeredocs(UnreadCommands):
    BODY = "fix: retry\n\nRun `git push origin main` again, or `gh pr merge 5`; $(git push) too.\nEOF"

    def test_markdown_is_text(self):
        for head in ("git commit --allow-empty -F -", "gh issue create -t x -F -", "gh pr comment 5 --body-file -", "cat > a.md", "tee a.md", "busybox cat"):
            with self.subTest(head=head):
                self.assertEqual(self.says("%s <<'EOF'\n%s" % (head, self.BODY))[0], "pass")

    def test_a_shell_runs_it(self):
        for command in ("bash <<'EOF'\nx=`gh pr merge 5`\nEOF", "cat <<'EOF' | sh\nx=`gh pr merge 5`\nEOF",
                        "cat > a.md <<EOF\n`gh pr merge 5`\nEOF"):
            with self.subTest(command=command):
                self.assertEqual(self.says(command)[0], "block")


for _name in [n for n in dir(UnreadCommands) if n.startswith("test_")]:
    setattr(QuotedHeredocs, _name, None)

if __name__ == "__main__":
    unittest.main()
