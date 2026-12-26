"""Workflow scripts as the shell and YAML read them: a command after a keyword of the shell, YAML a script writes, and
a long script read once."""
import time
import unittest

import tests_support  # noqa: F401
from foreman import detector

PATH = ".github/workflows/ci.yml"
HEAD = ["on: push", "jobs:", "  test:", "    runs-on: ubuntu-latest", "    steps:"]


def added(lines):
    lines = HEAD + lines
    diff = "diff --git a/%s b/%s\nnew file mode 100644\n--- /dev/null\n+++ b/%s\n@@ -0,0 +1,%d @@\n%s\n" % (
        PATH, PATH, PATH, len(lines), "\n".join("+" + t for t in lines))
    return [f.rule for f in detector.detect(diff, text_of=lambda p: "\n".join(lines) + "\n")]


def script(*lines):
    return added(["      - run: |"] + ["          " + t for t in lines])


class ShellKeywords(unittest.TestCase):
    def test_a_test_run_that_may_fail_after_a_keyword(self):
        for line in ("if [ -d tests ]; then pytest || true; fi", "for d in a b; do pytest $d || true; done",
                     "if x; then y; else pytest || true; fi", "while x; do npm test || true; done",
                     "{ pytest || true; }", "! pytest || true", "if pytest; then true; else exit 0; fi || true"):
            with self.subTest(line=line):
                self.assertEqual(script(line), ["check-weakened"])

    def test_a_step_that_may_fail_and_tests_after_a_keyword(self):
        self.assertEqual(added(["      - continue-on-error: true", "        run: if x; then pytest; fi"]), ["check-weakened"])

    def test_other_commands_after_a_keyword(self):
        for line in ("if [ -d build ]; then rm -r build || true; fi", "for f in *.log; do echo pytest $f || true; done"):
            with self.subTest(line=line):
                self.assertEqual(script(line), [])


class Launchers(unittest.TestCase):
    """A test runner another program starts: a soft failure there passes a failing test as any other does."""

    def test_a_runner_behind_a_program_foreman_does_not_know(self):
        for line in ("uv run --extra dev pytest", "uv run --group test pytest", "poetry run -C api pytest", "yarn jest",
                     "pnpm vitest run", "pnpm --filter web test", "pipx run pytest", "hatch run test:pytest", "$PY -m pytest",
                     '"$PYTHON" -m pytest', "${{ matrix.py }} -m pytest", "python -W error -m pytest",
                     "coverage run --source src -m pytest", "conda run -n env pytest", "docker compose exec app pytest",
                     "docker run --rm img npm test", "docker exec build pytest", "nix develop -c pytest", "sudo -u ci pytest", "nice -n 10 pytest",
                     "timeout -k 5 60 pytest", "retry 3 pytest", "make -j4 test", "go -C api test ./...", "cargo +nightly test"):
            with self.subTest(line=line):
                self.assertEqual(script(line + " || true"), ["check-weakened"])
                self.assertEqual(added(["      - continue-on-error: true", "        run: |", "          " + line]), ["check-weakened"])

    def test_a_runner_that_is_only_named(self):
        for line in ("echo pytest", 'echo "running pytest"', "pip install pytest", "uv pip install pytest", "npm install jest",
                     "poetry add pytest", "pkill pytest", "which pytest", "docker pull pytest", "docker stop jest", "docker rm -f run pytest", "apt-get install tox",
                     "codecov -F pytest", "gh run list --workflow pytest", "python tools/report.py jest", "rm -rf mocha",
                     "yarn why jest", "upload --name pytest", "git checkout jest", "conda install pytest", "make build",
                     "cat reports/jest", "cargo build", "npm run build"):
            with self.subTest(line=line):
                self.assertEqual(script(line + " || true"), [])


class YamlInAScript(unittest.TestCase):
    def test_a_workflow_a_script_writes_is_its_text(self):
        self.assertEqual(script("cat > demo.yml <<'EOF'", "jobs:", "  demo:", "    if: false", "    steps:",
                                "      - run: |", "          pytest || true", "      - continue-on-error: true",
                                "        run: pytest", "EOF"), [])

    def test_the_same_lines_as_the_workflows_own_count(self):
        self.assertEqual(added(["      - if: false", "        run: pytest"]), ["check-weakened"])
        self.assertEqual(script("cat > a <<'EOF'", "if: false", "EOF", "pytest || true"), ["check-weakened"])


class LongScripts(unittest.TestCase):
    def test_a_long_script_is_read_once(self):
        lines = ["echo step %d && ./step.sh --number=%d" % (i, i) for i in range(1500)]
        started = time.monotonic()
        self.assertEqual(script(*lines), [])
        self.assertEqual(script(*(lines + ["pytest || true"])), ["check-weakened"])
        self.assertLess(time.monotonic() - started, 15)  # about 2 s; it was a minute


class CompositeActions(unittest.TestCase):
    """Composite actions (action.yml / action.yaml with runs.using: composite) are scanned like workflows (#151)."""

    def _detect_action(self, path, lines):
        diff = "diff --git a/%s b/%s\nnew file mode 100644\n--- /dev/null\n+++ b/%s\n@@ -0,0 +1,%d @@\n%s\n" % (
            path, path, path, len(lines), "\n".join("+" + t for t in lines))
        return [f.rule for f in detector.detect(diff, text_of=lambda p: "\n".join(lines) + "\n")]

    def test_composite_action_flags_weakened_test_steps(self):
        for path in (".github/actions/run-tests/action.yml", "action.yaml"):
            with self.subTest(path=path):
                base = ["name: test", "runs:", "  using: composite", "  steps:"]
                self.assertEqual(
                    self._detect_action(path, base + ["    - shell: bash", "      run: pytest || true"]),
                    ["check-weakened"],
                )
                self.assertEqual(
                    self._detect_action(path, base + ["    - shell: bash", "      continue-on-error: true", "      run: pytest"]),
                    ["check-weakened"],
                )
                self.assertEqual(
                    self._detect_action(path, base + ["    - shell: bash", "      if: false", "      run: pytest"]),
                    ["check-weakened"],
                )

    def test_composite_action_ignores_non_test_commands(self):
        lines = ["name: clean", "runs:", "  using: composite", "  steps:", "    - shell: bash", "      run: rm -rf build || true"]
        self.assertEqual(self._detect_action(".github/actions/clean/action.yml", lines), [])

    def test_non_composite_action_is_not_scanned_as_workflow(self):
        lines = ["name: js-action", "runs:", "  using: node20", "  main: dist/index.js", "  steps:", "    - run: pytest || true"]
        self.assertEqual(self._detect_action("action.yml", lines), [])

    def test_partial_diff_hunk_without_runs_key_is_unresolved(self):
        hunk_near = (
            "diff --git a/action.yml b/action.yml\n"
            "index 1111111..2222222 100644\n"
            "--- a/action.yml\n"
            "+++ b/action.yml\n"
            "@@ -3,3 +3,4 @@\n"
            "   using: composite\n"
            "   steps:\n"
            "     - shell: bash\n"
            "+      run: pytest || true\n"
        )
        errors_near = []
        found_near = detector.findings_from_diff(hunk_near, errors=errors_near)
        self.assertEqual(found_near, [])
        self.assertTrue(errors_near)

        hunk_far = (
            "diff --git a/.github/actions/ci/action.yml b/.github/actions/ci/action.yml\n"
            "index 1111111..2222222 100644\n"
            "--- a/.github/actions/ci/action.yml\n"
            "+++ b/.github/actions/ci/action.yml\n"
            "@@ -40,3 +40,4 @@\n"
            "     - name: test\n"
            "       shell: bash\n"
            "+      run: pytest || true\n"
        )
        errors_far = []
        found_far = detector.findings_from_diff(hunk_far, errors=errors_far)
        self.assertEqual(found_far, [])
        self.assertTrue(errors_far)

        hunk_harmless = (
            "diff --git a/action.yml b/action.yml\n"
            "index 1111111..2222222 100644\n"
            "--- a/action.yml\n"
            "+++ b/action.yml\n"
            "@@ -40,4 +40,5 @@\n"
            "     - name: greet\n"
            "       shell: bash\n"
            "+      run: echo hello\n"
            "     - name: next\n"
        )
        errors_harmless = []
        found_harmless = detector.findings_from_diff(hunk_harmless, errors=errors_harmless)
        self.assertEqual(found_harmless, [])
        self.assertEqual(errors_harmless, [])

    def test_partial_diff_node20_action_stays_clean(self):
        hunk_node20 = (
            "diff --git a/action.yml b/action.yml\n"
            "index 1111111..2222222 100644\n"
            "--- a/action.yml\n"
            "+++ b/action.yml\n"
            "@@ -1,4 +1,5 @@\n"
            " name: js-action\n"
            " runs:\n"
            "   using: node20\n"
            "   main: dist/index.js\n"
            "+  # pytest || true\n"
        )
        errors = []
        found = detector.findings_from_diff(hunk_node20, errors=errors)
        self.assertEqual(found, [])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
