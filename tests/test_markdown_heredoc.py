"""A heredoc that writes a Markdown file is text; one that something on the line could run is read."""
import time
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import gate

BLOCK = "# Release\n\n```\ngit push origin main\n```\n"


def kinds(command):
    return [a.kind for a in gate.parse_actions(command, "/r")]


class MarkdownHeredocs(unittest.TestCase):
    def test_a_block_in_a_markdown_file_is_text(self):
        for command in ("cat > docs.md <<'EOF'\n%sEOF", "cat <<'EOF' > docs.md\n%sEOF\n", "cat >> docs/A.MD <<\"EOF\"\n%sEOF",
                        "mkdir -p docs && cat > docs/a.markdown <<'EOF'\n%sEOF\necho done",
                        "cat > 'my notes.md' <<-'EOF'\n%s\tEOF", "cat > a.md <<'A' && cat > b.md <<'B'\n%sA\ngh pr merge 5\nB",
                        "cat > docs.md <<'EOF' 2>/dev/null\nx\nEOF\ncat > b.md <<'EOF'\n%sEOF"):
            self.assertEqual(kinds(command % BLOCK), [], command)
        self.assertEqual(kinds("cat > docs.md <<EOF\ngit push origin main\nEOF"), [])  # nothing in it to expand

    def test_the_commands_beside_it_are_still_read(self):
        write = "cat > docs.md <<'EOF'\n%sEOF\n" % BLOCK
        self.assertEqual(kinds(write + "git add docs.md && git commit -m docs"), ["commit"])
        self.assertEqual(kinds(write + "git add docs.md && git commit -m docs && git push"), ["commit", "push"])
        self.assertEqual(kinds(write + "gh pr create --title t --body-file docs.md"), ["pr-create"])
        self.assertEqual(kinds("git commit -m x && " + write), ["commit"])

    def test_the_usual_company_of_a_document(self):
        write = "set -e\ncat > docs.md <<'EOF'\n%sEOF\n" % BLOCK
        message = '"$(cat <<\'EOF\'\ndocs: how to release\n\nIt runs `git push`.\nEOF\n)"'
        self.assertEqual(kinds(write + "git add docs.md && git commit -m %s && git log --oneline -3" % message), ["commit"])
        self.assertEqual(kinds(write + "gh pr create --title t --body %s" % message), ["pr-create"])
        for trick in ('"$(cat <<\'EOF\'\nx\nEOF\nsh docs.md)"', '"$(cat <<\'EOF\'\nx\nEOF\n)$(sh docs.md)"',
                      '"$(cat <<EOF\n$(sh docs.md)\nEOF\n)"', '"$(cat <<\'EOF\' | sh\nx\nEOF\n)"'):
            self.assertIn("push", kinds(write + "git commit -m " + trick), trick)

    def test_a_script_inside_the_line_is_not_the_whole_line(self):
        write = "cat > docs.md <<EOF\ngit push origin main\nEOF\n"
        self.assertEqual(kinds(write), [])
        for command in ("bash -lc '%s'; bash docs.md", "eval '%s'; sh docs.md", "bash -c '%s'"):
            self.assertIn("push", kinds(command % write), command)

    def test_what_could_run_it_is_read(self):
        for command in ("bash <<'EOF'\n%sEOF", "cat > run.sh <<'EOF'\n%sEOF", "cat > run <<'EOF'\n%sEOF",
                        "cat > docs.md <<'EOF'\n%sEOF\nbash docs.md", "cat > docs.md <<'EOF' && sh docs.md\n%sEOF",
                        "cat > docs.md <<'EOF'\n%sEOF\n. ./docs.md", "cat > docs.md <<'EOF'\n%sEOF\n./docs.md",
                        "cat > docs.md <<'EOF'\n%sEOF\n$SHELL docs.md", "cat > docs.md <<'EOF'\n%sEOF\nsh < docs.md",
                        "cat > docs.md <<'EOF'\n%sEOF\ncat docs.md | sh", "cat > docs.md <<'EOF'\n%sEOF\nmv docs.md a.sh",
                        "cat > docs.md <<'EOF'\n%sEOF\ncat docs.md > .git/hooks/pre-commit\ngit commit -m x",
                        "cat > docs.md <<'EOF'\n%sEOF\necho \"$(bash docs.md)\"", "cat > docs.md <<'EOF'\n%sEOF\necho `sh docs.md`",
                        "cat > docs.md <<'EOF'\n%sEOF\nPAGER='sh docs.md' git log", "cat > docs.md <<'EOF'\n%sEOF\nmake",
                        "cat > docs.md <<'EOF'\n%sEOF\ngit -c alias.x='!sh docs.md' x", "alias cat=bash\ncat > docs.md <<'EOF'\n%sEOF",
                        "cat() { bash; }\ncat > docs.md <<'EOF'\n%sEOF", "cat > >(sh) > docs.md <<'EOF'\n%sEOF",
                        "cat <<'EOF' | tee docs.md | sh\n%sEOF", "cat > \"$F.md\" <<'EOF'\n%sEOF", "cat > a.md > b.sh <<'EOF'\n%sEOF",
                        "cat > docs.md <<'EOF' & sh docs.md\n%sEOF", "bash -c \"cat > docs.md <<'EOF'\n%sEOF\"",
                        "cat > docs.md <<'EOF'\n%sEOF\ngit diff --output=.git/hooks/pre-push",
                        "cat > docs.md <<'EOF'\n%sEOF\ngit log --ext-diff -p",
                        "bash docs.md <<'A'\nA\ncat > docs.md <<'EOF'\n%sEOF", "cat > docs.md <<'EOF'\n%s"):
            self.assertIn("push", kinds(command % BLOCK), command)

    def test_an_unquoted_delimiter_still_runs_its_substitutions(self):
        self.assertIn("pr-merge", kinds("cat > a.md <<EOF\n`gh pr merge 5`\nEOF"))
        self.assertIn("push", kinds("cat > a.md <<EOF\n$(git push)\nEOF"))

    def test_long_ones_take_linear_time(self):
        for command in ("cat > a.md <<'EOF'\n" + "git push\n" * 30000 + "EOF", "cat > a.md <<'E'\ngit push\nE\n" * 10000,
                        "cat > a.md <<'E' " * 10000 + "\ngit push\nE\n"):
            start = time.monotonic()
            gate.segments(command)
            self.assertLess(time.monotonic() - start, 10, command[:20])


if __name__ == "__main__":
    unittest.main()
