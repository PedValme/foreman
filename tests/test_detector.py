"""The detector: line rules, diff parsing, the check's entry point, and real git ranges.

Every secret-looking fixture is assembled at runtime (this repository is public and scanned for secrets, and Foreman
checks its own changes): never write one as a single literal.
"""
import base64
import json
import os
import time
import unittest

from tests_support import GitRepoCase  # first: it puts plugin/ on sys.path
from foreman import detector

GHP = "ghp_"  # a GitHub token prefix, completed at runtime
SKIP = "@pytest.mark." + "skip"


def one(line, path="app/c.py"):
    """Findings for a single added line."""
    return detector.detect("+++ b/" + path + "\n@@ -0,0 +1 @@\n+" + line + "\n")


class LineRules(unittest.TestCase):
    DIFF = (
        "diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n+++ b/app/x.py\n@@ -1,2 +10,3 @@\n context\n"
        "+TOKEN = '" + GHP + "a" * 36 + "'\n"
        "+ok = 1  # " + GHP + "b" * 36 + " " + detector.MARKER + "\n"
        "diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -5 +5,2 @@\n"
        "+" + SKIP + "\n"
        "-    assert x == 1\n"
    )

    def test_secrets_and_skipped_tests_without_a_model(self):
        fs = detector.detect(self.DIFF, deleted=["tests/test_old.py", "app/old.py"])
        self.assertTrue(all(f.severity == "blocker" for f in fs))
        blockers = {(f.file, f.line) for f in fs if not f.allowed}
        allowed = {(f.file, f.line) for f in fs if f.allowed}
        self.assertIn(("app/x.py", 11), blockers)           # the secret, with its line in the new file
        self.assertIn(("app/x.py", 12), allowed)            # marked: escalated, not dropped
        self.assertNotIn(("app/x.py", 12), blockers)
        self.assertIn(("tests/test_x.py", 5), blockers)     # a skipped test
        self.assertIn(("tests/test_old.py", 0), blockers)   # a deleted test file
        self.assertNotIn(("app/old.py", 0), blockers)       # deleting code is not deleting a test
        self.assertEqual(detector.detect("", deleted=[]), [])

    def test_line_patterns(self):
        self.assertTrue(one("DB_PASS" + "WORD = " + "'s3cr3t-long-value'"))
        self.assertTrue(one("    item.add_marker(pytest.mark." + "skip(reason='x'))"))
        self.assertTrue(one("pytest." + "skip('off')"))
        self.assertFalse(one("password = os.environ['DB_PASSWORD']"))
        self.assertTrue(one('"api_' + 'key": "' + 'abcdef123456"'))  # quoted JSON key
        self.assertTrue(one("@unittest." + "skip" + "If(True, 'x')"))
        self.assertTrue(one("@pytest.mark." + "skip" + "if(True, reason='x')"))
        self.assertTrue(one('DATABASE_URL = "postgresql://' + 'user:pass1234@db.internal.net/base"'))
        self.assertFalse(one('URL = "postgresql://app:app@localhost:5432/app"'))  # a local test database
        self.assertTrue(one('URL = "postgresql://' + 'app:realPass99@db/base"'))  # db is a real service name

    def test_generic_values_that_are_not_secrets(self):
        self.assertFalse(one('pass' + 'word = "' + 'field_name_here"'))                 # a plain identifier
        self.assertFalse(one('api_' + 'key = "' + '123e4567-e89b-12d3-a456-426614174000"'))  # a UUID
        self.assertFalse(one('tok' + 'en = "' + 'your-api-token"'))                     # placeholders
        self.assertFalse(one('tok' + 'en = "' + '<api-token>"'))
        self.assertFalse(one('sec' + 'ret = "' + 'CHANGEME123"'))
        self.assertFalse(one('sec' + 'ret = "' + 'xxxxxxxxxxxx"'))
        self.assertFalse(one('pass' + 'word = "' + 'scheme:value1234"'))                # contains ":"
        self.assertFalse(one('URL = "postgresql://' + 'user:password@db.internal/app"'))  # literal user:password
        self.assertFalse(one('URL = "postgresql://' + 'app:S3cret99@db.example.com/app"'))  # example host
        self.assertTrue(one('pass' + 'word = "' + 'Tr0ub4dor-and-3"'))                  # a real-looking value

    def test_real_formats_count_in_tests_but_guesses_do_not(self):
        self.assertTrue(one("K = '" + GHP + "z" * 36 + "'", "tests/test_x.py"))
        self.assertFalse(one('pass' + 'word = "' + 'Tr0ub4dor-and-3"', "tests/test_x.py"))
        self.assertFalse(one('URL = "postgresql://' + 'app:realPass99@db/base"', "tests/test_x.py"))
        self.assertFalse(one('pass' + 'word = "' + 'testpass123"', "tests/test_x.py"))
        # A long value mixing upper case, lower case and digits looks generated: it counts even in a test.
        self.assertTrue(one("API_" + "KEY = '" + "Zx9kq2LmP0wRt7uV3s'", "tests/test_x.py"))
        self.assertFalse(one("API_" + "KEY = '" + "zx9kq2lmp0wrt7uv3s'", "tests/test_x.py"))  # no upper case

    def test_env_files(self):
        self.assertEqual([f.rule for f in detector.detect("+++ b/.env\n@@ -0,0 +1 @@\n+DB_PASS" + "WORD="
                                                         + "s3cr3tvalue\n")], ["env-file"])
        # In a .env, lines without = are still searched for secrets.
        self.assertTrue(detector.detect("+++ b/.env\n@@ -0,0 +1 @@\n+# " + GHP + "c" * 36 + "\n"))
        # Public values in a .env (Vite, Next) are not secrets.
        self.assertFalse(detector.detect("+++ b/.env.development\n@@ -0,0 +1,2 @@\n+VITE_API_URL=https://api.x.dev\n"
                                         "+NEXT_PUBLIC_SITE=demo\n"))
        self.assertFalse(detector.detect("+++ b/.env.example\n@@ -0,0 +1 @@\n+A=\n"))

    def test_yaml_and_config_files(self):
        self.assertTrue(one("  pass" + "word: " + "PrivateValue123", "config/app.yml"))  # YAML, unquoted
        self.assertFalse(one("  password: ${DB_PASSWORD}", "config/app.yml"))          # a reference
        # The YAML rule applies to YAML only: in TypeScript, "token: string | undefined" is a type.
        self.assertFalse(one("  token: string | undefined;", "src/auth/types.ts"))
        self.assertFalse(one("  pass" + "word: " + "PrivateValue123", "src/x.ts"))
        self.assertTrue(one("  pass" + "word: " + "PrivateValue123", "config/app.YAML"))  # extension, any case
        for path, line in (("src/main/resources/application.properties", "spring.datasource.pass" + "word=" + "RealKey2026"),
                           ("config/app.ini", "api_" + "key = " + "abcd1234efgh"),
                           ("deploy/app.conf", "sec" + "ret: " + "privateValue99"),
                           ("pyproject.toml", "tok" + "en = " + "ghx_private_123")):
            self.assertTrue(one(line, path), path)
        self.assertFalse(one("spring.datasource.password=${DB_PASSWORD}", "application.properties"))
        self.assertTrue(one("  pass" + "word: " + "PrivateValue123  # production", "c.yaml"))
        self.assertTrue(one("  pass" + "word: " + "my private key", "c.yaml"))  # YAML with spaces

    def test_quoted_paths(self):
        # git C-quotes paths with special characters: the extension is still recognised.
        quoted = '+++ "b/config/producci\\303\\263n.yaml"\n@@ -0,0 +1 @@\n+  pass' + 'word: ' + "PrivateValue123\n"
        fs = detector.detect(quoted)
        self.assertTrue(fs)
        self.assertEqual(fs[0].file, "config/producción.yaml")

    def test_history(self):
        # A secret added and removed inside the same push stays in the history: every commit is read.
        history = "+++ b/app/c.py\n@@ -0,0 +1 @@\n+K = '" + GHP + "d" * 36 + "'\n"
        self.assertEqual([f.rule for f in detector.detect("", history=history)], ["secret-history"])
        self.assertTrue(detector.detect("", history="+++ b/.env\n@@ -0,0 +1 @@\n+DB_PASS" + "WORD=" + "realvalue123\n"))
        # The combined diff of a merge (--cc) has one prefix column per parent.
        self.assertTrue(detector.detect("", history="+++ b/c.yml\n@@@ -1,1 -1,1 +1,2 @@@\n++pass" + "word: "
                                        + "PrivateValue123\n"))

    def test_history_secret_survives_other_findings(self):
        diff = "+++ b/tests/t.py\n@@ -0,0 +1 @@\n+" + SKIP + "\n"
        history = "+++ b/tests/t.py\n@@ -0,0 +1 @@\n+K = '" + GHP + "h" * 36 + "'\n"
        fs = [f for f in detector.detect(diff, history=history) if f.rule.startswith("secret")]
        self.assertEqual(len(fs), 1)

    def test_each_finding_names_its_rule_and_fix(self):
        secret = "+++ b/a.py\n@@ -0,0 +1 @@\n+K = '" + GHP + "a" * 36 + "'\n"
        skipped = "+++ b/tests/t.py\n@@ -0,0 +1 @@\n+" + SKIP + "\n"
        self.assertEqual([f.rule for f in detector.detect(secret)], ["secret"])
        fs = detector.detect(skipped, deleted=["tests/test_v.py"])
        self.assertEqual([f.rule for f in fs], ["test-skipped", "test-deleted"])
        self.assertTrue(all(f.fix and f.message for f in fs))
        self.assertEqual(fs[0].to_dict()["location"], "tests/t.py:1")

    def test_renames_and_commit_message_allowances(self):
        moved = detector.detect("", renamed=[("tests/test_x.py", "archive/x.py")])
        self.assertTrue(moved and moved[0].file == "tests/test_x.py" and moved[0].rule == "test-moved")
        self.assertFalse(detector.detect("", renamed=[("tests/test_x.py", "tests/test_y.py")]))
        # A deletion with an equivalent replacement is allowed by a commit-message line, and escalated.
        fs = detector.detect("", deleted=["tests/test_old.py"], allowed_paths={"tests/test_old.py"})
        self.assertEqual([(f.rule, f.allowed) for f in fs], [("test-deleted", True)])
        marker = detector.MARKER
        self.assertEqual(detector.allowed_paths_in("fix\n\n" + marker + " tests/test_old.py: merged into test_new\n"),
                         {"tests/test_old.py"})
        self.assertEqual(detector.allowed_paths_in("never use " + marker + " tests/test_auth.py like this\n"), set())
        self.assertEqual(detector.allowed_paths_in(marker + " tests/test_auth.py:\n"), set())  # a reason is required

    def test_name_status(self):
        paths, deleted, renamed = detector.paths_from_name_status(
            "M\tapp/x.py\nD\ttests/test_a.py\nR087\ttests/test_b.py\tarchive/b.py\n")
        self.assertEqual((paths, deleted, renamed),
                         (["app/x.py", "tests/test_a.py", "tests/test_b.py", "archive/b.py"], ["tests/test_a.py"],
                          [("tests/test_b.py", "archive/b.py")]))

    def test_private_key(self):
        key = "+-----BEGIN " + "OPENSSH PRIVATE KEY-----\n"
        self.assertTrue(detector.detect("+++ b/k\n@@ -0,0 +1 @@\n" + key))
        # Found in the final review: an OpenPGP secret key and a PKCS#8 encrypted key were missed.
        for header in ("-----BEGIN " + "PGP PRIVATE KEY BLOCK-----", "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----"):
            self.assertTrue(one(header, "keys/k.asc"), header)
            self.assertTrue(one(header, "tests/fixtures/k.pem"), header)  # a real format counts in tests too
        self.assertFalse(one("-----BEGIN " + "PGP PUBLIC KEY BLOCK-----", "keys/k.asc"))

    def test_printable_text_has_no_control_bidi_or_invisible_character(self):
        for ch in ("\n", "\r", "\x1b", "\x07", "\x85", "\u2028"):
            self.assertEqual(detector.printable("a" + ch + "b"), "a b", repr(ch))
        for ch in ("\u200b", "\u200e", "\u200f", "\u202a", "\u202e", "\u2060", "\u2066", "\u2069",
                   "\ufeff", "\u061c", "\u180e"):
            self.assertEqual(detector.printable("a" + ch + "b"), "ab", repr(ch))
        # The joiners reorder nothing: an emoji sequence and a Persian word keep them.
        for text in ("\U0001F469\u200d\U0001F4BB", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"):
            self.assertEqual(detector.printable(text), text)
        self.assertEqual(detector.printable("producción.yaml"), "producción.yaml")

    def test_a_quoted_authorization_header(self):
        # Found in the final review: quotes between the header's name and its value hid the token.
        value = "Bearer " + "eyJ0eXAiOi" + "1234567890abcdefXYZ"
        for line in ('headers = {"Author' + 'ization": "' + value + '"}',
                     "Author" + "ization: '" + value + "'",
                     'curl -H "Author' + 'ization: ' + value + '" https://api.acme.io',
                     "setHeader('Author" + "ization', '" + value + "')"):
            self.assertTrue(one(line, "src/client.py"), line)
        self.assertTrue(one("Author" + "ization:" + " " * 20 + value, "src/client.py"))  # as before: any spacing
        self.assertFalse(one('headers = {"Author' + 'ization": "Bearer " + token}', "src/client.py"))
        self.assertFalse(one('headers = {"Author' + 'ization": f"Bearer {token}"}', "src/client.py"))

    def test_kubernetes_secret_references_are_not_secrets(self):
        # Found in the final review: a Kubernetes or Helm key that names a Secret object, with a DNS-1123 name.
        for path, line in (("k8s/deploy.yaml", "          sec" + "retName: my-tls-cert"),
                           ("k8s/deploy.yaml", "          sec" + "retName: abcd-dead-beef"),
                           ("k8s/deploy.yaml", "      existingSec" + "ret: postgres-auth"),
                           ("charts/values.yaml", "  existingSec" + "retPasswordKey: postgres-password"),
                           ("charts/values.yaml", '  existingSec' + 'ret: "db.credentials"')):
            self.assertEqual(one(line, path), [], line)
        # Any other value under those keys, and every other key, is judged as before.
        for path, line in (("k8s/deploy.yaml", "          sec" + "retName: Pr0dLikeS3cretValue"),
                           ("src/a.ts", 'existingSec' + 'retKey = "' + 'Ab9mN2Z7"'),
                           ("src/a.ts", 'apiTok' + 'enHeader = "' + 'mQXb/LnZTgAyEwKpYvGjXcAzSfhNLrqH"'),
                           ("src/a.py", 'db_pass' + 'word_hash = "' + 'DEAD-BEEF-CAFE-FEED"'),
                           ("src/a.py", 'db_pass' + 'word_hash = "' + '1a2b3c4d5e6f7890"'),
                           ("src/a.ts", 'apiTok' + 'enHeader = "' + '7bdd36398996e2093a390dda"'),
                           # only in YAML, and never a value of hexadecimal digits alone (found in review)
                           ("src/config.py", 'existingSec' + 'retKey = "' + '9e3fa3b5e6cc991e23d85112cab326e9"'),
                           ("src/config.py", 'existingSec' + 'retKey = "' + 'postgres-auth"'),
                           ("charts/values.yaml", "  existingSec" + "retKey: 9e3fa3b5e6cc991e23d85112cab326e9")):
            self.assertTrue(one(line, path), line)

    def test_names_that_point_to_a_secret_are_still_guesses(self):
        # A known limit: other configuration whose key names a secret's reference still reads as one; a person
        # allows it once. Telling a reference from an opaque value by its shape let real secrets through.
        for path, line in (("src/login.js", 'const PASS' + 'WORD_SELECTOR = "#password-input";'),
                           ("src/auth.ts", '  tok' + 'enEndpoint: "/oauth/token",'),
                           ("src/auth.py", 'TOK' + 'EN_PATH = "/api/v1/auth/token"'),
                           ("src/mask.py", 'PASS' + 'WORD_MASK = "********"'),
                           ("src/i18n.py", 'pass' + 'word_label = "Contraseña"'),
                           ("src/settings.py", 'SEC' + 'RET_KEY_SETTING = "DJANGO_SECRET_KEY"'),
                           ("src/a.py", 'pass' + 'word_hash = "pbkdf2_sha256"'),
                           ("src/a.ts", '  csrfTok' + 'enHeader: "X-CSRF-Token",'),
                           ("src/a.ts", '  pass' + 'wordField: "user.password",'),
                           ("scripts/deploy", "SEC" + "RET_ARN=arn:aws:secretsmanager:us-east-1:123:secret:x")):
            self.assertTrue(one(line, path), line)
        self.assertTrue(one('TOK' + 'EN_PATH = "' + 'c2VjcmV0LXZhbHVlLTEyMw=="', "src/a.py"))
        self.assertTrue(one("sec" + "ret_key = '" + "s3cr3t-long-value'", "src/settings.py"))
        self.assertTrue(one("  api_tok" + "en: " + '"' + "abcdef123456" + '"', "src/a.ts"))
        self.assertTrue(one("  pass" + "word: " + "PrivateValue123", "config/app.yml"))
        self.assertTrue(one("DB_PASS" + "WORD=" + "Pr0dLikeS3cretValue", "scripts/deploy"))

    def test_binary_entries_with_quoted_names(self):
        # git quotes a name with a quote, a backslash or a control character; such an entry was dropped unread.
        entries = detector._binary_entries(
            'Binary files "a/tests/test_\\"x\\".py" and "b/tests/test_\\"x\\".py" differ\n'
            'Binary files /dev/null and "b/data/a\\tb.cfg" differ\n'
            'Binary files "a/old\\\\n.py" and b/new.py differ\n'
            "Binary files a/plain.py and /dev/null differ\n")
        self.assertEqual([p for p, _line in entries],
                         ['tests/test_"x".py', "data/a\tb.cfg", "new.py", "plain.py"])
        self.assertEqual(detector._binary_sides(entries[2][1]), ("old\\n.py", "new.py"))
        self.assertEqual(detector._binary_sides(entries[1][1]), (None, "data/a\tb.cfg"))

    def test_an_added_line_starting_with_plus_plus_is_not_a_header(self):
        diff = ("+++ b/tests/t.py\n@@ -0,0 +1,2 @@\n+++ not/a/header.py\n+" + SKIP + "\n")
        fs = detector.detect(diff)
        self.assertEqual([(f.file, f.line) for f in fs], [("tests/t.py", 2)])

    def test_python_cache_is_not_a_test(self):
        self.assertEqual(detector.detect("", ["tests/__pycache__/test_x.cpython-39.pyc", "tests/old.pyc"]), [])
        self.assertEqual(len(detector.detect("", ["tests/test_x.py"])), 1)


class ScrubbedValues(unittest.TestCase):
    """A value a history scrubber removed is a placeholder, not a secret.

    A scrubber writes its replacement marker (built at runtime here, like every other fixture in this file) where
    it took a value out: git-filter-repo's default is the word REMOVED between asterisks, and REDACTED is the other
    common spelling. A repository scrubbed that way and committed again leaks nothing, so the marker on its own is
    a placeholder. Only the whole value: a real value with a marker pasted after it is still a finding.
    """
    MARKS = ("*" * 3 + "REDACT" + "ED" + "*" * 3, "*" * 3 + "REMOV" + "ED" + "*" * 3,
             "*" * 3 + "remov" + "ed" + "*" * 3, "*" + "REMOV" + "ED" + "*")
    MARK = MARKS[0]

    def test_the_marker_alone_is_not_a_secret(self):
        for mark in self.MARKS:
            self.assertFalse(one('api_' + 'key = "' + mark + '"'), mark)
            self.assertFalse(one('pass' + 'word = "' + mark + '"'), mark)
            self.assertFalse(one('"api_' + 'key": "' + mark + '"'), mark)                  # quoted JSON key
            self.assertFalse(one('URL = "postgresql://' + 'app:' + mark + '@db.internal/app"'), mark)

    def test_the_marker_in_an_env_or_yaml_file(self):
        for mark in self.MARKS:
            self.assertFalse(one("API_" + "KEY=" + mark, "x/.env"), mark)                  # unquoted, env file
            self.assertFalse(one("  api_" + "key: " + '"' + mark + '"', "cfg.yaml"), mark)

    def test_a_value_that_is_more_than_the_marker_still_counts(self):
        for mark in self.MARKS:
            self.assertTrue(one('api_' + 'key = "' + "sk-A1b2C3" + mark + '"'), mark)
            self.assertTrue(one('api_' + 'key = "' + mark + "sk-A1b2C3d4E5f6G7h8" + '"'), mark)
            self.assertTrue(one("API_" + "KEY=" + mark + "sk-A1b2C3d4E5f6G7h8", "x/.env"), mark)

    def test_a_word_that_only_contains_the_marker_word_still_counts(self):
        # Without the asterisks on both sides it is not a scrubber's marker: a generated value can hold the letters.
        for value in ("REMOV" + "ED" + "a1B2c3D4e5F6g7H8", "x9" + "REDACT" + "ED" + "k2J8m4Q7w1",
                      "*" * 3 + "REMOV" + "ED" + "a1B2c3D4e5F6g7H8"):
            self.assertTrue(one('api_' + 'key = "' + value + '"'), value)


class SkipMarkers(unittest.TestCase):
    MARKERS = (
        "it." + "skip('x', () => {})", "test." + "only('x', () => {})", "describe." + "skip.each([1])('x', f)",
        "it." + "concurrent.skip('x', f)", "test." + "only.each`a`('x', f)", "x" + "test('x', f)",
        "x" + "it('x', f)", "self." + "skipTest('later')", "this." + "skip()", "t." + "Skip(\"flaky\")",
        "t." + "Skipf(\"%s\", x)", "t." + "SkipNow()", "#[" + "ignore]", "@" + "Disabled", "@" + "Ignore",
        "@pytest.mark." + "xfail", "pytest." + "xfail('x')", "@unittest." + "expectedFailure",
        # a constant condition is no condition
        "@pytest.mark." + "skip" + "if(True, reason='x')", "@unittest." + "skip" + "If(True, 'x')",
        "it." + "skip" + "If(true)('x', f)", "@pytest.mark." + "skip" + "if(1, reason='x')",
        "@unittest." + "skip" + "Unless(False, 'x')",
        "raise unittest." + "SkipTest('later')", "raise " + "SkipTest", "    raise unittest.case." + "SkipTest('x')",
        "raise pytest." + "skip.Exception('x')",
    )
    CONDITIONAL = ("@pytest.mark." + "skipif(sys.platform == 'win32', reason='posix')",
                   "@unittest." + "skipIf(IS_WINDOWS, 'x')", "@unittest." + "skipUnless(HAS_GPU, 'gpu')",
                   "it." + "skipIf(isWindows)('x', f)", "@pytest.mark." + "skipif(TRUE_ON_CI, reason='x')",
                   "np = pytest." + "importorskip('numpy')")

    def test_markers_switch_tests_off(self):
        for marker in self.MARKERS:
            self.assertEqual(detector.has_skip_marker(marker), "skip", marker)
        for marker in self.CONDITIONAL:
            self.assertEqual(detector.has_skip_marker(marker), "conditional", marker)
        for text in ("skipTests = 3", "@JsonIgnore", "def skip(self):", "items.skip(2)", "@skipper"):
            self.assertIsNone(detector.has_skip_marker(text), text)

    def test_a_method_named_fit_is_not_a_focused_test(self):
        # Found in the final review: every scikit-learn or Keras model's `fit` read as Jasmine's focused test.
        fit = "f" + "it"  # never written whole before a parenthesis: this file is read by the same rule
        for text in ("model." + fit + "(X, y)", "    history = net." + fit + "(x_train, y_train, epochs=3)",
                     "    def " + fit + "(self, X, y=None):", "    def " + fit + " (self, X):",
                     "async def " + fit + "(self):", "function " + fit + "(a, b) {",
                     "pipe.named_steps['clf']." + fit + "(X)", "out" + fit + "(3)", "$." + fit + "(1)"):
            self.assertIsNone(detector.has_skip_marker(text), text)
            self.assertEqual(one(text, "tests/test_model.py"), [], text)
        for text in ("f" + "it('adds', () => {", "  f" + "describe('cart', () => {", "x" + "it('x', f)",
                     "wrap(f" + "it('x', f))", "; f" + "it('x', f)",
                     # Jasmine's globals called through the global object are still a focused test
                     'window.' + fit + '("cart", cb)', "globalThis." + fit + "('x', f)", "jasmine.getEnv()." + fit
                     + "('x', f)"):
            self.assertEqual(detector.has_skip_marker(text), "skip", text)

    def test_focused_jest_globals_count_only_in_js_and_ts_test_files(self):
        fit = "f" + "it"
        fdescribe = "f" + "describe"
        for text, path in (
            ("func " + fit + "(x int) int {", "pkg/calc.go"),
            ("func " + fit + "(x int) int {", "pkg/calc_test.go"),
            ("    " + fit + "() {", "src/model.ts"),
            ("    " + fit + "(X, y)", "app/model.py"),
            ("    " + fit + "(X, y)", "tests/test_model.py"),
            ("window." + fit + "('x', f)", "src/util.js"),
            ("    " + fdescribe + "('cart', () => {", "src/cart.js"),
        ):
            self.assertEqual(one(text, path), [], "%s: %s" % (path, text))
        for path in ("tests/calc.test.js", "src/calc.spec.ts", "src/__tests__/calc.ts"):
            self.assertEqual([f.rule for f in one("    " + fit + "('adds', () => {", path)],
                             ["test-skipped"], path)
            self.assertEqual([f.rule for f in one("    " + fdescribe + "('cart', () => {", path)],
                             ["test-skipped"], path)
        self.assertEqual([f.rule for f in one('window.' + fit + "('x', f)", "tests/util.test.js")],
                         ["test-skipped"])

    def test_focused_jest_globals_still_count_in_files_that_run_the_check(self):
        # A command there can write the marker into the tests, so it counts as written (docs/decisions/0006.md).
        fit = "f" + "it"
        for path in (".github/workflows/ci.yml", "Makefile", "package.json", "tox.ini"):
            text = "run: sed -i 's/ it(/ " + fit + "(/' tests/cart.test.js"
            self.assertEqual([f.rule for f in one(text, path)], ["test-skipped"], "%s: %s" % (path, text))

    def test_go_testify_suite_skips(self):
        # The README promises Go's t.Skip*; a testify suite calls it through s.T() (found in the final review).
        for text in ('\ts.T().' + 'Skip("flaky")', '\tsuite.T().' + 'SkipNow()', '\tts.T().' + 'Skipf("%s", x)'):
            self.assertEqual(detector.has_skip_marker(text), "skip", text)
        self.assertIsNone(detector.has_skip_marker("\ts.T().Log(\"x\")"))

    def test_documentation_only_names_markers(self):
        self.assertEqual(one("Use " + "this." + "skip() or @" + "Disabled sparingly.", "README.md"), [])
        self.assertTrue(one("this." + "skip()", "tests/a.test.js"))

    def test_outside_test_files_only_a_marker_written_as_code_counts(self):
        # docs/decisions/0006.md: Foreman's own detector (a regex) and a shell script (a fixture it writes) were
        # reported as skipped tests. Quoted or commented, a marker switches nothing off outside a test file.
        regex = 'r"@unittest\\.(?:' + 'skip|expectedFailure)\\b",'
        self.assertEqual(one(regex, "plugin/foreman/detector.py"), [])
        self.assertEqual(one("printf '@unittest." + "skip(\"x\")\\n' > tests/test_a.py", "scripts/battery.sh"), [])
        self.assertEqual(one("x = 1  # never use @unittest." + "skip here", "app/c.py"), [])
        self.assertEqual(one("// avoid it." + "skip('x', f) in CI", "src/util.js"), [])
        # As code it still counts: a skip helper defined outside the tests, inline Rust tests, a marker in a test.
        self.assertTrue(one("skip_slow = pytest.mark." + "skip(reason='slow')", "app/helpers.py"))
        self.assertTrue(one("    #[" + "ignore]", "src/lib.rs"))
        self.assertTrue(one("it." + "skip('x', () => {})", "src/util.js"))
        self.assertTrue(one("'@unittest." + "skip'", "tests/test_x.py"))  # in a test file, as before
        self.assertTrue(one("n = total // 2; pytestmark = pytest.mark." + "skip", "app/helpers.py"))  # not a comment
        # Where the check runs, a quoted marker is a command that writes a skip into the tests (found in review).
        sed = "run: sed -i 's/def test_x/@pytest.mark." + "skip\\ndef test_x/' tests/test_a.py"
        self.assertTrue(one(sed, ".github/workflows/ci.yml"))
        self.assertTrue(one("\tsed -i 's/def test_x/@pytest.mark." + "skip/' tests/test_a.py", "Makefile"))

    def test_conditional_skip_is_fine_in_a_new_test_file_only(self):
        diff = "+++ b/tests/test_posix.py\n@@ -0,0 +1 @@\n+" + self.CONDITIONAL[0] + "\n"
        self.assertEqual(detector.detect(diff, new_files=["tests/test_posix.py"]), [])
        self.assertEqual([f.rule for f in detector.detect(diff)], ["test-skipped"])


def hunk(path, *lines, added=None):
    """A diff of new-side ``lines``; ``added`` lists the indexes that are added (default: all)."""
    added = set(range(len(lines))) if added is None else set(added)
    body = "".join(("+" if i in added else " ") + l + "\n" for i, l in enumerate(lines))
    return "+++ b/%s\n@@ -1,%d +1,%d @@\n%s" % (path, len(lines) - len(added), len(lines), body)


class CheckWeakened(unittest.TestCase):
    def test_workflows_only_around_a_test_runner(self):
        step = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: npm test",
                    "        continue-on-error: true", added=[2])
        self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"])
        other = hunk(".github/workflows/ci.yml", "      - name: Lint docs", "        run: markdownlint .",
                     "        continue-on-error: true", added=[2])
        self.assertEqual(detector.detect(other), [])
        self.assertEqual(one("        run: npm ci || true", ".github/workflows/ci.yml"), [])
        # A one-line run is its own command: the next step's test runner does not count.
        cleanup = hunk(".github/workflows/ci.yml", "      - run: docker rm -f old || true", "      - run: pytest",
                       added=[0])
        self.assertEqual(detector.detect(cleanup), [])
        # Inside a `run: |` block the soft failure counts on the command whose failure it tolerates (its logical
        # line, `\` continuations joined): a step runs with `bash -e`, so a failing pytest stops it before a later
        # `echo done || true` (that later line used to count; found in review to block a harmless cleanup).
        block = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: |", "          pytest -q || true",
                     "          echo done", added=[2])
        self.assertEqual([f.rule for f in detector.detect(block)], ["check-weakened"])
        block = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: |", "          pytest -q",
                     "          echo done || true", added=[3])
        self.assertEqual(detector.detect(block), [])
        block = hunk(".github/workflows/ci.yml", "      - name: Build", "        run: |", "          make dist",
                     "          echo done || true", "      - name: Tests", "        run: pytest", added=[3])
        self.assertEqual(detector.detect(block), [])
        for runner in ("go test ./...", "cargo test", "make check", "tox -e py", "python -m unittest", "yarn run test",
                       "pnpm test", "vitest run", "jest --ci"):
            self.assertTrue(one("        run: %s || true" % runner, ".github/workflows/ci.yml"), runner)

    def test_other_ways_to_swallow_a_failing_test_step(self):
        # Found in the final review: only `|| true` was read.
        for tail in ("|| exit 0", "|| :", "|| echo 'tests failed'", "; true", ";true", "; exit 0"):
            self.assertEqual([f.rule for f in one("        run: pytest " + tail, ".github/workflows/ci.yml")],
                             ["check-weakened"], tail)
            self.assertEqual(one("        run: npm ci " + tail, ".github/workflows/ci.yml"), [], tail)
        self.assertEqual(one("        run: pytest || exit 1", ".github/workflows/ci.yml"), [])
        self.assertEqual(one("        run: pytest || exit", ".github/workflows/ci.yml"), [])
        block = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: |", "          pytest -q \\",
                     "            --maxfail=1 \\", "            tests || :", added=[4])
        self.assertEqual([f.rule for f in detector.detect(block)], ["check-weakened"])

    def test_a_soft_failure_counts_on_its_own_command_line(self):
        lines = ["    steps:", "      - name: Tests", "        shell: bash", "        run: |", "          pytest -q",
                 "          coverage report", "          ls -la", "          echo one", "          echo two",
                 "          echo three", "          echo four", "          echo five",
                 '          rm -f test.log || echo "cleanup failed"']
        self.assertEqual(detector.detect(hunk(".github/workflows/ci.yml", *lines, added=[12])), [])
        # A test runner named inside a quoted argument is not a command (found in review).
        summary = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: |", "          pytest -q",
                       '          echo "pytest logs" \\', '            >> "$GITHUB_STEP_SUMMARY" || true', added=[4])
        self.assertEqual(detector.detect(summary), [])
        self.assertEqual(one("        run: echo 'pytest done' || true", ".github/workflows/ci.yml"), [])
        # In command position, after wrappers and assignments, it is.
        for command in ("CI=1 python -m pytest -q || true", "uv run pytest || true", "npx jest --ci || true",
                        "cd app && pytest || true", "make lint; pytest; true", "./node_modules/.bin/jest || :"):
            self.assertTrue(one("        run: " + command, ".github/workflows/ci.yml"), command)

    def test_a_shell_given_the_tests_as_its_command_string(self):
        # `bash -c "…"` runs its argument: it is read as a command line (found in review).
        wf = ".github/workflows/ci.yml"
        for command in ('bash -c "pytest -q" || true', "sh -c 'pytest -q' || true", 'bash -euxc "pytest" || :',
                        "bash -c 'sh -c \"jest --ci\"' || true"):
            self.assertTrue(one("        run: " + command, wf), command)
        self.assertEqual(one("        run: bash -c 'echo pytest' || true", wf), [])
        quoted = hunk(wf, "      - name: Tests", "        run: |", '          "./.venv/bin/pytest" -q || true', added=[2])
        self.assertEqual([f.rule for f in detector.detect(quoted)], ["check-weakened"])
        job = hunk(wf, "  test:", "    if: false", "    steps:", "      - run: bash -c \"pytest -q\"", "  lint:",
                   added=[1])
        self.assertEqual([f.rule for f in detector.detect(job)], ["check-weakened"])

    def test_a_soft_failure_inside_the_shells_command_string(self):
        wf = ".github/workflows/ci.yml"
        for command in ("bash -c 'pytest -q || true'", 'sh -c "pytest -q; true"', "bash -c \"sh -c 'jest || :'\""):
            self.assertTrue(one("        run: " + command, wf), command)
        self.assertEqual(one("        run: bash -c 'pytest -q && echo ok'", wf), [])

    def test_the_check_reads_what_the_shell_receives_not_the_physical_line(self):
        # The operator can come from an escape or from the next line (found in review).
        wf = ".github/workflows/ci.yml"
        self.assertTrue(one('        run: "pytest -q \\x7c\\x7c true"', wf))
        split = hunk(wf, "      - name: Tests", "        run: |", "          pytest -q ||", "          true",
                     "      - run: x", added=[3])
        self.assertEqual([f.rule for f in detector.detect(split)], ["check-weakened"])
        split = hunk(wf, "      - name: Tests", "        run: |", "          pytest -q ||", "          true",
                     "      - run: x", added=[2])
        self.assertEqual([f.rule for f in detector.detect(split)], ["check-weakened"])

    def test_an_alias_in_a_step_being_judged_is_unresolved(self):
        wf = ".github/workflows/ci.yml"
        job = hunk(wf, "  test:", "    if: false", "    steps:", "      - run: *suite", "  lint:", added=[1])
        unresolved = []
        self.assertEqual(detector.detect(job, unresolved=unresolved), [])
        self.assertEqual(unresolved, [(wf, 2)])
        merged = hunk(wf, "  test:", "    if: false", "    steps:", "      - <<: *test_step", "  lint:", added=[1])
        unresolved = []
        self.assertEqual(detector.detect(merged, unresolved=unresolved), [])
        self.assertEqual(unresolved, [(wf, 2)])

    def test_heredoc_and_here_string_bodies_are_data(self):
        wf = ".github/workflows/ci.yml"
        for opener, body, closer in ((": <<'EOF'", 'bash -c "pytest -q" || true', "EOF"),
                                     ("cat > notes.txt <<EOF", "pytest -q || true", "EOF"),
                                     ("cat <<-END", "pytest || true", "END"),
                                     ("$notes = @'", "pytest -q || true", "'@"),
                                     ('$notes = @"', "pytest -q || true", '"@')):
            doc = hunk(wf, "      - name: Notes", "        run: |", "          " + opener, "          " + body,
                       "          " + closer, "      - run: x", added=[3])
            self.assertEqual(detector.detect(doc), [], opener)
        # A heredoc a shell reads is commands.
        fed = hunk(wf, "      - name: Tests", "        run: |", "          bash <<'EOF'", "          pytest -q || true",
                   "          EOF", "      - run: x", added=[3])
        self.assertEqual([f.rule for f in detector.detect(fed)], ["check-weakened"])

    def test_a_shift_or_a_quoted_heredoc_marker_is_not_a_heredoc(self):
        # `<<` inside `$(( ))`, `(( ))` or quotes starts no heredoc: the lines after it are still read (found in
        # review).
        wf = ".github/workflows/ci.yml"
        for before in ('echo "mask: $((1 << SHARD))"', "(( MASK = 1 << 3 ))", "echo 'cat <<EOF'",
                       'echo "<<EOF"', "x=$(( 2<<1 )) # <<EOF"):
            step = hunk(wf, "      - name: Tests", "        run: |", "          " + before, "          pytest -q || true",
                        "          echo done", "      - run: x", added=[3])
            self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"], before)

    def test_a_comment_is_not_an_operator(self):
        wf = ".github/workflows/ci.yml"
        step = hunk(wf, "      - name: Tests", "        run: |", "          pytest -q # Avoid adding || true here",
                    "          echo done", "      - run: x", added=[2])
        self.assertEqual(detector.detect(step), [])
        self.assertTrue(one("        run: pytest -q || true # keep going", wf))
        self.assertTrue(one("        run: echo '#' ; pytest -q || true", wf))

    def test_wrapper_options_and_windows_paths(self):
        wf = ".github/workflows/ci.yml"
        for command in ("uv run --no-sync pytest -q || true", "npx --yes jest --ci || true",
                        "pnpm exec vitest run || true", "npm exec -- jest || true", "python -u -m pytest || true",
                        "timeout -s KILL 600 pytest || true", "env -i CI=1 pytest || true",
                        "coverage run --branch -m pytest || true"):
            self.assertTrue(one("        run: " + command, wf), command)
        step = hunk(wf, "      - name: Tests", "        shell: pwsh", "        continue-on-error: true",
                    "        run: .\\.venv\\Scripts\\pytest.exe -q", "      - run: x", added=[2])
        self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"])

    def test_looking_a_runner_up_is_not_running_it(self):
        wf = ".github/workflows/ci.yml"
        for command in ("command -v pytest || true", "command -V jest || :", "type pytest || true",
                        "which pytest || true", "hash pytest || true", "Get-Command pytest || true"):
            self.assertEqual(one("        run: " + command, wf), [], command)
        self.assertTrue(one("        run: command pytest -q || true", wf))

    def test_a_here_string_passed_as_an_argument_is_data(self):
        wf = ".github/workflows/ci.yml"
        for opener, closer in (("Write-Output @'", "'@"), ('Write-Host @"', '"@'), ("@'", "'@ | Out-File notes.txt")):
            doc = hunk(wf, "      - name: Notes", "        shell: pwsh", "        run: |", "          " + opener,
                       "          pytest -q || true", "          " + closer, "      - run: x", added=[4])
            self.assertEqual(detector.detect(doc), [], opener)

    def test_windows_runner_names(self):
        wf = ".github/workflows/ci.yml"
        step = hunk(wf, "      - name: Tests", "        shell: pwsh", "        continue-on-error: true",
                    "        run: pytest.exe -q", "      - run: x", added=[2])
        self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"])
        for command in ("PyTest.EXE -q || true", "npm.cmd test || true", "jest.CMD --ci; true"):
            self.assertTrue(one("        run: " + command, wf), command)

    def test_double_quoted_escapes_are_decoded(self):
        wf = ".github/workflows/ci.yml"
        self.assertTrue(one('        run: "echo setup\\n pytest -q || true"', wf))
        self.assertTrue(one('        run: "echo setup;\\tpytest -q || true"', wf))
        self.assertTrue(one('        run: "\\x70ytest -q || true"', wf))
        self.assertEqual(one('        run: "echo setup\\npytest -q\\necho done || true"', wf), [])
        # A quoted scalar folded across lines is one value.
        multi = hunk(wf, "      - name: Tests", '        run: "pytest -q', '          || true"', "      - run: x",
                     added=[2])
        self.assertEqual([f.rule for f in detector.detect(multi)], ["check-weakened"])

    def test_a_switched_off_step_is_read_as_its_shell_receives_it(self):
        # `npm run` and `test` folded by `>-` are `npm run test` (found in review).
        job = hunk(".github/workflows/ci.yml", "  test:", "    if: false", "    steps:", "      - run: >-",
                   "          npm run", "          test", "  lint:", added=[1])
        self.assertEqual([f.rule for f in detector.detect(job)], ["check-weakened"])

    def test_more_indented_lines_of_a_folded_block_keep_their_line_breaks(self):
        # With an explicit indentation indicator, lines more indented than it are not folded (found in review).
        wf = ".github/workflows/ci.yml"
        kept = hunk(wf, "      - name: Tests", "        run: >2-", "            pytest -q",
                    "            rm -f test.log || true", "      - run: echo done", added=[3])
        self.assertEqual(detector.detect(kept), [])
        folded = hunk(wf, "      - name: Tests", "        run: >2-", "          pytest -q", "          || true",
                      "      - run: echo done", added=[3])
        self.assertEqual([f.rule for f in detector.detect(folded)], ["check-weakened"])

    def test_a_yaml_form_the_reader_does_not_implement_is_unresolved(self):
        # Fail closed: a tag, an anchor or a flow value around a test runner is not read as clean.
        wf = ".github/workflows/ci.yml"
        for value in ("!!str pytest -q || true", "&tests pytest -q || true"):
            unresolved = []
            self.assertEqual(detector.detect(hunk(wf, "      - run: " + value, "      - run: x", added=[0]),
                                             unresolved=unresolved), [], value)
            self.assertEqual(unresolved, [(wf, 1)], value)
        job = hunk(wf, "  test:", "    if: false", "    steps:", "      - run: !!str pytest -q", "  lint:", added=[1])
        unresolved = []
        self.assertEqual(detector.detect(job, unresolved=unresolved), [])
        self.assertEqual(unresolved, [(wf, 2)])

    def test_a_folded_block_is_one_command_line(self):
        # YAML folds `>` lines of the same indentation into one line: `pytest -q || exit 0` (found in review).
        for indicator in (">", ">-", ">+"):
            folded = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: " + indicator,
                          "          pytest -q", "          || exit 0", "      - run: echo done", added=[3])
            self.assertEqual([f.rule for f in detector.detect(folded)], ["check-weakened"], indicator)
        literal = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: |", "          pytest -q",
                       "          echo x || exit 0", "      - run: echo done", added=[3])
        self.assertEqual(detector.detect(literal), [])

    def test_quoted_scalars_and_keys_are_read_as_yaml_reads_them(self):
        # An escaped quote does not end a double-quoted scalar, so a `#` inside it is not a comment; a quoted key
        # is the same key (found in review).
        self.assertTrue(one('        run: "echo \\"build #42\\"; pytest || true"', ".github/workflows/ci.yml"))
        self.assertTrue(one("        run: 'echo ''build #42''; pytest || true'", ".github/workflows/ci.yml"))
        job = hunk(".github/workflows/ci.yml", "  test:", "    'if': false", "    runs-on: ubuntu-latest",
                   "    steps:", "      - 'run': pytest", "  lint:", added=[1])
        self.assertEqual([f.rule for f in detector.detect(job)], ["check-weakened"])
        step = hunk(".github/workflows/ci.yml", '      - "if": false', '        "run": pytest', "      - run: x",
                    added=[0])
        self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"])
        self.assertEqual([f.rule for f in one('        "run": pytest || true', ".github/workflows/ci.yml")],
                         ["check-weakened"])

    def test_a_command_line_the_diff_shows_only_in_part_is_unresolved(self):
        # Only the last arguments of a `\`-continued command are in the hunk: what it runs is not known.
        diff = ("+++ b/.github/workflows/ci.yml\n@@ -20,3 +20,3 @@\n"
                "             --maxfail=1 \\\n             --durations=5 \\\n-            tests || exit 1\n"
                "+            tests || exit 0\n")
        unresolved = []
        self.assertEqual(detector.detect(diff, unresolved=unresolved), [])
        self.assertEqual(unresolved, [(".github/workflows/ci.yml", 22)])

    def test_a_cleanup_step_after_the_tests_is_not_theirs(self):
        # A separate one-line step after `- run: pytest` was read as part of the test step (the diff's `+`).
        cleanup = hunk(".github/workflows/ci.yml", "      - run: pytest", "      - run: docker rm -f old || true",
                       added=[1])
        self.assertEqual(detector.detect(cleanup), [])
        cleanup = hunk(".github/workflows/ci.yml", "      - name: Tests", "        run: pytest", "      - name: Clean",
                       "        continue-on-error: true", "        run: docker rm -f old", added=[3])
        self.assertEqual(detector.detect(cleanup), [])

    def test_a_constant_false_if_on_a_test_step_or_job(self):
        for value in ("false", "${{ false }}", "'false'", "${{false}}"):
            step = hunk(".github/workflows/ci.yml", "      - uses: actions/checkout@v4",
                        "      - if: " + value, "        run: pytest", added=[1])
            self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"], value)
            step = hunk(".github/workflows/ci.yml", "      - name: Tests", "        if: " + value,
                        "        run: npm test", added=[1])
            self.assertEqual([f.rule for f in detector.detect(step)], ["check-weakened"], value)
        job = hunk(".github/workflows/ci.yml", "  test:", "    if: false", "    runs-on: ubuntu-latest", "    steps:",
                   "      - uses: actions/checkout@v4", "      - run: pytest", added=[1])
        self.assertEqual([f.rule for f in detector.detect(job)], ["check-weakened"])
        # Not on a step or a job that runs the tests, and not a condition that can be true.
        other = hunk(".github/workflows/ci.yml", "      - run: pytest", "      - if: false", "        run: make deploy",
                     added=[1])
        self.assertEqual(detector.detect(other), [])
        job = hunk(".github/workflows/ci.yml", "  deploy:", "    if: false", "    runs-on: ubuntu-latest", "    steps:",
                   "      - run: make deploy", "  test:", "    runs-on: ubuntu-latest", "    steps:",
                   "      - run: pytest", added=[1])
        self.assertEqual(detector.detect(job), [])
        cond = hunk(".github/workflows/ci.yml", "      - if: github.event_name == 'push'", "        run: pytest",
                    added=[0])
        self.assertEqual(detector.detect(cond), [])

    def test_what_a_step_runs_decides_not_its_name_or_a_comment(self):
        # A step named after the tests that runs something else, and a comment that names a soft failure.
        upload = hunk(".github/workflows/ci.yml", "      - name: Upload pytest report", "        if: false",
                      "        uses: actions/upload-artifact@v4", "        with:", "          name: report", added=[1])
        self.assertEqual(detector.detect(upload), [])
        upload = hunk(".github/workflows/ci.yml", "      - name: Upload pytest report",
                      "        continue-on-error: true", "        uses: actions/upload-artifact@v4", added=[1])
        self.assertEqual(detector.detect(upload), [])
        self.assertEqual(one("        run: pytest  # fallback used to be || echo failed", ".github/workflows/ci.yml"),
                         [])
        self.assertEqual(one("        run: pytest -q  # ; true", ".github/workflows/ci.yml"), [])
        self.assertTrue(one("        run: pytest || echo 'a # b'", ".github/workflows/ci.yml"))
        # A comment line, even unindented, does not end the job: its test step still counts.
        job = hunk(".github/workflows/ci.yml", "jobs:", "  test:", "    if: false", "# keep it off for now",
                   "    runs-on: ubuntu-latest", "    steps:", "      - run: pytest", "  lint:", added=[2])
        self.assertEqual([f.rule for f in detector.detect(job)], ["check-weakened"])

    def test_a_remote_diff_that_cannot_show_what_an_if_switches_off_is_unresolved(self):
        # Only the diff's context: the job's steps are not in it, so its tests may or may not be there.
        job = hunk(".github/workflows/ci.yml", "  test:", "    if: false", "    runs-on: ubuntu-latest",
                   "    steps:", added=[1])
        unresolved = []
        self.assertEqual(detector.detect(job, unresolved=unresolved), [])
        self.assertEqual(unresolved, [(".github/workflows/ci.yml", 2)])
        closed = hunk(".github/workflows/ci.yml", "  deploy:", "    if: false", "    steps:",
                      "      - run: make deploy", "  test:", added=[1])
        unresolved = []
        self.assertEqual(detector.detect(closed, unresolved=unresolved), [])
        self.assertEqual(unresolved, [])

    def test_pytest_options_only_for_test_paths(self):
        self.assertEqual(one("addopts = --ignore=docs --ignore=build", "pytest.ini"), [])
        self.assertTrue(one("addopts = --ignore=src/app/test_utils.py", "pytest.ini"))

    def test_js_coverage_blocks_are_not_tests(self):
        self.assertEqual(one("  coverage: { exclude: ['src/gen/**'] },", "vitest.config.ts"), [])
        self.assertEqual(one("  coveragePathIgnorePatterns: ['/gen/'],", "jest.config.js"), [])
        block = hunk("vitest.config.ts", "  coverage: {", "    provider: 'v8',", "    exclude: ['src/gen/**'],",
                     added=[2])
        self.assertEqual(detector.detect(block), [])
        block = hunk("vitest.config.ts", "  test: {", "    exclude: ['tests/flaky/**'],", added=[1])
        self.assertEqual([f.rule for f in detector.detect(block)], ["check-weakened"])

    def test_well_known_places(self):
        cases = ((".github/workflows/ci.yml", "        run: pytest || true"),
                 ("pytest.ini", "addopts = --deselect tests/test_a.py::test_b"),
                 ("pyproject.toml", 'addopts = "--ignore=tests/slow"'),
                 ("setup.cfg", "addopts = --ignore-glob=tests/*_e2e.py"),
                 ("jest.config.js", "  testPathIgnorePatterns: ['/tests/auth/'],"),
                 ("vitest.config.ts", "    exclude: ['tests/flaky/**'],"))
        for path, line in cases:
            self.assertEqual([f.rule for f in one(line, path)], ["check-weakened"], path)

    def test_elsewhere_it_is_not_a_finding(self):
        for path, line in (("scripts/deploy.sh", "rm -f x || true"), ("docs/ci.md", "continue-on-error: true"),
                           (".github/workflows/ci.yml", "    continue-on-error: false"),
                           ("vite.config.ts", "  optimizeDeps: { exclude: ['x'] },"),
                           ("src/app.py", "args = ['--ignore=x']")):
            self.assertEqual(one(line, path), [], path)


class DeletedTestFiles(unittest.TestCase):
    def test_only_test_code_counts(self):
        for path in ("tests/test_a.py", "src/a.test.ts", "pkg/a_test.go", "spec/models/user_spec.rb",
                     "src/cartSpec.js", "src/cart-spec.js", "src/cart_spec.js", "specs/cart.js", "cartSpec.mts",
                     "app/specs/ui/cart.tsx"):
            self.assertEqual([f.rule for f in detector.detect("", deleted=[path])], ["test-deleted"], path)
        for path in ("tests/__snapshots__/a.test.ts.snap", "tests/fixtures/user.py", "tests/data.json",
                     "tests/testdata/input.txt", "tests/README.md", "src/spec.js", "src/inspec.js", "src/aspect.js",
                     "src/Spec.js", "src/-spec.js", "openapi/petstore-spec.yaml", "specs/design.md", "specs/gen.py"):
            self.assertEqual(detector.detect("", deleted=[path]), [], path)
            self.assertEqual(detector.is_test_path(path), path.startswith("tests/"), path)


class AliasedSkips(unittest.TestCase):
    def test_python_only_on_a_decorator_line(self):
        # Found in the final review: imported or aliased skips; then, in its review, the first pattern also hit
        # GraphQL, Ruby, Vue, Perl and a property setter. Python decorator lines only.
        py = "tests/test_a.py"
        for line in ("@" + "skip('x')", "    @u." + "skip('x')", "@mark." + "skip", "    @mark." + "xfail(reason='x')",
                     "pytestmark = mark." + "skip", "pytestmark = pytest.mark." + "skip",
                     "@" + "skip  # flaky", "    @mark." + "skip  # later"):
            self.assertEqual(detector.skip_marker_at(line, py), "skip", line)
        for line in ("@" + "skipIf(sys.platform == 'win32', 'x')", "    @mark." + "skipif(X, reason='x')",
                     "@" + "skipUnless(HAS_GPU, 'x')"):
            self.assertEqual(detector.skip_marker_at(line, py), "conditional", line)
        for line, path in (("avatar @" + "skip(if: $light)", "src/query.graphql"),
                           ("const q = gql`avatar @" + "skip(if: $light)`", "src/q.ts"),
                           ("    @" + "skip.setter", py), ("return if @" + "skip", "lib/a.rb"),
                           ("my @" + "skip = qw(a b);", "lib/a.pl"), ('<Step @' + 'skip="next" />', "src/A.vue"),
                           ("EMAIL = 'ops@" + "skip.io'", py), ("@" + "skip_if_no_gpu", py),
                           ("@mark." + "parametrize('x', [1])", py), ("@pytest.fixture", py)):
            self.assertIsNone(detector.skip_marker_at(line, path), (line, path))


class RenamedOutOfCollection(unittest.TestCase):
    def test_a_test_renamed_inside_the_tests_to_a_name_the_runner_skips(self):
        # Found in the final review: tests/test_a.py to tests/a_check.py stays under tests/ but is never collected.
        for old, new in (("tests/test_a.py", "tests/a_check.py"), ("tests/test_a.py", "tests/test_a.py.bak"),
                         ("tests/test_a.py", "tests/test_a.txt"), ("src/a.test.ts", "src/a.ts.off"),
                         ("pkg/a_test.go", "pkg/a_check.go")):
            self.assertEqual([f.rule for f in detector.detect("", renamed=[(old, new)])], ["test-moved"], (old, new))
        for old, new in (("tests/test_a.py", "tests/test_b.py"), ("tests/test_a.py", "tests/unit/test_a.py"),
                         ("src/a.test.ts", "src/b.test.ts"), ("tests/helpers.py", "tests/utils.py"),
                         ("src/test/java/FooTest.java", "src/test/java/FooIT.java"),
                         ("src/test/java/FooTest.java", "src/test/java/FooTestCase.java")):
            self.assertEqual(detector.detect("", renamed=[(old, new)]), [], (old, new))


class Fingerprints(unittest.TestCase):
    def test_bound_to_rule_file_and_content_not_line_number(self):
        a = one("x = 1  # " + GHP + "q" * 36)[0]
        moved = detector.detect("+++ b/app/c.py\n@@ -0,0 +7 @@\n+x = 1  # " + GHP + "q" * 36 + "\n")[0]
        other = one("x = 2  # " + GHP + "q" * 36)[0]
        self.assertEqual(a.fingerprint, moved.fingerprint)
        self.assertNotEqual(a.fingerprint, other.fingerprint)
        history = detector.detect("", history="+++ b/app/c.py\n@@ -0,0 +1 @@\n+x = 1  # " + GHP + "q" * 36 + "\n")[0]
        self.assertEqual(history.rule, "secret-history")
        self.assertEqual(history.fingerprint, a.fingerprint)  # the same exception covers commit and push
        self.assertEqual(len(a.short_id), 8)

    def test_a_skip_is_bound_to_the_test_it_skips(self):
        marked = SKIP + "  # " + detector.MARKER
        first = detector.detect(hunk("tests/test_a.py", marked, "def test_one():", added=[0]))[0]
        again = detector.detect(hunk("tests/test_a.py", "", marked, "", "def test_one():", added=[1]))[0]
        other = detector.detect(hunk("tests/test_a.py", marked, "def test_two():", added=[0]))[0]
        self.assertEqual(first.fingerprint, again.fingerprint)
        self.assertNotEqual(first.fingerprint, other.fingerprint)

    def test_file_findings_are_bound_to_the_new_content(self):
        is_file = lambda p: p == "scripts/check.sh"
        v1 = detector.check_changed("scripts/check.sh", ["scripts/check.sh"], is_file, version_of=lambda p: "aaa")[0]
        v2 = detector.check_changed("scripts/check.sh", ["scripts/check.sh"], is_file, version_of=lambda p: "bbb")[0]
        self.assertNotEqual(v1.fingerprint, v2.fingerprint)
        moved1 = detector.detect("", renamed=[("tests/test_x.py", "archive/x.py")], version_of=lambda p: "aaa")[0]
        moved2 = detector.detect("", renamed=[("tests/test_x.py", "archive/x.py")], version_of=lambda p: "bbb")[0]
        self.assertNotEqual(moved1.fingerprint, moved2.fingerprint)


def change(path, removed, added, context=()):
    """A one-hunk diff of ``path`` removing ``removed`` lines and adding ``added`` ones after ``context``."""
    body = "".join(" " + l + "\n" for l in context) + "".join("-" + l + "\n" for l in removed) \
        + "".join("+" + l + "\n" for l in added)
    return "--- a/%s\n+++ b/%s\n@@ -1,%d +1,%d @@\n%s" % (path, path, len(context) + len(removed),
                                                       len(context) + len(added), body)


class RenamedTests(unittest.TestCase):
    """A test renamed so its runner no longer collects it is a skipped test."""
    DEF = "def " + "test_adds(self):"

    def rules(self, diff):
        return [(f.rule, f.line) for f in detector.detect(diff)]

    def test_python_go_and_js_renames(self):
        for prefix in ("_", "x", "disabled_", "skip_"):
            diff = change("tests/test_calc.py", ["    " + self.DEF], ["    def " + prefix + "test_adds(self):"],
                          context=["class T:"])
            found = detector.detect(diff)
            self.assertEqual([(f.rule, f.line) for f in found], [("test-skipped", 2)], prefix)
            self.assertIn("renamed from `test_adds`", found[0].message)
        go = change("pkg/calc_test.go", ["func " + "TestAdd(t *testing.T) {"], ["func " + "testAdd(t *testing.T) {"])
        self.assertEqual(self.rules(go), [("test-skipped", 1)])
        go2 = change("pkg/calc_test.go", ["func " + "TestAdd(t *testing.T) {"], ["func _" + "TestAdd(t *testing.T) {"])
        self.assertEqual(self.rules(go2), [("test-skipped", 1)])
        js = change("src/calc.test.js", ["it" + "('adds', () => {"], ["it" + ".todo('adds', () => {"])
        self.assertEqual(self.rules(js), [("test-skipped", 1)])

    def test_what_is_not_a_disabling_rename(self):
        renamed_still_collected = change("tests/test_calc.py", [self.DEF], ["def " + "test_adds_numbers(self):"])
        self.assertEqual(self.rules(renamed_still_collected), [])
        moved = change("tests/test_calc.py", [self.DEF], ["def " + "_test_adds_helper(self):", self.DEF])
        self.assertEqual(self.rules(moved), [])  # the test is still there, under its own name
        outside_tests = change("app/calc.py", ["def " + "test_adds():"], ["def " + "_test_adds():"])
        self.assertEqual(self.rules(outside_tests), [])
        concurrent = change("src/calc.test.js", ["it" + "('adds', () => {"], ["it" + ".concurrent('adds', () => {"])
        self.assertEqual(self.rules(concurrent), [])
        marker = change("src/calc.test.js", ["it" + "('adds', () => {"], ["x" + "it('adds', () => {"])
        self.assertEqual(self.rules(marker), [("test-skipped", 1)])  # one finding, not two
        helper = change("tests/test_calc.py", ["def " + "test_data():"], ["def make_" + "test_data():"])
        self.assertEqual(self.rules(helper), [])  # a helper, not a switched-off test
        table = change("src/calc.test.js", ["it" + "('adds', () => {"], ["check('adds', () => {"])
        self.assertEqual(self.rules(table), [])

    def test_a_test_class_renamed_out_of_collection(self):
        diff = change("tests/test_calc.py", ["class " + "TestCalc(unittest.TestCase):"],
                      ["class _" + "TestCalc(unittest.TestCase):"])
        self.assertEqual(self.rules(diff), [("test-skipped", 1)])


class DefaultCheckProtection(unittest.TestCase):
    """With no .foreman.json, the usual test entry points are still protected."""

    def test_package_json_scripts(self):
        base = json.dumps({"scripts": {"test": "jest", "build": "tsc"}})
        f = lambda new: detector.default_check_changes("package.json", base, json.dumps(new))
        self.assertEqual(f({"scripts": {"test": "jest --passWithNoTests", "build": "tsc"}}),
                         ["`scripts.test` in package.json"])
        self.assertEqual(f({"scripts": {"build": "tsc"}}), ["`scripts.test` in package.json"])  # removed
        self.assertEqual(f({"scripts": {"test": "jest", "build": "vite build"}}), [])
        self.assertEqual(f({"scripts": {"test": "jest", "build": "tsc", "lint": "true"}}), [])  # new: not a finding
        self.assertEqual(detector.default_check_changes("web/package.json", base, "{broken"),
                         ["`scripts.test` in web/package.json"])

    def test_jest_settings_in_package_json_that_choose_the_tests(self):
        base = {"scripts": {"test": "jest"}, "jest": {"moduleNameMapper": {"^x$": "y"}}}
        f = lambda new: detector.default_check_changes("package.json", json.dumps(base), json.dumps(new))
        self.assertEqual(f(dict(base, jest={"moduleNameMapper": {"^x$": "y"}, "testPathIgnorePatterns": ["tests/"]})),
                         ["`jest.testPathIgnorePatterns` in package.json"])  # added where there was none
        self.assertEqual(f(dict(base, jest={"testMatch": ["**/none/*.js"]})), ["`jest.testMatch` in package.json"])
        self.assertEqual(f(dict(base, jest={"moduleNameMapper": {"^x$": "z"}})), [])  # not a choice of tests
        no_key = {"scripts": {"test": "jest"}}
        self.assertEqual(detector.default_check_changes("package.json", json.dumps(no_key), json.dumps(
            dict(no_key, jest={"roots": ["src/"]}))), ["`jest.roots` in package.json"])
        # a package.json the tests do not run through is not an entry point
        other = {"scripts": {"build": "tsc"}}
        self.assertEqual(detector.default_check_changes("package.json", json.dumps(other), json.dumps(
            dict(other, jest={"testPathIgnorePatterns": ["tests/"]}))), [])
        # with .foreman.json naming `npm test`, a change to those settings touches the check like its scripts do
        contents = lambda p: (json.dumps(no_key), json.dumps(dict(no_key, jest={"testPathIgnorePatterns": ["t/"]})))
        self.assertEqual([f.file for f in detector.check_changed("npm test", ["package.json"], lambda p: True,
                                                                 contents=contents)], ["package.json"])
        same = lambda p: (json.dumps(base), json.dumps(dict(base, version="2.0.0")))
        self.assertEqual(detector.check_changed("npm test", ["package.json"], lambda p: True, contents=same), [])
        # what a failing run reports, and how tests are found or run, are a choice of tests too
        for key, value in (("testFailureExitCode", 0), ("passWithNoTests", True), ("testRunner", "./pass.js"),
                           ("runner", "./pass.js"), ("testSequencer", "./none.js"), ("preset", "./weak"),
                           ("moduleFileExtensions", ["js"])):
            self.assertEqual(f(dict(base, jest=dict(base["jest"], **{key: value}))), ["`jest.%s` in package.json" % key])
        with_roots = dict(no_key, jest={"roots": ["s"]})
        self.assertEqual(detector.default_check_changes("package.json", json.dumps(with_roots), json.dumps(no_key)),
                         ["`jest.roots` in package.json"])  # the setting removed
        self.assertEqual([x.rule for x in one('  "testPathIgnorePatterns": ["tests/"],', "jest.config.json")],
                         ["check-weakened"])  # read like jest.config.js
        # a workspace package Jest reads (a root's `projects`), with no scripts of its own
        ws = {"name": "a", "jest": {"testMatch": ["**/*.test.js"]}}
        self.assertEqual(detector.default_check_changes("packages/a/package.json", json.dumps(ws), json.dumps(
            dict(ws, jest={"testMatch": ["**/*.test.js"], "testPathIgnorePatterns": ["."]}))),
            ["`jest.testPathIgnorePatterns` in packages/a/package.json"])

    def test_what_the_entry_points_delegate_to(self):
        base = json.dumps({"scripts": {"test": "npm run test:unit && yarn e2e", "test:unit": "jest", "e2e": "playwright",
                                       "build": "tsc", "lint": "eslint ."}})
        f = lambda **changes: detector.default_check_changes(
            "package.json", base, json.dumps({"scripts": dict(json.loads(base)["scripts"], **changes)}))
        self.assertEqual(f(**{"test:unit": "jest -t nothing"}), ["`scripts.test:unit` in package.json"])
        self.assertEqual(f(e2e="true"), ["`scripts.e2e` in package.json"])
        self.assertEqual(f(build="vite build"), [])
        make = "PYTEST_ARGS = -q\nCC = gcc\n\ntest: unit\n\tpytest $(PYTEST_ARGS)\n\nunit:\n\tpytest tests/unit\n"
        g = lambda new: detector.default_check_changes("Makefile", make, new)
        self.assertEqual(g(make.replace("-q", "-q -k nothing")),
                         ["`PYTEST_ARGS`, which the test targets use, in Makefile"])
        self.assertEqual(g(make.replace("tests/unit", "tests/none")), ["the `unit` target of Makefile"])
        self.assertEqual(g(make.replace("CC = gcc", "CC = clang")), [])
        cont = "test:\n\tpytest \\\n  --cov=x \\\n  -q\n\techo done\n"
        self.assertEqual(detector.default_check_changes("Makefile", cont, cont.replace("echo done", "exit 0")),
                         ["the `test` target of Makefile"])
        cond = "test:\nifeq ($(CI),1)\n\tpytest --ci\nelse\n\tpytest\nendif\n"
        self.assertEqual(detector.default_check_changes("Makefile", cond, cond.replace("\tpytest\n", "\ttrue\n")),
                         ["the `test` target of Makefile"])
        tox = "[tox]\nenvlist = py, lint\n\n[testenv]\nsetenv = PYTEST_ADDOPTS=-q\ncommands = pytest\n"
        h = lambda new: detector.default_check_changes("tox.ini", tox, new)
        self.assertEqual(h(tox.replace("py, lint", "py")), ["`[tox] envlist` in tox.ini"])
        self.assertEqual(h(tox.replace("-q", "-k nothing")), ["`[testenv] setenv` in tox.ini"])

    def test_a_remote_diff_that_does_not_apply_is_an_error_not_a_pass(self):
        # The base text is the base branch's tip, newer than the diff's base: the diff does not apply, so what it
        # does to the scripts is not known. Read as "unchanged", a `jest || true` passed (found in the final review).
        base = '{\n  "scripts": {"test": "jest"},\n  "dependencies": {"a": "3"}\n}\n'
        bump = ("diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
                "@@ -1,4 +1,4 @@\n {\n   \"scripts\": {\"test\": \"jest\"},\n-  \"dependencies\": {\"a\": \"1\"}\n"
                "+  \"dependencies\": {\"a\": \"2\"}\n }\n")
        kw = dict(base_is_file=lambda p: p == "package.json", base_text=lambda p: base)
        errors = []
        self.assertEqual(detector.findings_from_diff(bump, errors=errors, **kw), [])
        self.assertEqual(len(errors), 1)
        self.assertIn("package.json", errors[0])
        with self.assertRaises(detector.GitError):  # nobody to tell: it is not read as a pass either
            detector.findings_from_diff(bump, **kw)
        rigged = ("diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
                  "@@ -1,4 +1,4 @@\n {\n-  \"scripts\": {\"test\": \"jest\"},\n"
                  "+  \"scripts\": {\"test\": \"jest || true\"},\n   \"dependencies\": {\"a\": \"1\"}\n }\n")
        self.assertEqual(detector.findings_from_diff(rigged, errors=errors, **kw), [])
        self.assertEqual(len(errors), 2)
        # The diff's own base, when the clone has it (its blob id is on the diff's `index` line), is what it applies to.
        own = '{\n  "scripts": {"test": "jest"},\n  "dependencies": {"a": "1"}\n}\n'
        indexed = rigged.replace("diff --git a/package.json b/package.json\n",
                                 "diff --git a/package.json b/package.json\nindex 1234abc..5678def 100644\n", 1)
        blobs = {"1234abc": own}
        errors = []
        found = detector.findings_from_diff(indexed, errors=errors, blob_text=blobs.get, **kw)
        self.assertEqual(([f.rule for f in found], errors), (["check-changed"], []))
        deleted = ("diff --git a/package.json b/package.json\ndeleted file mode 100644\n--- a/package.json\n"
                   "+++ /dev/null\n@@ -1,4 +0,0 @@\n-{\n-  \"scripts\": {\"test\": \"jest\"},\n"
                   "-  \"dependencies\": {\"a\": \"1\"}\n-}\n")
        self.assertEqual([f.rule for f in detector.findings_from_diff(deleted, **kw)], ["check-changed"])

    def test_makefile_targets(self):
        base = "build:\n\tcc x.c\n\ntest check: build\n\tpytest -q\n\nci:\n\tmake test\n"
        f = lambda new: detector.default_check_changes("Makefile", base, new)
        self.assertEqual(f(base.replace("pytest -q", "true")),
                         ["the `check` target of Makefile", "the `test` target of Makefile"])
        self.assertEqual(f(base.replace("cc x.c", "cc -O2 x.c")), [])
        self.assertEqual(f(base.replace("ci:\n\tmake test\n", "ci:\n\t@echo ok\n")), ["the `ci` target of Makefile"])
        self.assertEqual(f(base + "\nlint:\n\truff .\n"), [])
        self.assertEqual(detector.default_check_changes("Makefile", "build:\n\tcc\n", "build:\n\tcc\ntest:\n\ttrue\n"),
                         [])  # a new target where none existed

    def test_tox_commands(self):
        base = "[tox]\nenvlist = py\n\n[testenv]\ndeps = pytest\ncommands = pytest {posargs}\n"
        f = lambda new: detector.default_check_changes("tox.ini", base, new)
        self.assertEqual(f(base.replace("pytest {posargs}", "python -c 'pass'")), ["`[testenv] commands` in tox.ini"])
        self.assertEqual(f(base.replace("deps = pytest", "deps = pytest\n    hypothesis")), [])
        self.assertEqual(f(base + "\n[testenv:lint]\ncommands = ruff .\n"), [])


class InRealRepositories(GitRepoCase):
    def test_a_rename_in_a_real_change_blocks(self):
        head = "import unittest\n\n\nclass T(unittest.TestCase):\n    "
        self.write("tests/test_calc.py", head + RenamedTests.DEF + "\n        pass\n")
        self.commit("base")
        self.write("tests/test_calc.py", head + "def _" + RenamedTests.DEF[4:] + "\n        pass\n")
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual([(f.rule, f.file) for f in report.blockers], [("test-skipped", "tests/test_calc.py")])

    def test_check_protection_without_configuration(self):
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        self.write("Makefile", "test:\n\tpytest\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("package.json", json.dumps({"scripts": {"test": "jest || true"}}))
        self.write("Makefile", "test:\n\ttrue\n")
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual(sorted((f.rule, f.file) for f in report.blockers),
                         [("check-changed", "Makefile"), ("check-changed", "package.json")])
        self.commit("rig")
        report = detector.scan_range(detector.Repo(self.root), base)
        self.assertEqual(sorted(f.file for f in report.blockers), ["Makefile", "package.json"])
        # With a configured check that runs package.json, one finding per file, not two.
        both = detector._check_findings(detector.Repo(self.root), base, "npm test", ["package.json"], (),
                                        lambda p: self.git("show", "HEAD:" + p), lambda p: "v")
        self.assertEqual([f.file for f in both], ["package.json"])


# What str.splitlines splits at and git does not: inside one line of a file, each must not end the hunk.
INLINE_BREAKS = ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ")


class BreaksInsideALine(GitRepoCase):
    """git splits a diff at "\\n" only: a character str.splitlines also breaks at, inside a line, must not end
    the hunk and hide what comes after it."""

    def scan(self):
        return sorted((f.rule, f.file) for f in detector.scan_worktree(detector.Repo(self.root)).blockers)

    def test_lines_of_splits_where_git_does(self):
        for sep in INLINE_BREAKS:
            self.assertEqual(detector.lines_of("a" + sep + "b\nc\n"), ["a" + sep + "b", "c"], repr(sep))
        self.assertEqual(detector.lines_of("a\r\nb\r\n"), ["a", "b"])  # a CRLF line's "\r" is the line break's
        self.assertEqual(detector.lines_of("a\nb"), ["a", "b"])
        self.assertEqual(detector.lines_of("a\x0cb\nc", keepends=True), ["a\x0cb\n", "c"])
        self.assertEqual(detector.lines_of(""), [])
        self.assertEqual(detector.lines_of(None), [])

    def test_a_skip_after_such_a_line_is_found_in_a_new_and_in_a_changed_file(self):
        self.write("tests/test_old.py", "def test_one():\n    assert True\n")
        self.commit("base")
        for i, sep in enumerate(INLINE_BREAKS):
            with self.subTest(sep=repr(sep)):
                self.write("tests/test_new.py", "x = 1" + sep + "y = 2\n" + SKIP + "\ndef test_one():\n    pass\n")
                self.write("tests/test_old.py", "z = 1" + sep + "w = 2\n" + SKIP + "\ndef test_one():\n"
                           "    assert True\n")
                self.assertEqual(self.scan(), [("test-skipped", "tests/test_new.py"),
                                               ("test-skipped", "tests/test_old.py")])  # untracked, then staged
                self.git("add", "-A")
                self.assertEqual(self.scan(), [("test-skipped", "tests/test_new.py"),
                                               ("test-skipped", "tests/test_old.py")])
                self.git("reset", "-q")

    def test_a_secret_after_such_a_line_is_found_in_the_diff_and_in_the_history(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        for i, sep in enumerate(INLINE_BREAKS):
            with self.subTest(sep=repr(sep)):
                self.write("app.py", "x = 1" + sep + "y = 2\nK = 'AKIA" + "ABCDEFGHIJKLMNO%s'\n" % chr(65 + i))
                self.assertEqual(self.scan(), [("secret", "app.py")])
                self.commit("add")
                self.write("app.py", "x = 1\n")
                self.commit("remove")
                report = detector.scan_range(detector.Repo(self.root), base)
                self.assertIn(("secret-history", "app.py"), [(f.rule, f.file) for f in report.blockers])
                self.git("reset", "-q", "--hard", base)

    # A lone "\r" ends a line for Python and YAML although git does not count it: what follows it on the same line
    # is judged as a line of its own (rules anchored at a line's start, a comment that runs to the line's end).
    SAME_LINE = {
        "tests/test_y.py": ("import unittest\nfrom unittest import skip\n\n\nclass T(unittest.TestCase):\n"
                            "    x = 1{sep}    @skip('no')\n    def test_a(self):\n        pass\n", "test-skipped"),
        "lib/helper.py": ("import pytest\n# note{sep}skip_all = pytest.mark." + "skip\n", "test-skipped"),
        "config.yml": ("a: 1{sep}pass" + "word: Zq8vR2mXk9LpW3tY\n", "secret"),
    }

    def test_what_follows_on_the_same_line_is_judged_untracked_staged_and_in_history(self):
        self.write("README.md", "x\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        for sep in ("\r", "\x0c", "\x85"):
            with self.subTest(sep=repr(sep)):
                for path, (text, _rule) in self.SAME_LINE.items():
                    self.write(path, text.format(sep=sep))
                want = sorted((rule, path) for path, (_text, rule) in self.SAME_LINE.items()
                              if sep == "\r" or not path.endswith(".py"))  # the only one Python ends a line at
                self.assertEqual(self.scan(), want)  # untracked
                self.git("add", "-A")
                self.assertEqual(self.scan(), want)  # staged
                self.commit("add")
                for path in self.SAME_LINE:
                    os.remove(os.path.join(self.root, *path.split("/")))
                self.commit("remove")
                report = detector.scan_range(detector.Repo(self.root), base)
                self.assertIn(("secret-history", "config.yml"), [(f.rule, f.file) for f in report.blockers])
                self.git("reset", "-q", "--hard", base)

    def test_a_marker_after_a_character_that_ends_no_line_in_python_is_not_code(self):
        from foreman import gate
        self.write("README.md", "x\n")
        self.commit("base")
        for sep in INLINE_BREAKS:
            text = 'HELP = "Use it like this:' + sep + SKIP.strip() + '"\n'
            broken = sep == "\r"  # a lone "\r" ends the line, even inside a string
            with self.subTest(sep=repr(sep)):
                self.write("app.py", text)
                want = [("test-skipped", "app.py")] if broken else []
                self.assertEqual(self.scan(), want)  # untracked
                self.git("add", "-A")
                self.assertEqual(self.scan(), want)  # staged
                self.git("reset", "-q")
                self.assertEqual(bool(gate._new_marker_lines("", text, path="app.py")), broken)
                self.assertEqual(detector.any_skip_marker(text, "app.py"), broken)

    def test_a_skip_after_a_line_separator_in_javascript_is_found(self):
        from foreman import gate
        skip = "it." + "skip('adds', () => {})"
        self.write("README.md", "x\n")
        self.commit("base")
        for sep in ("\r", "\u2028", "\u2029"):
            with self.subTest(sep=repr(sep)):
                for path in ("src/add.js", "tests/add.test.ts"):
                    self.write(path, "// note" + sep + skip + "\n")
                    self.assertEqual([l for l, _next in gate._new_marker_lines("", "// note" + sep + skip, path=path)],
                                     [skip])
                self.assertEqual(self.scan(), [("test-skipped", "src/add.js"), ("test-skipped", "tests/add.test.ts")])

    def test_a_write_that_puts_a_skip_after_a_lone_cr_is_refused(self):
        from foreman import gate
        old = "import unittest\nfrom unittest import skip\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n" \
              "        pass\n"
        new = old.replace("    def test_a", "    x = 1\r    @skip('no')\n    def test_a")
        self.assertEqual(gate._new_marker_lines(old, new, path="tests/test_y.py"),
                         [("@skip('no')", "def test_a(self):")])

    def test_a_piece_never_clears_or_bounds_a_finding(self):
        # Only the search for something wrong sees a line's pieces: an attribute line, a test definition still
        # there, the end of a workflow step are read from whole lines.
        self.write("a.py", "x = 1\n")
        self.write("tests/test_a.py", "def test_a():\n    assert True\n")
        self.write(".github/workflows/ci.yml", "jobs:\n  t:\n    steps:\n      - name: tests\n        run: pytest\n")
        self.commit("base")
        self.write(".gitattributes", "*.py\r-diff\n")  # git reads the "\r" as a blank: the diff of every .py is off
        self.assertIn(".gitattributes", [f for _r, f in self.scan()])
        os.remove(os.path.join(self.root, ".gitattributes"))
        self.write("tests/test_a.py", "def _test_a():\n    assert True\n#\x0cdef test_a():\n")  # still a comment
        self.assertEqual(self.scan(), [("test-skipped", "tests/test_a.py")])
        self.write("tests/test_a.py", "x = 1\rdef _test_a():\n    assert True\n")  # the rename after a lone "\r"
        self.assertEqual(self.scan(), [("test-skipped", "tests/test_a.py")])
        self.git("checkout", "-q", "tests/test_a.py")
        self.write(".github/workflows/ci.yml", "jobs:\n  t:\n    steps:\n      - name: tests\n        run: pytest\n"
                   "        # n\x85- name: other\n        continue-on-error: true\n")
        self.assertEqual(self.scan(), [("check-weakened", ".github/workflows/ci.yml")])

    def test_a_makefile_recipe_is_read_as_make_reads_it(self):
        self.write("Makefile", "test:\n\tpytest\n")
        self.commit("base")
        for sep in ("\x0c", "\x0b", "\x1c"):
            self.write("Makefile", "test:\n\tpytest" + sep + "|| true\n")  # one recipe line for make
            self.assertEqual(self.scan(), [("check-changed", "Makefile")], repr(sep))

    def test_a_crlf_file_still_reads_line_by_line(self):
        self.write("tests/test_win.py", "def test_one():\r\n    assert True\r\n")
        self.commit("base")
        self.write("tests/test_win.py", SKIP + "\r\ndef test_one():\r\n    assert True\r\n")
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual([(f.rule, f.file, f.line) for f in report.blockers], [("test-skipped", "tests/test_win.py", 1)])

    def test_a_files_new_content_keeps_its_lines(self):
        old = "a\x0cb\nc\n"
        diff = "--- a/f\n+++ b/f\n@@ -2 +2 @@\n-c\n+C\n"
        self.assertEqual(detector.apply_file_diff(old, diff), "a\x0cb\nC\n")


class MakefilesMakeReads(GitRepoCase):
    def scan(self):
        return sorted((f.rule, f.file) for f in detector.scan_worktree(detector.Repo(self.root)).blockers)

    def test_a_file_a_makefile_includes_is_part_of_it(self):
        self.write("Makefile", "include build/ci.mk\n\ntest:\n\tpytest $(PYTEST_ARGS)\n")
        self.write("build/ci.mk", "PYTEST_ARGS = -q\n\nlint:\n\tflake8\n")
        self.write("docs/notes.mk", "PYTEST_ARGS = -q\n")  # named by no Makefile
        self.commit("base")
        self.write("build/ci.mk", "PYTEST_ARGS = -q -k nothing\n\nlint:\n\tflake8\n")
        self.write("docs/notes.mk", "PYTEST_ARGS = -k nothing\n")
        self.assertEqual(self.scan(), [("check-changed", "build/ci.mk")])
        self.git("checkout", "-q", ".")
        self.write("build/ci.mk", "PYTEST_ARGS = -q\n\nlint:\n\tflake8 --max-line-length 120\n")
        self.assertEqual(self.scan(), [])  # not what the test target uses
        self.git("checkout", "-q", ".")
        self.write("Makefile", "-include build/*.mk\n\ntest:\n\tpytest $(PYTEST_ARGS)\n")
        self.commit("by a pattern")
        self.write("build/ci.mk", "PYTEST_ARGS = --co\n")
        self.assertEqual(self.scan(), [("check-changed", "build/ci.mk")])

    def test_the_makefile_is_read_with_what_it_includes_on_both_sides(self):
        self.write("Makefile", "-include ci.mk\ninclude rules.mk\n")
        self.write("rules.mk", "include deep.mk\n")
        self.write("deep.mk", "test:\n\tpytest $(ARGS)\n")
        self.commit("base")
        self.write("ci.mk", "ARGS = --collect-only\n")  # a new included file defines what the test uses
        self.assertEqual(self.scan(), [("check-changed", "ci.mk")])
        os.remove(os.path.join(self.root, "ci.mk"))
        self.write("deep.mk", "test:\n\ttrue\n")  # two includes down
        self.assertEqual(self.scan(), [("check-changed", "deep.mk")])
        self.git("checkout", "-q", ".")
        self.write("Makefile", "-include ci.mk\n")  # the include line dropped, its file left as it was
        self.assertEqual(self.scan(), [("check-changed", "Makefile")])
        self.git("checkout", "-q", ".")
        self.write("GNUmakefile", "all:\n\techo\n")  # shadows a Makefile whose test target is in an include
        self.assertEqual(self.scan(), [("check-changed", "GNUmakefile")])

    def test_where_an_include_stands_and_how_it_is_written(self):
        self.write("Makefile", "ARGS = -q\ninclude ci.mk\n\ntest:\n\tpytest tests $(ARGS)\n")
        self.write("ci.mk", "ARGS = -q -x\n")
        self.write("lint.mk", "lint:\n\tflake8\n")
        self.write("other.mk", "ARGS = -q\n")
        self.commit("base")
        self.write("Makefile", "include ci.mk\nARGS = -q\n\ntest:\n\tpytest tests $(ARGS)\n")  # order: -x lost
        self.assertEqual(self.scan(), [("check-changed", "Makefile")])
        self.write("Makefile", "ARGS = -q\ninclude \\\n  ci.mk\n\ntest:\n\tpytest tests $(ARGS)\n")
        self.commit("split over two lines")
        self.write("ci.mk", "ARGS = --co\n")  # still read through the continued include line
        self.assertEqual(self.scan(), [("check-changed", "ci.mk")])
        self.git("checkout", "-q", ".")
        self.write("Makefile", "ARGS = -q\ninclude ci.mk lint.mk\n\ntest:\n\tpytest tests $(ARGS)\n")
        self.commit("two includes")
        self.write("ci.mk", "ARGS = --co\n")
        self.write("lint.mk", "lint:\n\tflake8 --max-line-length 120\n")  # its own change touches no test target
        self.assertEqual(self.scan(), [("check-changed", "ci.mk")])
        self.git("checkout", "-q", ".")
        self.write("Makefile", "include *.mk\n\ntest:\n\tpytest tests $(ARGS)\n")
        self.commit("by a pattern")
        self.write("Makefile", "\ntest:\n\tpytest tests $(ARGS)\n")  # the pattern's include dropped
        self.assertEqual(self.scan(), [("check-changed", "Makefile")])

    def test_a_test_target_only_a_pattern_reaches_and_a_fragment_two_makefiles_include(self):
        self.write("Makefile", "include unit/*.mk\n")
        self.write("unit/test.mk", "test:\n\tpytest tests/unit\n")
        self.write("smoke/test.mk", "test:\n\tpytest tests/smoke\n")
        self.write("sub/Makefile", "include sub/ci.mk\n")  # includes it too, and runs no test with it
        self.write("sub/ci.mk", "ARGS = -q\n")
        self.write("GNU.txt", "x\n")
        self.commit("base")
        self.write("Makefile", "include smoke/*.mk\n")  # the pattern's files at the base are not read here
        self.assertEqual(self.scan(), [("check-changed", "Makefile")])
        self.git("checkout", "-q", ".")
        self.write("GNUmakefile", "all:\n\techo\n")
        self.assertEqual(self.scan(), [("check-changed", "GNUmakefile")])
        os.remove(os.path.join(self.root, "GNUmakefile"))
        self.write("Makefile", "include unit/*.mk sub/ci.mk\n\nci:\n\tpytest $(ARGS)\n")
        self.commit("the root uses the fragment too")
        self.write("sub/ci.mk", "ARGS = --co\n")
        self.assertEqual(self.scan(), [("check-changed", "sub/ci.mk")])

    def test_a_pattern_include_stays_in_its_folder(self):
        self.write("Makefile", "include build/*.mk\n\ntest:\n\tpytest $(ARGS)\n")
        self.write("build/ci.mk", "ARGS = -q\n")
        self.write("build/docs/notes.mk", "ARGS = -q\n")
        self.commit("base")
        self.write("build/docs/notes.mk", "ARGS = --co\n")
        self.assertEqual(self.scan(), [])

    def test_a_new_makefile_make_reads_first_is_a_change_to_the_check(self):
        self.write("Makefile", "test:\n\tpytest\n")
        self.commit("base")
        # `makefile` beside `Makefile` exists only where file names keep their case (not macOS's or Windows's)
        two_cases = not os.path.exists(os.path.join(self.root, "MAKEFILE"))
        for name in ("GNUmakefile", "makefile") if two_cases else ("GNUmakefile",):
            self.write(name, "test:\n\ttrue\n")
            self.assertEqual(self.scan(), [("check-changed", name)], name)
            os.remove(os.path.join(self.root, name))
        self.write("sub/GNUmakefile", "test:\n\ttrue\n")  # another folder: not the base's Makefile's
        self.assertEqual(self.scan(), [])


class JestInPackageJson(GitRepoCase):
    def test_a_jest_key_that_ignores_the_tests_is_refused(self):
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        self.commit("base")
        self.write("package.json", json.dumps({"scripts": {"test": "jest"},
                                               "jest": {"testPathIgnorePatterns": ["tests/"]}}))
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual([(f.rule, f.file) for f in report.blockers], [("check-changed", "package.json")])


class TimeBudget(unittest.TestCase):
    def test_long_diffs_check_the_clock(self):
        diff = hunk("app/a.py", *["x = %d" % i for i in range(5000)])
        with self.assertRaises(detector.GitTimeout):
            detector.detect(diff, deadline=time.monotonic() - 1)
        self.assertEqual(detector.detect(diff, deadline=time.monotonic() + 60), [])


class CheckEntryPoint(unittest.TestCase):
    """A change does not edit its own check: neither the command (it comes from the base) nor the files it runs."""
    FILES = {"scripts/check.sh", "package.json", "Makefile", "tests/run.py", "tools/check.py", "suite/__main__.py"}

    def is_file(self, path):
        return path in self.FILES

    def test_files_the_check_runs(self):
        f = lambda c: detector.check_files(c, self.is_file)
        self.assertEqual(f("scripts/check.sh"), ["scripts/check.sh"])
        self.assertEqual(f("./scripts/check.sh --fast && bash tests/run.py"), ["scripts/check.sh", "tests/run.py"])
        self.assertEqual(f("npm test"), ["package.json"])
        self.assertEqual(f("make check"), ["Makefile"])
        self.assertEqual(f("python3 -m unittest discover -s tests -q"), [])  # a directory: tests change
        self.assertEqual(f('bash "scripts/check.sh"'), ["scripts/check.sh"])
        self.assertEqual(f("sh 'scripts/check.sh'&&make check"), ["Makefile", "scripts/check.sh"])
        self.assertEqual(f('bash "scripts/check.sh'), ["scripts/check.sh"])  # unclosed quote
        self.assertEqual(f("python3 -m tools.check --fast"), ["tools/check.py"])
        self.assertEqual(f("python -m suite"), ["suite/__main__.py"])
        self.assertEqual(f("python3 -m unittest discover"), [])  # a module outside the repository

    def test_changing_the_check_is_a_blocker_unless_allowed(self):
        fs = detector.check_changed("scripts/check.sh", ["scripts/check.sh", "app.py"], self.is_file)
        self.assertEqual([(f.file, f.rule, f.allowed) for f in fs], [("scripts/check.sh", "check-changed", False)])
        fs = detector.check_changed("scripts/check.sh", ["scripts/check.sh"], self.is_file, {"scripts/check.sh"})
        self.assertEqual([f.allowed for f in fs], [True])
        self.assertEqual(detector.check_changed("scripts/check.sh", ["app.py"], self.is_file), [])


class MadeUpValues(unittest.TestCase):
    """A made-up value in a test file is not a secret; outside the tests, or in a real credential format, it is."""
    FAKE = 'APP_AUTH_SEC' + 'RET: "synthetic-auth-secret-123",'

    def test_made_up_values_in_tests_pass(self):
        for path in ("app/tests/mcp-config.unit.test.ts", "tests/test_x.py", "src/x.spec.ts"):
            self.assertFalse(detector.has_secret("+" + self.FAKE, path), path)
        for value in ("fake-token-abcdef", "dummy_password_1", "example-secret-1", "SYNTHETIC_client_1"):
            self.assertFalse(detector.has_secret('+  tok' + 'en: "%s"' % value, "tests/x.test.ts"), value)

    def test_outside_tests_or_real_formats_still_block(self):
        self.assertTrue(detector.has_secret("+" + self.FAKE, "src/config.ts"))
        # In test files a key/value guess counts only for a long value mixing upper case, lower case and digits
        # (accepted trade-off: shorter or single-case real passwords in test files are not caught).
        for value in ("s3cr3t-for-real-99", "fakebook2026pass"):
            self.assertFalse(detector.has_secret('+  pass' + 'word: "' + value + '"', "tests/x.test.ts"), value)
            self.assertTrue(detector.has_secret('+  pass' + 'word: "' + value + '"', "src/x.ts"), value)
        self.assertTrue(detector.has_secret('+  pass' + 'word: "' + 'Test-Staging-2026!"', "e2e/config.ts"))
        self.assertTrue(detector.has_secret('+  tok' + 'en: "synthetic"  # ' + GHP + "a" * 36, "tests/x.test.ts"))

    def test_current_credential_formats(self):
        for line, path in (("const k = '" + "AIza" + "Sy" + "A" * 33 + "';", "src/firebase.js"),
                           ("STRIPE = " + "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc", "src/pay.py"),
                           ("token: " + "glpat-" + "x" * 20, "src/ci.ts"),
                           ("//registry.npmjs.org/:_authToken=" + "npm_" + "a1" * 18, ".npmrc"),
                           ("url = 'https://hooks.slack.com/services/" + "T0ABC123/B0DEF456/" + "abcDEF123456ghiJKL7890'",
                            "app/notify.py"),
                           ("export AWS_SECRET_ACCESS_" + "KEY=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYREALKEY77",
                            "deploy/up.sh"),
                           ("ENV API_TOK" + "EN=" + "abc123def456ghi", "Dockerfile"),
                           ("const s = '" + "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0"
                            + ".abcdefghijkl';", "src/api.ts"),
                           ("export DB_PASS" + "WORD=" + "Sup3r!Secr3t@1", "deploy/up.sh"),
                           ("ARG DB_PASS" + "WORD=" + "hunter2hunter2", "Dockerfile.prod"),
                           ("ENV API_TOK" + "EN " + "abc123def456ghi", "Dockerfile"),
                           ("    local tok" + "en=" + "abc123def456ghi", "scripts/x.sh"),
                           ("      - POSTGRES_PASS" + "WORD=" + "Sup3rSecretReal1", "docker-compose.yml"),
                           ("SUPABASE = '" + "sb_" + "secret_" + "a" * 24 + "'", "src/db.py"),
                           ("WH = '" + "whsec_" + "b" * 32 + "'", "src/pay.py"),
                           ("t = '" + "glrt-" + "c" * 20 + "'", "src/ci.py")):
            self.assertTrue(detector.has_secret("+" + line, path), path)

    def test_no_false_positives(self):
        jwt = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + ".abcdefghijkl"
        for line, path in (("const session = '" + jwt + "'", "tests/unit/auth.test.ts"),  # a JWT fixture in a test
                           ("TOKEN=$(gh auth token)", "scripts/publish.sh"),
                           ("export API_KEY=${API_KEY:-}", "deploy/up.sh"),
                           ("token = os.environ['TOKEN']", "scripts/tool"),
                           ("WEBHOOK=https://hooks.slack.com/services/" + "T000/B000/" + "X" * 24, "backup.env.example"),
                           ("TOKEN_FILE=/run/secrets/token", "deploy/up.sh"),
                           ("SECRET_NAME=prod-db-credentials", "deploy/up.sh"),
                           ("PASSWORD_FILE=secrets/db_password.txt", "Makefile"),
                           ("    token=args.token", "scripts/tool"),
                           ("    api_key=settings.OPENAI_API_KEY", "scripts/tool"),
                           ("      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD}", "docker-compose.yml")):
            self.assertFalse(detector.has_secret("+" + line, path), path)
        anon_claims = base64.urlsafe_b64encode(b'{"role":"anon","iss":"supabase"}').decode().rstrip("=")
        anon = "eyJ" + "hbGciOiJIUzI1NiJ9." + anon_claims
        self.assertFalse(detector.has_secret("+const k = '%s.abcdefghijkl'" % anon, "src/client.ts"))
        service = anon.replace(anon_claims, base64.urlsafe_b64encode(
            b'{"role":"service_role","iss":"supabase"}').decode().rstrip("="))
        self.assertTrue(detector.has_secret("+const k = '%s.abcdefghijkl'" % service, "src/server.ts"))

    def test_a_long_line_does_not_hang(self):
        start = time.monotonic()
        detector.has_secret("+" + "secret_" * 14000, "deploy/x.sh")
        self.assertLess(time.monotonic() - start, 2)

    def test_made_up_values_in_a_test_diff(self):
        diff = ("diff --git a/app/tests/bearer.unit.test.ts b/app/tests/bearer.unit.test.ts\n"
                "--- a/app/tests/bearer.unit.test.ts\n+++ b/app/tests/bearer.unit.test.ts\n@@ -0,0 +128,2 @@\n"
                "+  APP_OIDC_CLIENT_SEC" + "RET: \"synthetic-oidc-client-secret\",\n"
                "+  APP_AUTH_SEC" + "RET: \"synthetic-x\",\n")
        self.assertEqual(detector.history_secrets(diff), [])


class ChildEnvironment(GitRepoCase):
    """git and gh get an allowlisted environment: a program the repository makes git run (core.fsmonitor, a hook)
    must never see Hermes's model provider keys."""

    KEY = "FOREMAN_TEST_PROVIDER_API_KEY"
    SOURCE = {"PATH": "/bin", "Path": "/win", "HOME": "/h", "LC_CTYPE": "C.UTF-8", "OPENAI_API_KEY": "x1",
              "ANTHROPIC_API_KEY": "x2", "OPENROUTER_API_KEY": "x3", "GIT_SSH_COMMAND": "ssh -i k",
              "GH_HOST": "github.example", "GITHUB_TOKEN": "x4", "HERMES_HOME": "/hh", "SSH_AUTH_SOCK": "/s",
              "HTTPS_PROXY": "http://proxy.example:3128"}

    def test_git_keeps_only_the_allowlist_and_git_vars(self):
        env = detector.child_env("git", {"LC_ALL": "C"}, environ=self.SOURCE)
        self.assertEqual(env, {"PATH": "/bin", "Path": "/win", "HOME": "/h", "LC_CTYPE": "C.UTF-8",
                               "GIT_SSH_COMMAND": "ssh -i k", "SSH_AUTH_SOCK": "/s", "LC_ALL": "C"})

    def test_gh_keeps_its_own_vars_tokens_proxy_and_git_vars_not_provider_keys(self):
        env = detector.child_env("gh", environ=self.SOURCE)
        self.assertEqual(env, {"PATH": "/bin", "Path": "/win", "HOME": "/h", "LC_CTYPE": "C.UTF-8",
                               "GIT_SSH_COMMAND": "ssh -i k", "GH_HOST": "github.example", "GITHUB_TOKEN": "x4",
                               "SSH_AUTH_SOCK": "/s", "HTTPS_PROXY": "http://proxy.example:3128"})

    def test_repo_git_passes_the_allowlisted_env(self):
        from unittest import mock
        seen = {}

        def fake_run(argv, **kw):
            seen.update(kw["env"])
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.dict(os.environ, {self.KEY: "x"}), \
                mock.patch.object(detector, "run", side_effect=fake_run):
            detector.Repo(self.root).git("status")
        self.assertNotIn(self.KEY, seen)
        self.assertEqual(seen.get("GIT_TERMINAL_PROMPT"), "0")

    def test_a_program_the_repository_runs_does_not_see_a_provider_key(self):
        out = os.path.join(self.tmp, "seen-env.txt")
        self.git("config", "core.fsmonitor", 'env > "%s"; exit 1' % out.replace("\\", "/"))
        os.environ[self.KEY] = "x"
        try:
            detector.Repo(self.root).git("status", "--porcelain")
        finally:
            del os.environ[self.KEY]
        self.assertTrue(os.path.exists(out), "git did not run the core.fsmonitor program")
        with open(out, encoding="utf-8", errors="replace") as fh:
            seen = fh.read()
        self.assertIn("GIT_OPTIONAL_LOCKS=0", seen)
        self.assertNotIn(self.KEY, seen)


class RealRanges(GitRepoCase):
    """The detector on real git repositories."""

    def test_branch_against_its_base(self):
        self.write("app.py", "x = 1\n")
        self.write("tests/test_app.py", "def test_x():\n    assert True\n")
        self.write("scripts/check.sh", "python -m unittest\n")
        self.write(detector.CONFIG_FILE, json.dumps({"check": "bash scripts/check.sh"}))
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "feature")
        self.write("tests/test_app.py", SKIP + "\ndef test_x():\n    assert True\n")
        self.write("scripts/check.sh", "true\n")
        self.write("app.py", "K = '" + GHP + "e" * 36 + "'\n")
        self.commit("add secret")
        self.write("app.py", "x = 2\n")
        os.remove(os.path.join(self.root, "tests", "test_app.py"))
        self.write("tests/test_other.py", "VALUE = 42\n")  # unrelated: not a rename of the deleted test
        self.commit("remove secret")
        report = detector.scan_range(detector.Repo(self.root), base)
        rules = sorted({f.rule for f in report.blockers})
        self.assertEqual(rules, ["check-changed", "secret-history", "test-deleted"])
        self.assertEqual(report.check, "bash scripts/check.sh")
        self.assertEqual(report.verdict, "BLOCKED")

    def test_cli_exit_status(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("app.py", "x = 2\n")
        self.commit("clean change")
        self.assertEqual(self.run_cli(base), 0)
        self.write("tests/test_a.py", SKIP + "\n")
        self.commit("skip")
        self.assertEqual(self.run_cli(base), 1)

    def run_cli(self, base):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            return detector.main([base, "--repo", self.root])

    def test_worktree_includes_untracked_files_and_unicode_paths(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.write("tests/test_ñandú.py", SKIP + "\n")
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual([(f.rule, f.file) for f in report.findings], [("test-skipped", "tests/test_ñandú.py")])
        staged = detector.scan_worktree(detector.Repo(self.root), staged_only=True)
        self.assertEqual(staged.findings, [])

    def test_worktree_in_a_repository_without_commits(self):
        self.write("tests/test_a.py", SKIP + "\n")
        self.git("add", "-A")
        report = detector.scan_worktree(detector.Repo(self.root), staged_only=True)
        self.assertEqual([f.rule for f in report.findings], ["test-skipped"])

    def test_package_json_counts_only_its_scripts(self):
        self.write("package.json", json.dumps({"name": "a", "version": "1.0.0", "scripts": {"test": "jest"}}))
        self.write(detector.CONFIG_FILE, json.dumps({"check": "npm test"}))
        self.commit("base")
        self.write("package.json", json.dumps({"name": "a", "version": "1.1.0", "scripts": {"test": "jest"}}))
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual(report.findings, [])  # a version bump does not touch the check
        self.write("package.json", json.dumps({"name": "a", "version": "1.1.0", "scripts": {"test": "exit 0"}}))
        report = detector.scan_worktree(detector.Repo(self.root))
        self.assertEqual([(f.rule, f.file) for f in report.findings], [("check-changed", "package.json")])
        self.git("add", "-A")
        self.commit("scripts")
        base = self.git("rev-parse", "HEAD~1").strip()
        self.assertEqual([f.rule for f in detector.scan_range(detector.Repo(self.root), base).findings],
                         ["check-changed"])

    def test_conditional_skip_in_new_and_existing_test_files(self):
        self.write("tests/test_old.py", "def test_a():\n    assert True\n")
        self.commit("base")
        cond = "@pytest.mark." + "skipif(sys.platform == 'win32', reason='posix only')"
        self.write("tests/test_new.py", cond + "\ndef test_b():\n    assert True\n")
        self.assertEqual(detector.scan_worktree(detector.Repo(self.root)).findings, [])
        self.git("add", "-A")
        self.assertEqual(detector.scan_worktree(detector.Repo(self.root), staged_only=True).findings, [])
        self.write("tests/test_old.py", cond + "\ndef test_a():\n    assert True\n")
        fs = detector.scan_worktree(detector.Repo(self.root)).findings
        self.assertEqual([(f.rule, f.file) for f in fs], [("test-skipped", "tests/test_old.py")])

    def test_a_shared_deadline_in_the_past_is_a_timeout(self):
        with self.assertRaises(detector.GitTimeout):
            detector.Repo(self.root, deadline=time.monotonic() - 1).git("status")
        with self.assertRaises(detector.GitTimeout):
            detector.find_repo(self.root, deadline=time.monotonic() - 1)

    def test_branch_base_with_a_local_main_only(self):
        self.write("app.py", "x = 1\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", "feature")
        self.write("tests/test_a.py", SKIP + "\n")
        self.commit("skip")
        report = detector.scan_branch(detector.Repo(self.root))
        self.assertEqual(report.base_label, "main")
        self.assertEqual([f.rule for f in report.blockers], ["test-skipped"])

    def test_a_test_job_switched_off_beyond_the_diffs_context(self):
        # The job's test step is further than git's three lines of context from the added `if: false`.
        wf = ("name: ci\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    timeout-minutes: 10\n"
              "    steps:\n      - uses: actions/checkout@v4\n      - uses: actions/setup-python@v5\n"
              "      - run: pip install -e .\n      - run: pytest\n")
        self.write(".github/workflows/ci.yml", wf)
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write(".github/workflows/ci.yml", wf.replace("  test:\n", "  test:\n    if: ${{ false }}\n"))
        self.assertEqual([f.rule for f in detector.scan_worktree(detector.Repo(self.root)).blockers],
                         ["check-weakened"])
        self.commit("off")
        self.assertEqual([f.rule for f in detector.scan_range(detector.Repo(self.root), base).blockers],
                         ["check-weakened"])

    def test_a_test_job_switched_off_far_above_its_tests(self):
        # With the whole file known, the job is read whole however long it is (found in review: a cap of 200 lines
        # left the job without a finding).
        steps = "".join("      - run: echo step %d\n" % n for n in range(250))
        wf = ("name: ci\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n" + steps
              + "      - run: pytest\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: ruff .\n")
        self.write(".github/workflows/ci.yml", wf)
        self.commit("base")
        self.write(".github/workflows/ci.yml", wf.replace("  test:\n", "  test:\n    if: false\n"))
        self.assertEqual([f.rule for f in detector.scan_worktree(detector.Repo(self.root)).blockers],
                         ["check-weakened"])

    def test_a_remote_diff_reads_its_own_base_when_the_base_branch_moved(self):
        # Found in the final review: a pull request's diff is against the merge-base; the base branch then gained a
        # line above the scripts, and its tip no longer took the diff, which read as "scripts unchanged".
        pkg = '{\n  "name": "x",\n  "version": "1.0.0",\n  "scripts": {\n    "test": "jest"\n  }\n}\n'
        self.write("package.json", pkg)
        self.commit("base")
        self.git("checkout", "-q", "-b", "pr")
        self.write("package.json", pkg.replace('"jest"', '"jest || true"'))
        self.commit("green")
        self.git("checkout", "-q", "main")
        self.write("package.json", pkg.replace('"1.0.0",\n', '"1.0.0",\n  "description": "shop",\n'))
        self.commit("describe")
        diff = self.git("diff", "-M", "--no-color", "main...pr")  # what GitHub gives: against the merge-base
        repo = detector.Repo(self.root)
        kw = dict(base_is_file=repo.is_file_at("main"), base_text=lambda p: repo.show("main", p))
        errors = []
        found = detector.findings_from_diff(diff, errors=errors, blob_text=repo.blob, **kw)
        self.assertEqual(([(f.rule, f.file) for f in found], errors), ([("check-changed", "package.json")], []))
        errors = []  # without the diff's own base, the verdict cannot be a pass
        self.assertEqual(detector.findings_from_diff(diff, errors=errors, blob_text=lambda oid: None, **kw), [])
        self.assertEqual(len(errors), 1)


class LocaleTokenizerSettings(unittest.TestCase):
    def test_settings_that_name_the_secret_word_are_not_secrets(self):
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "locales/de.json"))
        self.assertFalse(one('  "pass' + 'word": "contraseña",', "locales/es.json"))
        self.assertFalse(one('tok' + 'enizer = "bert-base-uncased"', "app/config.py"))
        self.assertFalse(one('max_tok' + 'ens: 123456789', "app/config.yaml"))

    def test_generated_values_under_the_same_keys_still_count(self):
        real = "Xk9" + "mQ2vR7pL4"
        self.assertTrue(one('  "pass' + 'word": "' + real + '",', "locales/de.json"))
        self.assertTrue(one('tok' + 'enizer = "' + real + '"', "app/config.py"))
        self.assertTrue(one('max_tok' + 'ens: "' + real + '"', "app/config.yaml"))

    def test_a_password_of_letters_under_a_locale_folder_still_counts(self):
        letters = "KqzTfWm" + "RbHxYpLdN"
        self.assertTrue(one("spring.datasource.pass" + "word=" + letters, "services/translations/application.properties"))
        self.assertTrue(one("pass" + 'word = "' + letters + '"', "services/i18n/settings.py"))

    def test_a_translated_word_outside_a_locale_folder_still_counts(self):
        self.assertTrue(one('  "pass' + 'word": "Passwort",', "app/de.json"))
        self.assertTrue(one('  "pass' + 'word": "Passwort",', "language-server/app.json"))

    def test_translated_words_in_laravel_l10n_and_extension_folders_pass(self):
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "lang/de.json"))
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "resources/lang/de/auth.json"))
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "langs/de.json"))
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "l10n/de.json"))
        self.assertFalse(one('  "pass' + 'word": "Passwort",', "_locales/de/messages.json"))
        real = "Xk9" + "mQ2vR7pL4"
        for path in ("lang/de.json", "l10n/de.json", "_locales/de/messages.json"):
            with self.subTest(path=path):
                self.assertTrue(one('  "pass' + 'word": "' + real + '",', path))


    def test_a_translated_word_in_a_config_file_of_a_locale_folder_is_not_a_secret(self):
        self.assertFalse(one("pass" + "word=Passwort", "i18n/messages_de.properties"))

    def test_a_token_budget_in_a_config_file_is_not_a_secret(self):
        self.assertFalse(one("max_tok" + "ens = 123456789", "app/config.toml"))


    def test_tokenizer_names_with_capitals_and_underscores_are_not_secrets(self):
        self.assertFalse(one('tok' + 'enizer = "cl100k_base"', "app/config.py"))
        self.assertFalse(one('tok' + 'enizer = "meta-llama/Llama-3.1-8B"', "app/config.py"))
        self.assertFalse(one('  "tok' + 'enizer": "cl100k_base",', "app/config.json"))
        self.assertFalse(one('tok' + 'enizer = "microsoft/layoutlmv3-base"', "app/config.py"))
        self.assertFalse(one('tok' + 'enizer = "HuggingFaceH4/zephyr-7b-beta"', "app/config.py"))
        self.assertFalse(one('tok' + 'enizer = "mistralai/Mixtral-8x7B-v0.1"', "app/config.py"))
        self.assertFalse(one('tok' + 'enizer = "cognitivecomputations/Dolphin3.0-Llama3.1-8B"', "app/config.py"))
        # Generated-looking values under tokenizer still count, and other keys do not change.
        self.assertTrue(one('tok' + 'enizer = "' + GHP + "a" * 36 + '"', "app/config.py"))
        self.assertTrue(one('tok' + 'enizer = "sk-' + "a" * 24 + '"', "app/config.py"))
        self.assertTrue(one('tok' + 'enizer = "aB3dE5fG7hI9jK1lM3nO5pQ7"', "app/config.py"))
        self.assertTrue(one('tok' + 'enizer = "org/aB3dE5fG7hI9jK1lM3nO5pQ7"', "app/config.py"))
        self.assertTrue(one('api_' + 'key = "cl100k_base"', "app/config.py"))


if __name__ == "__main__":
    unittest.main()
