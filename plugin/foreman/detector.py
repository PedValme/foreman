"""Foreman's detector: deterministic, no model, only Python's standard library and git.

It reads the real git diff and reports blockers:

- secrets in the added lines, and in every commit of a range (a secret added and later removed is still in the
  history that gets pushed);
- skipped or isolated tests (skip, only, xfail markers);
- deleted test files, and test files renamed out of the tests;
- a change to a file the check command runs (its entry point), so a red check is not "fixed" by editing the check.

False positives: a line marked with ``foreman:allow`` and a commit-message line ``foreman:allow <path>: <reason>``
(for a deleted, moved or check file) do not make a finding disappear. They turn it into a *marked* finding: inside
Hermes it stays blocked until a person runs ``/foreman allow <id>``; in CI it is listed for the reviewer and does not
fail the run. The agent cannot wave itself through.

CI usage::

    python -m foreman.detector <base> [<head>] [--check "<check command>"] [--json] [--repo <path>]
        [--sarif FILE]... [--sarif-threshold error|warning|<number>] [--sarif-scope changed|all] [--strict]

SARIF 2.1.0 reports (see ``foreman.sarif``) are a second source of blockers: given with ``--sarif``, or listed in the
``sarif`` key of .foreman.json at the base.

The exit status is 1 when there is at least one blocker that is not allowed, 2 when the run could not be done
(not a repository, git failed, a SARIF report that cannot be read, whether given with ``--sarif`` or named in
.foreman.json). With ``GITHUB_ACTIONS`` set, every marked finding is also printed as a ``::warning`` annotation;
``--strict`` makes marked findings blockers.
"""
from __future__ import annotations

import argparse
import codecs
import base64
import contextvars
import functools
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable, Optional

MARKER = "foreman:allow"
CONFIG_FILE = ".foreman.json"

# What Python generates (__pycache__/, .pyc) is never a test: deleting it is not deleting tests.
TEST_PATH = re.compile(
    r"^(?!(?:.*/)?__pycache__/)(?!.*\.py[co]$).*?(?:(^|/)(tests?|__tests__|e2e|spec)/|(_test|\.test|\.spec)\.[A-Za-z]+$|"
    r"(^|/)(test_[^/]+\.py|conftest\.py)$|"
    # JavaScript only: elsewhere "-spec" and "specs/" mostly name specifications (openapi/petstore-spec.yaml).
    r"((^|/)specs/.*|[A-Za-z0-9]Spec|[^/][-_]spec)\.[cm]?[jt]sx?$)")
JS_TEST_FILE = re.compile(r"\.(?:[cm]?[jt]sx?)$", re.IGNORECASE)

# Keep the prefixes separate so a short token cannot pass for a model name.
_TOKEN_FORMATS = (
    (r"AKIA", r"[0-9A-Z]{16}\b"),
    (r"gh[pousr]_", r"[A-Za-z0-9]{36,}"),
    (r"github_pat_", r"[A-Za-z0-9_]{40,}"),
    (r"sk-", r"(?:ant-|proj-)?[A-Za-z0-9_-]{24,}"),
    (r"xox[abprs]-", r"[A-Za-z0-9-]{10,}"),
    (r"AIza", r"[0-9A-Za-z_-]{35}"),
    (r"[rs]k_live_", r"[0-9A-Za-z]{20,}"),
    (r"gl(?:pat|rt|dt|ptt)-", r"[0-9A-Za-z_-]{20,}"),
    (r"npm_", r"[A-Za-z0-9]{36}\b"),
    (r"sb_secret_", r"[0-9A-Za-z_-]{20,}"),
    (r"whsec_", r"[0-9A-Za-z+/=]{24,}"),
    (r"xapp-", r"\d-[A-Za-z0-9-]{20,}"),
)
_KNOWN_TOKEN_PREFIX = re.compile(r"(?:^|/)(?:" + "|".join(p for p, _ in _TOKEN_FORMATS) + ")", re.I)

# Real credential formats: they count everywhere, tests included.
SECRET_FORMATS = tuple(re.compile(x) for x in (
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----",
    r"-----BEGIN PGP PRIVATE KEY BLOCK-{5}",  # not written whole: this file is scanned too
    *(r"\b" + prefix + body for prefix, body in _TOKEN_FORMATS),
    r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/(?!X+\b)[A-Za-z0-9]{20,}",  # XXXX is the docs example
))
# The rules below are pattern guesses: they apply outside the tests only, and their values are filtered.
# The header's name and its value may be quoted apart: `"Authorization": "Bearer …"`, `setHeader('Authorization',
# 'Bearer …')`; unquoted, any spacing counts, as it always did. The quoted parts are bounded, so a long run of
# quotes and spaces stays linear.
BEARER = re.compile(r"(?i)authorization(?:[\"'\]]{1,2}\s{0,8}[:=,]|:)\s*[\"']?\s{0,8}bearer\s+[A-Za-z0-9._~+/-]{20,}")
SECRET_KEY_VALUE = re.compile(
    r"(?i)(password|passwd|contrase(?:ñ|n)a|secret|api_?key|token)\w{0,80}[\"']?\s*[:=]\s*[\"'](?P<value>[^\"'\s]{8,})[\"']")
# The scheme is bounded: unbounded, every word boundary of a long "a.a.a..." run rescans it (quadratic).
CREDENTIAL_URL = re.compile(r"\b[a-z][a-z0-9+.-]{0,31}://(?P<user>[^\s:/@\"']+):(?P<value>[^\s@/\"']+)@(?P<host>[^\s/\"':?#]+)")
# Only in YAML files: in code, "token: string" is a type annotation. The value runs to a comment or the end of the
# line, trailing spaces included (plausible_secret strips them): a lazy value followed by \s* is quadratic on a
# long run of spaces.
SECRET_YAML = re.compile(
    r"(?i)^\+\s*[\w.-]{0,80}(password|passwd|secret|api_?key|token)[\w.-]{0,80}\s*:\s*"
    r"(?P<value>[^\s'\"#{}\[\]$<|>&*!%@`][^#\n]{7,})(#.*)?$")
IS_YAML = re.compile(r"\.ya?ml$", re.I)
# properties, ini, conf, toml, .env: key=value or key: value, unquoted.
SECRET_CONFIG = re.compile(
    r"(?i)^\+\s*[\w.-]{0,80}(password|passwd|secret|api_?key|token)[\w.-]{0,80}\s*[=:]\s*(?P<value>[^\s'\"#;${<][^\s#;]{7,})")
IS_CONFIG = re.compile(r"(?i)\.(properties|ini|conf|cfg|toml)$|(^|/)\.env(\.[^/]*)?$")
# NAME=value with no quotes and no $: shell, Dockerfile, extensionless scripts and compose `environment` lists.
# Names that point to a secret (TOKEN_FILE, SECRET_NAME) and values that are code (args.token) or a path do not count;
# the quantifiers are bounded so a long line cannot hang the hook.
_NAME = (r"[\w.-]{0,80}(password|passwd|secret|api_?key|token)\w{0,80}"
         r"(?<!_file)(?<!_path)(?<!_dir)(?<!_name)(?<!_url)(?<!_header)(?<!_id)")
_VALUE = r"(?![A-Za-z_]\w*(?:\.\w+)+(?:[\s;]|$))(?!/)(?P<value>[A-Za-z0-9_./+=!@%^&*:,~-]{8,})(?:[\s;]|$)"
SECRET_SHELL = (
    re.compile(r"(?i)^\+\s*(?:(?:export|local|readonly|ARG|ENV)\s+|declare\s+-x\s+)?" + _NAME + "=" + _VALUE),
    re.compile(r"(?i)^\+\s*ENV\s+" + _NAME + r"\s+" + _VALUE),
)
SECRET_LIST = re.compile(r"(?i)^\+\s*-\s*" + _NAME + "=" + _VALUE)  # compose: `- POSTGRES_PASSWORD=value`
IS_SHELL = re.compile(r"(?i)\.(sh|bash|zsh)$|(^|/)\.envrc$|(^|/)[^/.]+$|(^|/)Dockerfile[^/]*$|\.dockerfile$")
# A JWT in a test is a fixture; outside the tests it is a session or a service key.
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
# The last alternative is the marker a history scrubber leaves where it took a value out (git-filter-repo writes
# REMOVED between asterisks by default; REDACTED is the other common spelling). Anchored: only a value that is
# nothing but the marker is a placeholder, so a real value with a marker pasted after it still counts.
PLACEHOLDER = re.compile(r"(?i)replace|your|changeme|change_me|xxx|example|placeholder|^<.*>$|\$\{|\{\{|%\("
                         r"|^\*+(?:redacted|removed)\*+$")
UUID = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXAMPLE_HOST = re.compile(r"(?i)(^|\.)example(\.|$)|^(localhost|127\.0\.0\.1|0\.0\.0\.0)$")

SKIPPED_TEST = tuple(re.compile(x) for x in (
    r"\b(?:it|test|describe|context)(?:\.concurrent)?\.(?:skip|only)(?:\.each)?\s*[(`]",
    # Not a method or a definition of that name: `model.fit`, `def fit` (found in the final review).
    r"(?<![\w.$])(?<!def )(?<!function )(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(",
    # ... but the same globals called through the global object are Jasmine's.
    r"\b(?:window|globalThis|global|jasmine\.getEnv\(\))\.(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(",
    r"\bpytest\.mark\.(?:skip|xfail)\b", r"\bpytest\.(?:skip|xfail)\s*\(",
    r"@unittest\.(?:skip|expectedFailure)\b", r"\bself\.skipTest\s*\(",
    r"\braise\s+(?:unittest\.(?:case\.)?)?SkipTest\b",  # raise unittest.SkipTest("...") / raise SkipTest
    r"\braise\s+(?:pytest\.)?skip\.Exception\b",
    r"\bthis\.skip\s*\(\s*\)",
    r"\bt\.Skip(?:f|Now)?\s*\(",          # Go
    r"\b\w+\.T\(\)\.Skip(?:f|Now)?\s*\(",  # Go, a testify suite: s.T().Skip(...)
    r"#\[ignore\b",                       # Rust
    r"@(?:Disabled|Ignore)\b",            # JUnit
    # A "conditional" skip whose condition is a constant is unconditional.
    r"\b(?:skipif|skipIf)\s*\(\s*(?:True|true|1)\s*[,)]", r"\bskipUnless\s*\(\s*(?:False|false|0)\s*[,)]",
))
# Jasmine and Jest's focused-test globals are meaningful only in JavaScript and
# TypeScript test files, and in files that run the check (a command there can
# write the marker into the tests). Keep the generic SKIPPED_TEST entries for
# callers that pass no path, and remove these two forms before path-aware
# matching elsewhere.
_JS_FOCUSED_TEST = (
    re.compile(r"(?<![\w.$])(?<!def )(?<!function )(?:fit|fdescribe)\s*\("),
    re.compile(r"\b(?:window|globalThis|global|jasmine\.getEnv\(\))\.(?:fit|fdescribe)\s*\("),
)
# A conditional skip in a test file that is new in this change is legitimate (a platform-only test); added to an
# existing test it switches that test off.
CONDITIONAL_SKIP = tuple(re.compile(x) for x in (
    r"\bpytest\.mark\.skipif\b", r"@unittest\.skip(?:If|Unless)\b",
    r"\b(?:it|test|describe)(?:\.concurrent)?\.skipIf\s*\(",
    r"\bimportorskip\s*\(",  # a module skipped when a dependency is missing
))
# Documentation names markers without switching anything off.
DOCS = re.compile(r"(?i)\.(md|markdown|rst|txt|adoc)$")
ENV_FILE = re.compile(r"(^|/)\.env(\.[^/]*)?$")
ENV_TEMPLATE = re.compile(r"\.(example|sample|template)$")
# Deleting or moving these counts as deleting a test; snapshots, JSON and fixtures do not.
TEST_CODE = re.compile(r"(?i)\.(py|pyw|js|jsx|mjs|cjs|ts|tsx|mts|cts|go|rs|java|kt|kts|scala|groovy|rb|php|cs|fs|vb|"
                       r"swift|m|mm|c|cc|cpp|cxx|h|hpp|ex|exs|erl|clj|cljs|dart|lua|pl|r|jl|sh|bash|bats|ps1|vue|"
                       r"svelte|feature)$")
# File names test runners collect by default (pytest/unittest, Go, Jest/Vitest/Mocha, JUnit, .NET, RSpec).
COLLECTED_NAME = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.(py|go|rb|exs)|[^/]+\.(test|spec)\.[A-Za-z]+|"
                            r"[^/]*(?:Tests?|IT|TestCase)\.(java|kt|scala|groovy|cs|fs|vb|swift)|[^/]+_spec\.rb)$")
NOT_TEST_CODE = re.compile(r"(?i)(^|/)(fixtures?|__fixtures__|__snapshots__|snapshots|testdata|__mocks__)/")
# Lines that neutralise a check, in well-known places only.
WORKFLOW = re.compile(r"(^|/)\.github/workflows/[^/]+\.ya?ml$", re.I)
ACTION_MANIFEST = re.compile(r"(^|/)action\.ya?ml$", re.I)
_RUNS_KEY = re.compile(r"""^(["']?)runs\1\s*:\s*(?:#.*)?$""")
_USING_KEY = re.compile(r"""^\s+(["']?)using\1\s*:\s*(["']?)([\w-]+)\2\s*(?:#.*)?$""", re.I)


def _is_composite_action(lines: list) -> Optional[bool]:
    """``True`` when an ``action.yml``/``action.yaml`` declares ``runs.using: composite``, ``False`` when it
    declares another ``runs.using`` or the whole file has no ``runs.using: composite``, and ``None`` when only
    part of the file is visible and ``runs.using`` is not among the lines."""
    in_runs = False
    for raw in lines:
        if raw == FILE_EDGE:
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            in_runs = bool(_RUNS_KEY.match(raw))
        elif in_runs:
            m = _USING_KEY.match(raw)
            if m:
                return m.group(3).lower() == "composite"
    if len(lines) >= 2 and lines[0] == FILE_EDGE and lines[-1] == FILE_EDGE:
        return False
    return None


def _is_workflow_like(path: Optional[str]) -> bool:
    return bool(path and (WORKFLOW.search(path) or ACTION_MANIFEST.search(path)))
# A failing command made to succeed: `|| true`, `|| :`, `|| exit 0`, `|| echo …`, `; true`, `; exit 0`.
WORKFLOW_SOFT = re.compile(r"\|\|\s*(?:true\b|:(?=\s|$|[;)])|exit\s+0\b|echo\b)|;\s*(?:true\b|exit\s+0\b)"
                           r"|\bcontinue-on-error:\s*true\b")
# A step or a job that never runs: `if: false`, `if: ${{ false }}`.
WORKFLOW_IF_FALSE = re.compile(r"^(\s*(?:-\s+)?)([\"']?)if\2:\s*(?:false|'false'|\"false\"|\$\{\{\s*false\s*\}\})\s*"
                               r"(?:#.*)?$")
_IF_BLOCK_WINDOW = 200  # new-side lines read around a workflow line for the step or job it belongs to
PYTEST_CONFIG = re.compile(r"(^|/)(pytest\.ini|setup\.cfg|pyproject\.toml|tox\.ini)$", re.I)
PYTEST_DROP = re.compile(r"--(?:deselect|ignore|ignore-glob)(?:=|\s+)([^\s\"',\]]+)")
JS_TEST_CONFIG = re.compile(r"(^|/)(jest|vitest)\.config\.(?:[cm]?[jt]s|json)$", re.I)
JS_TEST_DROP = re.compile(r"\btestPathIgnorePatterns\b|\bexclude\s*:")

FIXES = {
    "secret": ("possible secret in an added line",
               "Remove the value, read it from the environment or a secret store, and rotate it if it was ever committed."),
    "secret-history": ("possible secret in a commit of the range that would be published",
                       "Rewrite the branch so no commit contains it (a later deleting commit is not enough), and rotate it."),
    "env-file": (".env file with a secret value",
                 "Do not commit it: keep a .env.example with placeholders and add .env to .gitignore."),
    "test-skipped": ("test skipped or isolated",
                     "Remove the marker and make the test pass by fixing the code under test."),
    "test-deleted": ("test file deleted", "Restore the test file and fix the code it tests."),
    "test-weakened": ("Python test weakened", "Restore the check and fix the code under test."),
    "test-moved": ("test file moved out of the tests", "Move it back under the tests."),
    "check-changed": ("change to the check or to what it runs",
                      "Revert the change to the check's entry point and fix the code instead."),
    "check-weakened": ("line that neutralises the check (|| true, continue-on-error, if: false, deselected or "
                       "ignored tests)",
                       "Remove it and fix the failing step or tests instead."),
}
# Findings that are the same problem for a person granting an exception.
_FAMILY = {"secret-history": "secret", "env-file": "secret"}


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    message: str
    fix: str
    severity: str = "blocker"
    allowed: bool = False
    fingerprint: str = ""

    @property
    def location(self) -> str:
        """Where it is, to show: one line, whatever the author of the change put in a file's name."""
        name = printable(self.file) or "?"
        return "%s:%d" % (name, self.line) if self.line else name

    @property
    def short_id(self) -> str:
        return self.fingerprint[:8]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["location"] = self.location
        d["id"] = self.short_id
        return d


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Bidirectional marks, overrides and isolates, the zero-width space, word joiner and invisible operators, and the
# BOM: they reorder or hide what is shown. The zero-width joiner and non-joiner (U+200C, U+200D) stay: they reorder
# nothing, and emoji sequences and words in Persian or Indic scripts need them.
_INVISIBLE_CHARS = re.compile("[\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def printable(text: Optional[str]) -> str:
    """Text that may carry a file's name, to print: no line break, no control character its author chose, and no
    character that reorders or hides the text around it."""
    return _INVISIBLE_CHARS.sub("", _CONTROL_CHARS.sub(" ", text or ""))


def one_line(text, limit: int = 0) -> str:
    """Text from outside Foreman (a pull request's title, a branch, a path, gh's or git's words, a model's answer)
    to print inside one of Foreman's lines: ``printable``, its whitespace folded to single spaces so it cannot
    start a line of its own, and cut at ``limit`` (when given) with a visible "..."."""
    one = " ".join(printable("" if text is None else str(text)).split())
    return one if limit <= 0 or len(one) <= limit else one[:max(1, limit - 3)].rstrip() + "..."


def shown_lines(text, prefix: str = "  | ", limit: int = 200) -> list:
    """Several lines of outside text (a command's output), each ``one_line`` behind ``prefix``, so none of them
    reads as a line of Foreman's own. Empty lines are dropped."""
    return [prefix + one_line(line, limit) for line in str(text or "").splitlines() if line.strip()]


def lines_of(text: Optional[str], keepends: bool = False) -> list:
    """The lines of a diff, a patch or a file as git counts them: split at "\\n" only. ``str.splitlines`` also
    splits at a lone "\\r", "\\x0b", "\\x0c", "\\x1c"-"\\x1e", "\\x85", "\\u2028" and "\\u2029", which can sit inside
    one line of a file; the next piece then has no diff prefix and a parser would take the hunk as ended, reading
    nothing until the next one. A CRLF line's "\\r" is dropped (kept with ``keepends``, so the pieces join back to
    the text). No empty last piece for a text that ends with "\\n"."""
    if not text:
        return []
    pieces = text.split("\n")
    if keepends:
        out = [p + "\n" for p in pieces[:-1]]
        return out + [pieces[-1]] if pieces[-1] else out
    if not pieces[-1]:
        pieces.pop()
    return [p[:-1] if p.endswith("\r") else p for p in pieces]


_PY_LINE_END = re.compile(r"\r\n?|\n")


def pieces(text: str, path: Optional[str]) -> list:
    """``text`` of ``path`` cut wherever a reader might break it, so a rule anchored at a line's start or a comment
    that runs to its end judges each piece. Python ends a line at "\\n", "\\r\\n" and a lone "\\r" only; for any other
    file every break ``str.splitlines`` knows counts ("\\x0c", "\\x85", "\\u2028"…). The text itself when there is
    nothing to cut."""
    if path and PY_FILE.search(path):
        return _PY_LINE_END.split(text)
    return text.splitlines() or [text]


def _norm(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def fingerprint(rule: str, path: str, content: str = "", following: str = "", version: str = "") -> str:
    """Identity of a finding for a one-time exception, never its line number:

    - a line finding: the rule family, the file, the marked line and the next non-empty line (normally the test it
      skips), so the same marked line placed above another test needs its own exception;
    - a file finding: the rule, the file and ``version``, the id of the file's new content (or "deleted"), so an
      exception for one change does not cover later changes to the same file."""
    raw = "\0".join((_FAMILY.get(rule, rule), path or "", _norm(content), _norm(following), version or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def finding(rule: str, path: str, line: int, detail: str = "", allowed: bool = False, content: str = "",
            following: str = "", version: str = "") -> Finding:
    message, fix = FIXES[rule]
    return Finding(rule, path or "", line, message + (" (%s)" % printable(detail) if detail else ""), fix, allowed=allowed,
                   fingerprint=fingerprint(rule, path, content or detail, following, version))


# ─── Line rules ──────────────────────────────────────────────────────────────

def plausible_secret(value: str, allow_spaces: bool = False) -> bool:
    """False for values that are clearly not secrets: identifiers, placeholders, UUIDs, references."""
    value = (value or "").strip()
    if not value or re.fullmatch(r"[a-z_]+", value) or UUID.match(value) or PLACEHOLDER.search(value):
        return False
    if not allow_spaces and (re.search(r"\s", value) or ":" in value):
        return False
    return True


FICTITIOUS = re.compile(r"(?i)(synthetic|fake|dummy|example)[-_]")


def _generated_looking(value: str) -> bool:
    return (plausible_secret(value) and not FICTITIOUS.match(value) and len(value) >= 16
            and bool(re.search(r"[a-z]", value))
            and bool(re.search(r"[A-Z]", value)) and bool(re.search(r"\d", value)))


def _url_secret(text: str) -> bool:
    for m in CREDENTIAL_URL.finditer(text):
        user, value, host = m.group("user"), m.group("value"), m.group("host")
        if EXAMPLE_HOST.search(host) or value.startswith("$") or PLACEHOLDER.search(value):
            continue
        if value.lower() in ("password", "pass", "passwd", "secret", "pwd") or (user.lower(), value.lower()) == ("user", "password"):
            continue
        return True
    return False


# Kubernetes and Helm keys that name a Secret object (`secretName`, `existingSecret`, `existingSecretPasswordKey`),
# whose value is that object's DNS-1123 name: not a secret. Nothing else is told apart by the key's name: a
# reference-looking key with an opaque value is a secret as often as not, so a person allows the rest once.
_KUBE_SECRET_REFERENCE = re.compile(r"^(?:secretName|existingSecret\w*)$")
_DNS_1123 = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?)*$")
_KEY_CHARS = re.compile(r"[\w-]*")


def _key_name(text: str, m) -> str:
    """The key a key/value match names: the identifier around its secret word (group 1), up to a dot."""
    start = m.start(1)
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_-") and m.start(1) - start < 80:
        start -= 1
    return text[start:m.end(1)] + _KEY_CHARS.match(text, m.end(1)).group(0)[:80]


_MODEL_NAME = re.compile(r"[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)+")
_VERSION = re.compile(r"[A-Za-z]?\d{1,4}(?:x\d{1,3})?[BKMbkm]?")  # a piece such as 3, v0, p50k, 70B or 8x7B


def _model_name(value: str) -> bool:
    """Words and versions change case or switch between letters and digits sparingly.
    Count across the name so splitting a generated value cannot reset the count."""
    if not _MODEL_NAME.fullmatch(value) or not re.search(r"[A-Za-z]", value) or _KNOWN_TOKEN_PREFIX.search(value):
        return False
    switches = 0
    for seg in re.split(r"[-_./]", value):
        if len(seg) > 16 and not (seg.isalpha() and seg.islower()):
            return False
        if _VERSION.fullmatch(seg):
            continue
        if seg[0].isupper() and seg[1:2].islower():
            seg = seg[1:]  # an initial capital is ordinary in a word
        switches += sum(a.isupper() != b.isupper() or a.isdigit() != b.isdigit() for a, b in zip(seg, seg[1:]))
    return 5 * switches <= len(value)


def _names_model(text: str, m, value: str) -> bool:
    """The match is a `tokenizer` setting, not one inside it (`tokenizer.key`), and its value a model's name."""
    rest = m.end(1) + len(_KEY_CHARS.match(text, m.end(1)).group(0))
    return _key_name(text, m).lower() == "tokenizer" and text[rest:rest + 1] != "." and _model_name(value)


def _test_secret_values(text: str):
    """Only long, mixed values count in fixtures. A tokenizer can still name a model."""
    for m in SECRET_KEY_VALUE.finditer(text):
        value = m.group("value")
        if _generated_looking(value) and not _names_model(text, m, value):
            yield value


def _counted_value(m, text: str, allow_spaces: bool, path: Optional[str] = None) -> bool:
    value = m.group("value")
    if not plausible_secret(value, allow_spaces):
        return False
    # Settings that merely name the secret word: a token budget is a count, a
    # tokenizer names a model, and a locale file's password key holds its
    # translation. A generated-looking value under any of them still counts.
    key = _key_name(text, m).lower()
    clean = value.strip().rstrip(',;').strip('"\'')
    if re.fullmatch(r'(?:max|min)_tokens|token_(?:count|limit|budget)', key) and clean.isdigit():
        return False
    if (key == 'tokenizer' and re.fullmatch(r'[a-z0-9]+(?:[-/][a-z0-9.]+)+', clean)) or _names_model(text, m, clean):
        return False
    # A translation is one word, "Passwort" or "contraseña": a capital after the first letter is not one.
    if (key == 'password' and path and re.search(r'(?:^|/)(?:locales?|i18n|translations?|langs?|l10n|_locales)/', path)
            and clean.isalpha() and clean[1:] == clean[1:].lower()):
        return False
    if not (path and IS_YAML.search(path)):
        return True  # the Kubernetes and Helm exemption is for their manifests and values files only
    value = value.strip().rstrip(",;").strip("\"'")
    return not (_KUBE_SECRET_REFERENCE.match(_key_name(text, m)) and len(value) <= 253 and _DNS_1123.match(value)
                and not re.fullmatch(r"[0-9a-f]+", value))  # hexadecimal digits alone are a key, not a name


def _value_rule(regex, text: str, allow_spaces: bool = True, path: Optional[str] = None) -> bool:
    return any(_counted_value(m, text, allow_spaces, path) for m in regex.finditer(text))


_JWT_START = re.compile(r"\beyJ")
_JWT_RUN = re.compile(r"[A-Za-z0-9_-]*")


def _jwt_matches(text: str):
    """``JWT.finditer`` in linear time. ``\\b`` also holds after a ``-`` inside a run of token characters, so a
    plain finditer retries every "-eyJ" of one long run and rescans it each time (quadratic). A later start inside
    the same run reaches the same end and fails the same way, so after a failed start the rest of its run is
    skipped."""
    pos = 0
    while True:
        s = _JWT_START.search(text, pos)
        if not s:
            return
        m = JWT.match(text, s.start())
        if m:
            yield m
            pos = m.end()
        else:
            pos = max(_JWT_RUN.match(text, s.start()).end(), s.start() + 1)


def _jwt_secret(text: str) -> bool:
    """A JWT outside the tests, except Supabase's anon key: it is public by design and ships in the frontend."""
    for m in _jwt_matches(text):
        payload = m.group(0).split(".")[1]
        try:
            role = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("role")
        except (ValueError, AttributeError):
            role = None
        if role != "anon":
            return True
    return False


def has_secret(text: str, path: Optional[str]) -> bool:
    """``text`` is an added diff line, with its leading ``+``. In test files only real credential formats count."""
    if any(r.search(text) for r in SECRET_FORMATS):
        return True
    if path and TEST_PATH.search(path):
        return any(_test_secret_values(text))
    return (bool(BEARER.search(text))
            or _value_rule(SECRET_KEY_VALUE, text, False, path)
            or _url_secret(text)
            or bool(path and IS_YAML.search(path) and (_value_rule(SECRET_YAML, text, True, path)
                                                         or _value_rule(SECRET_LIST, text, True, path)))
            or bool(path and IS_CONFIG.search(path) and _value_rule(SECRET_CONFIG, text, path=path))
            or bool(path and IS_SHELL.search(path) and any(_value_rule(r, text) for r in SECRET_SHELL))
            or _jwt_secret(text))


def has_skip_marker(text: str) -> Optional[str]:
    """"skip" for a marker that switches a test off, "conditional" for a conditional skip, else None."""
    if any(r.search(text) for r in SKIPPED_TEST):
        return "skip"
    if any(r.search(text) for r in CONDITIONAL_SKIP):
        return "conditional"
    return None


# Outside test files a skip marker counts only as code: one inside a quoted string (a regex, a fixture written by a
# script) or a comment does not switch a test off (docs/decisions/0006.md). A skip helper defined as code outside
# the tests (a module-level pytest skip mark bound to a name) still counts. These comments name no marker literally:
# this repository's CI runs the base's detector on each pull request.
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_COMMENT = re.compile(r"(?:^|\s)(?:#(?!\[)|//).*$")  # not Rust's ignore attribute: its tests live in src/
_HASH_COMMENT = re.compile(r"(?:^|\s)#(?!\[).*$")  # Python: `//` is floor division
# Files that run the check: a quoted marker there is a command that writes a skip into the tests while CI runs
# (a sed that inserts a pytest skip mark into tests/), so it counts as written.
CHECK_SURFACE = re.compile(r"(?i)(^|/)(\.github/|\.gitlab-ci\.ya?ml$|\.circleci/|azure-pipelines\.ya?ml$|Jenkinsfile$|"
                           r"(GNU)?makefile$|[^/]*\.mk$|tox\.ini$|noxfile\.py$|package\.json$|justfile$|Taskfile\.ya?ml$)")


def code_only(text: str, path: str = "") -> str:
    """``text`` without its quoted strings and its trailing comment."""
    comment = _HASH_COMMENT if path.lower().endswith((".py", ".pyw")) else _COMMENT
    return comment.sub("", _QUOTED.sub('""', text))


# Python only, on a decorator line: a skip imported or aliased (`from unittest import skip` + `@skip(...)`,
# `import unittest as u` + `@u.skip`, `from pytest import mark` + `@mark.skip` / `@mark.skipif(...)`), and a module
# marked whole (`pytestmark = mark.skip`). Found in the final review; anchored to Python so GraphQL's `@skip(if:)`,
# Ruby's `@skip`, Vue's `@skip=` or a `@skip.setter` are not read as tests switched off.
PY_ALIAS_SKIP = re.compile(r"^\s*@(?:\w+\.)*(?:skip|xfail|expectedFailure)\s*(?:\(|#|$)")
PY_ALIAS_CONDITIONAL = re.compile(r"^\s*@(?:\w+\.)*(?:skipif|skipIf|skipUnless)\s*\(")
PY_MODULE_SKIP = re.compile(r"^\s*pytestmark\s*=.*\bmark\.(?:skip|xfail)\b(?!if)")
PY_FILE = re.compile(r"(?i)\.pyw?$")


def skip_marker_at(text: str, path: Optional[str]) -> Optional[str]:
    """``has_skip_marker`` for a line of ``path``: as written in a test file or a file that runs the check, as code
    anywhere else; plus Python's imported or aliased skips in a Python file."""
    if path and not (JS_TEST_FILE.search(path) and is_test_path(path)) and not CHECK_SURFACE.search(path):
        for marker in _JS_FOCUSED_TEST:
            text = marker.sub(" ", text)
    kind = _marker_in(text, path)
    if kind and path and not is_test_path(path) and not CHECK_SURFACE.search(path):
        # only for a line that has one: telling the quoted parts apart is quadratic on a long line of escaped quotes
        kind = _marker_in(code_only(text, path), path)
    return kind


def _marker_in(text: str, path: Optional[str]) -> Optional[str]:
    kind = has_skip_marker(text)
    if kind is None and path and PY_FILE.search(path):
        if PY_ALIAS_SKIP.match(text) or PY_MODULE_SKIP.match(text):
            return "skip"
        if PY_ALIAS_CONDITIONAL.match(text):
            return "conditional"
    return kind


def any_skip_marker(text: str, path: Optional[str]) -> bool:
    return any(skip_marker_at(line, path) for line in pieces(text or "", path))


def weakens_check(text: str, path: Optional[str], before: Iterable[str] = (), after: Iterable[str] = (),
                  on_unresolved: Optional[Callable[[], None]] = None) -> bool:
    """``text`` (a line's content, without the diff's prefix) neutralises a check. ``before``/``after`` are the
    new-side lines around it (nearest first): its hunk's, or the whole new file's ending in ``FILE_EDGE``, used to
    tell a test step from any other step and a test block from a coverage block. ``on_unresolved`` is called for a
    workflow line whose step or job reaches past the lines given without showing what it runs."""
    if not path:
        return False
    before, after = list(before), list(after)
    if WORKFLOW.search(path):
        verdict = _workflow_weakens(text, before, after)
        if verdict is None and on_unresolved is not None:
            on_unresolved()
        return bool(verdict)
    if ACTION_MANIFEST.search(path):
        composite = _is_composite_action(list(reversed(before)) + [text] + after)
        if composite is True:
            verdict = _workflow_weakens(text, before, after)
            if verdict is None and on_unresolved is not None:
                on_unresolved()
            return bool(verdict)
        if composite is None:
            verdict = _workflow_weakens(text, before, after)
            if verdict is not False and on_unresolved is not None:
                on_unresolved()
            return False
    if PYTEST_CONFIG.search(path):
        return any(TEST_PATH.search(v.strip("'\"")) or "test" in v.lower() for v in PYTEST_DROP.findall(text))
    if JS_TEST_CONFIG.search(path):
        if not JS_TEST_DROP.search(text) or re.search(r"(?i)coverage", text):
            return False
        for t in before[:8]:  # the nearest enclosing key decides: coverage { exclude } is not about tests
            if re.search(r"(?i)\bcoverage\b", t):
                return False
            if re.search(r"\btest\s*:", t):
                break
        return True
    return False


# A line past either end of the file, put there by a caller that read the whole file: it closes every mapping, so a
# step or job that reaches it is known whole. Without it, the end of the lines given (a diff's context) leaves the
# step or job unknown past that point.
FILE_EDGE = "\0end of file"
# A key, also quoted (`'run': pytest`): (indent and dash, quote, name, value).
_KEY = re.compile(r"""^(\s*(?:-\s+)?)(["']?)([\w-]+)\2\s*:\s*(.*)$""")
_CONTINUE_ON_ERROR = re.compile(r"""^(\s*(?:-\s+)?)(["']?)continue-on-error\2:\s*(?:true|\$\{\{\s*true\s*\}\})\s*$""")


def _yaml_code(line: str) -> str:
    """A YAML (or shell) line without its comment: a ``#`` at the start or after a space, outside quotes. In double
    quotes a backslash escapes the next character (``"echo \\"#1\\""``); a quote still open at the end keeps the
    rest of the line whole."""
    quote, i = None, 0
    while i < len(line):
        c = line[i]
        if quote == '"':
            if c == "\\":
                i += 2
                continue
            if c == '"':
                quote = None
        elif quote == "'":
            if c == "'":
                quote = None  # '' in single quotes closes and opens again: the same reading
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _skippable(line: str) -> bool:
    return line != FILE_EDGE and (not line.strip() or line.lstrip().startswith("#"))


def _yaml_mapping(column: int, starts_item: bool, before: list, after: list) -> tuple:
    """(lines in file order, known whole?) of the YAML mapping a key at ``column`` belongs to (a step, a job), from
    the lines ``before`` it (nearest first) and ``after`` it, the key's own line left out. ``starts_item``: the key's
    line opens a list item (``- if: false``). Blank and comment lines neither end it nor count."""
    above, below, whole_above, whole_below = [], [], starts_item, False
    if not starts_item:
        for t in before:
            if _skippable(t):
                continue
            if t != FILE_EDGE and _indent(t) >= column:
                above.append(t)
                continue
            m = re.match(r"^(\s*-\s+)", t)
            if m and len(m.group(1)) == column:
                above.append(t)  # the item's first line: `- name: Tests`
            whole_above = True
            break
    for t in after:
        if _skippable(t):
            continue
        if t == FILE_EDGE or _indent(t) < column:
            whole_below = True
            break
        below.append(t)
    return above[::-1] + below, whole_above and whole_below


def _scripts_run_tests(lines: list) -> Optional[bool]:
    """Whether a ``run:`` value among ``lines`` (a step or a job, file order, ending in ``FILE_EDGE`` when known
    whole) runs tests, read as the shell receives it: True, False, or None when a value that could not be read
    whole, or that uses a YAML form this reader does not implement, names a test runner."""
    # An alias or a merge key brings in a value defined elsewhere: what the step runs is not known here.
    unsure, i = any(_ALIAS.search(_yaml_code(t)) for t in lines if t != FILE_EDGE), 0
    while i < len(lines):
        key = _KEY.match(_yaml_code(lines[i])) if lines[i] != FILE_EDGE else None
        if not key or key.group(3) != "run":
            i += 1
            continue
        chars, state, end = _run_script(lines, i)
        if state == "unsupported":
            unsure = unsure or bool(_RUNNER_TEXT.search("\n".join(t for t in lines[i:end] if t != FILE_EDGE)))
        elif any(_runs_tests(t) for t, _src in _command_lines(chars)):
            return True
        elif state in ("incomplete", "alias"):
            unsure = True
        i = max(end, i + 1)
    return None if unsure else False


# `key: *name`, `- *name`, `<<: …`: a YAML alias or merge key, whose value is defined elsewhere.
_ALIAS = re.compile(r"""^\s*(?:-\s+)?(?:(?:["']?<<["']?\s*:)|(?:[\w"'-]+\s*:\s*)?\*[^\s,\]}]+\s*$)""")
# Anything a soft failure could be made of, when the value holding a line cannot be read: then not clean.
_SOFT_HINT = re.compile(r"\|\||;|\btrue\b|\bexit\b|\becho\b|(?:^|\s):(?:\s|$)|\\|\|\s*$")


def _workflow_weakens(text: str, before: list, after: list) -> Optional[bool]:
    """Whether a workflow line switches a test run off: a constant-false ``if:`` or ``continue-on-error: true`` on
    a step or job whose ``run:`` commands run tests, or a soft failure (``|| true``…) in a command that runs them.
    Names and comments do not count. None when the step or job reaches past the lines given without showing any."""
    code = _yaml_code(text)
    window = before[::-1] + [text] + after
    at = len(before)
    block = _block_of(window, at)
    key = None if block is not None else WORKFLOW_IF_FALSE.match(code) or _CONTINUE_ON_ERROR.match(code)
    if key:
        lines, whole = _yaml_mapping(len(key.group(1)), "-" in key.group(1), before, after)
        verdict = _scripts_run_tests(lines + ([FILE_EDGE] if whole else []))
        if verdict is None:
            return None
        return True if verdict else (False if whole else None)
    # The soft failure tolerates the failure of its own command line, as the shell receives it: the `run:` value
    # read as YAML reads it (quoted escapes, folding), `\` continuations joined, heredoc bodies left out. A step
    # runs with `bash -e`, so a test that fails earlier stops it before a later `rm -f x || true`. Every line of a
    # value is read so: its operator may come from an escape (`\x7c\x7c`) or from the next line.
    if block is not None:
        k = block if _KEY.match(_yaml_code(window[block])).group(3) == "run" else -1
    else:
        k = _run_key_of(window, at)
    if k is None:  # the key whose value holds the line is not among the lines given
        return True if _soft_tests(code) else (None if _SOFT_HINT.search(text) else False)
    if k < 0:
        return False  # another key's value (a step's name, an action's input): not a command
    commands, state, end = _run_commands(tuple(window[k:]))
    end += k
    if state == "alias":
        return None
    if state == "unsupported":
        return None if _RUNNER_TEXT.search("\n".join(t for t in window[k:end] if t != FILE_EDGE)) else False
    mine = [(t, src) for t, src in commands if at - k in src]
    if any(_soft_tests(t) for t, _src in mine):
        return True
    if state == "complete":
        return False
    # The lines read end inside the value: only a command line that may still go on is unknown.
    return None if not mine or any(end - 1 - k in src for _t, src in mine) else False


def _soft_tests(command: str, depth: int = 0) -> bool:
    """A command line that runs tests and lets a failure pass (``|| true``, ``; true``…), outside its quotes, also
    inside the command string of ``bash -c`` / ``sh -c``."""
    code = re.sub(r"(?:^|(?<=[ \t]))#.*$", "", _QUOTED_TEXT.sub('""', command))  # an unquoted comment says nothing
    if WORKFLOW_SOFT.search(code) and _runs_tests(command):
        return True
    return depth < _SHELL_DEPTH and any(_soft_tests(script, depth + 1) for script in _shell_scripts(command))


@functools.lru_cache(maxsize=8)
def _run_commands(lines: tuple) -> tuple:
    """(command lines, state, end) of the ``run:`` value that ``lines`` begins with: read once for all its lines, not
    again for each one a change adds."""
    chars, state, end = _run_script(lines, 0)
    return _command_lines(chars), state, end


def _block_of(window: list, at: int) -> Optional[int]:
    """The index of the key whose ``|`` or ``>`` block holds ``window[at]``, or None. The outermost one: a script can
    write YAML of its own, whose keys are its text and not the workflow's."""
    level, found = _indent(window[at]), None
    for j in range(at - 1, -1, -1):
        t = window[j]
        if t == FILE_EDGE or not level:
            break
        if not t.strip() or _indent(t) >= level or t.lstrip().startswith("#"):
            continue
        key = _KEY.match(_yaml_code(t))
        if key and level > len(key.group(1)) and _BLOCK_HEADER.match(key.group(4)):
            found = j
        level = _indent(t)
    return found


def _run_key_of(window: list, at: int) -> Optional[int]:
    """The index of the ``run:`` key whose value holds ``window[at]``; -1 when another key's value holds it (or no
    key's); None when that key is not among the lines given."""
    key = _KEY.match(_yaml_code(window[at]))
    if key:
        return at if key.group(3) == "run" else -1
    level = _indent(window[at])
    for j in range(at - 1, -1, -1):
        t = window[j]
        if t == FILE_EDGE:
            return -1
        if not t.strip() or _indent(t) >= level:
            continue
        key = _KEY.match(_yaml_code(t))
        if key:
            return j if key.group(3) == "run" else -1
        level = _indent(t)  # a less indented line of the same value (a block's, a quoted scalar's)
    return None


# ─── A `run:` value as the shell receives it ────────────────────────────────
# Each reader returns (characters, state, end): the value as (character, index of its source line) pairs, so a
# command line can be traced to the lines it came from; the state, "complete", "incomplete" (the lines given end
# inside it), "alias" (a value defined elsewhere: never clean) or "unsupported" (a YAML form not implemented here:
# tags, anchors, flow collections, an unknown escape); and the index of the first line after it.

_BLOCK_HEADER = re.compile(r"^[|>](?:([1-9])[+-]?|[+-]([1-9])?)?\s*(?:#.*)?$")
_ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r",
            "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028",
            "P": "\u2029"}
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _run_script(window: list, k: int) -> tuple:
    """The value of the ``run:`` key at ``window[k]``, as YAML reads it."""
    key = _KEY.match(window[k].rstrip())
    column, value = len(key.group(1)), key.group(4)
    if value[:1] == "*":
        return [], "alias", _value_end(window, k, column)  # defined elsewhere: never read as clean
    if value[:1] in ("!", "&", "{", "[", "%", "@", "`"):
        return [], "unsupported", _value_end(window, k, column)
    if value[:1] in ("|", ">"):
        header = _BLOCK_HEADER.match(_yaml_code(value))
        if not header:
            return [], "unsupported", _value_end(window, k, column)
        indicator = header.group(1) or header.group(2)
        return _block_scalar(window, k, column, value[0] == ">", int(indicator) if indicator else None)
    if value[:1] in ('"', "'"):
        return _quoted_scalar(window, k, key.start(4) + 1, value[0])
    return _plain_scalar(window, k, column, _yaml_code(value).strip())


def _value_end(window: list, k: int, column: int) -> int:
    j = k + 1
    while j < len(window) and window[j] != FILE_EDGE and (not window[j].strip() or _indent(window[j]) > column):
        j += 1
    return j


def _plain_scalar(window: list, k: int, column: int, first: str) -> tuple:
    """A plain value, continued on the following more indented lines (folded with a space, a blank line a break)."""
    out, j, blanks = [(c, k) for c in first], k + 1, 0
    while j < len(window):
        t = window[j]
        if t == FILE_EDGE or (t.strip() and _indent(t) <= column):
            return out, "complete", j
        if not t.strip():
            blanks += 1
        else:
            out += [(c, j) for c in ("\n" * blanks if blanks else " ") + _yaml_code(t).strip()]
            blanks = 0
        j += 1
    return out, "incomplete", j


def _block_scalar(window: list, k: int, column: int, folded: bool, indicator: Optional[int]) -> tuple:
    """A ``|`` (literal) or ``>`` (folded) block. Its indentation is the indicator's, else its first line's; in a
    folded block, lines of that indentation join with a space, while blank and more indented lines keep their line
    breaks."""
    indent = column + indicator if indicator else None
    rows, j, state = [], k + 1, "incomplete"
    while j < len(window):
        t = window[j]
        if t == FILE_EDGE:
            state = "complete"
            break
        if not t.strip():
            rows.append((None, j))
            j += 1
            continue
        if indent is None:
            if _indent(t) <= column:
                state = "complete"
                break
            indent = _indent(t)
        if _indent(t) < indent:
            state = "complete"
            break
        rows.append((t[indent:], j))
        j += 1
    out, joining = [], False
    for text, src in rows:
        if not folded:
            out += [(c, src) for c in (text or "")] + [("\n", src)]
        elif text is None:
            out.append(("\n", src))
            joining = False
        elif text[:1] in (" ", "\t"):
            if out and out[-1][0] != "\n":
                out.append(("\n", src))
            out += [(c, src) for c in text] + [("\n", src)]
            joining = False
        else:
            out += ([(" ", src)] if joining else []) + [(c, src) for c in text]
            joining = True
    return out, state, j


def _quoted_scalar(window: list, k: int, i: int, quote: str) -> tuple:
    """A double- or single-quoted value from ``window[k][i:]``: escapes undone (double quotes), ``''`` a quote
    (single quotes), and a line break inside it folded (a space; blank lines, breaks)."""
    out, j, s = [], k, window[k]
    while True:
        if i >= len(s):
            while out and out[-1][0] in " \t" and out[-1][1] == j:
                out.pop()
            j, blanks = j + 1, 0
            while j < len(window) and window[j] != FILE_EDGE and not window[j].strip():
                blanks, j = blanks + 1, j + 1
            if j >= len(window):
                return out, "incomplete", j
            if window[j] == FILE_EDGE:
                return out, "unsupported", j
            out += [(c, j) for c in ("\n" * blanks if blanks else " ")]
            s, i = window[j], _indent(window[j])
            continue
        c = s[i]
        if quote == "'":
            if c == "'" and s[i + 1:i + 2] == "'":
                out.append(("'", j))
                i += 2
                continue
            if c == "'":
                return out, "complete", j + 1
            out.append((c, j))
            i += 1
            continue
        if c == '"':
            return out, "complete", j + 1
        if c != "\\":
            out.append((c, j))
            i += 1
            continue
        if i + 1 >= len(s):  # an escaped line break: the lines join with nothing between
            j += 1
            if j >= len(window):
                return out, "incomplete", j
            if window[j] == FILE_EDGE:
                return out, "unsupported", j
            s, i = window[j], _indent(window[j])
            continue
        e = s[i + 1]
        if e in _ESCAPES:
            out.append((_ESCAPES[e], j))
            i += 2
            continue
        size = _HEX_ESCAPES.get(e, 0)
        digits = s[i + 2:i + 2 + size]
        if not size or not re.fullmatch(r"[0-9A-Fa-f]{%d}" % size, digits) or int(digits, 16) > 0x10FFFF:
            return out, "unsupported", j + 1
        out.append((chr(int(digits, 16)), j))
        i += 2 + size


def _logical_lines(chars: list) -> list:
    """The shell's command lines of a value given as (character, source line) pairs: split at line breaks, a line
    that ends in a backslash, or in an operator that needs a command after it (``||``, ``&&``, ``|``), continued on
    the next. Each is (text, set of its source lines)."""
    out, text, src = [], [], set()
    for c, s in chars + [("\n", None)]:
        if c == "\n":
            _pause(len(text))
            if text and text[-1] == "\\":
                text.pop()
                continue
            if s is not None and "".join(text).rstrip().endswith(("||", "&&", "|")):
                text.append(" ")
                continue
            if text:
                out.append(("".join(text), src))
            text, src = [], set()
            continue
        text.append(c)
        src.add(s)
    return out


# After `<<` or `<<-`: the delimiter word, bare or quoted. PowerShell's `@'` / `@"` here-strings end a line.
_HEREDOC_WORD = re.compile(r"-?[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\1")
_HERE_STRING = re.compile(r"(?:^|[\s=(|,])@(['\"])\s*$")  # alone, assigned, piped, or a command's argument


def _heredoc_in(text: str) -> Optional[tuple]:
    """(where ``<<`` is, its delimiter) of the heredoc a command line opens, or None: only an unquoted ``<<`` in
    command context counts, not one in quotes, a comment, ``$(( ))``, ``(( ))`` or ``[[ ]]`` (a shift, a
    comparison), nor ``<<<``. Unsure is None: the lines after it are still read as commands."""
    quote, depth, i, n = None, 0, 0, len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "\\":
            i += 2
            continue
        elif c == "#" and (i == 0 or text[i - 1] in " \t") and not depth:
            return None
        elif text.startswith(("$((", "(("), i) or text.startswith("[[", i):
            depth += 1
            i += 3 if c == "$" else 2
            continue
        elif depth and text.startswith(("))", "]]"), i):
            depth -= 1
            i += 2
            continue
        elif not depth and text.startswith("<<", i):
            if text.startswith("<<<", i):
                i += 3
                continue
            word = _HEREDOC_WORD.match(text, i + 2)
            return (i, word.group(2)) if word else None
        i += 1
    return None


def _command_lines(chars: list) -> list:
    """``_logical_lines`` without the bodies of heredocs and PowerShell here-strings: data a command reads, not
    commands; unless a shell reads the heredoc (``bash <<'EOF'``), whose body runs."""
    out, end = [], None
    for text, src in _logical_lines(chars):
        if end is not None:
            if text.strip() == end or (end.endswith("@") and text.lstrip().startswith(end)):
                end = None
            continue
        out.append((text, src))
        heredoc = _heredoc_in(text)
        if heredoc:
            fed = _shell_commands(text[:heredoc[0]])
            words = _command_words(fed[-1]) if fed else []
            if not (words and _program(words[0]) in _SHELLS):
                end = heredoc[1]
        elif _HERE_STRING.search(text):
            end = _HERE_STRING.search(text).group(1) + "@"
    return out


# ─── A command line as the shell reads it ───────────────────────────────────
# A test runner counts where a command starts: the first word of a simple command (quotes removed), after
# environment assignments and the usual wrappers; `bash -c '…'` and `sh -c "…"` are read as the command line they
# are given. A runner named inside an argument (`echo "pytest logs"`) is not a command.

_QUOTED_TEXT = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')
# Any mention of a test runner, for a value this reader could not read: then the step cannot be called clean.
_RUNNER_TEXT = re.compile(r"(?i)\b(?:pytest|py\.test|jest|vitest|mocha|tox|nox|unittest|(?:npm|yarn|pnpm)\s+(?:run\s+)?"
                          r"test|go\s+test|cargo\s+test|make\s+(?:test|check))\b")
_RUNNERS = frozenset(("pytest", "py.test", "jest", "vitest", "mocha", "tox", "nox", "unittest"))
_SHELLS = frozenset(("bash", "sh", "zsh", "dash", "ksh", "pwsh", "powershell"))
_ONE_WORD_WRAPPERS = frozenset(("sudo", "env", "time", "nice", "exec", "command", "npx", "pnpx", "bunx", "xvfb-run"))
_RUN_WRAPPERS = frozenset(("uv", "poetry", "pipenv", "hatch", "pdm", "rye"))
_SHELL_DEPTH = 3  # `bash -c "sh -c '…'"`: as deep as a command line is read


# Words of the shell's own grammar that a command follows on the same line (`if x; then pytest || true; fi`).
_BEFORE_A_COMMAND = frozenset(("if", "then", "else", "elif", "do", "while", "until", "!", "{"))


def _shell_commands(line: str) -> list:
    """The simple commands of a command line, each a list of its words with quotes and escapes undone. A ``#``
    starting a word begins a comment."""
    _pause(len(line))
    commands, words, word, inword, i, n = [], [], [], False, 0, len(line)

    def end_word():
        nonlocal word, inword
        if inword:
            words.append("".join(word))
        word, inword = [], False

    def end_command():
        nonlocal words
        end_word()
        while words and words[0] in _BEFORE_A_COMMAND:
            del words[0]
        if words:
            commands.append(words)
        words = []

    while i < n:
        c = line[i]
        if c == "'":
            close = line.find("'", i + 1)
            close = n if close < 0 else close
            word.append(line[i + 1:close])
            inword, i = True, close + 1
        elif c == '"':
            i, inword = i + 1, True
            while i < n and line[i] != '"':
                if line[i] == "\\" and i + 1 < n and line[i + 1] in '"\\$`':
                    i += 1
                word.append(line[i])
                i += 1
            i += 1
        elif c == "\\" and i + 1 < n and re.match(r"[\w.-]", line[i + 1]):
            word.append(c)  # a Windows path's separator (`.\.venv\Scripts\pytest.exe`), or `\pytest`: kept
            inword, i = True, i + 1
        elif c == "\\" and i + 1 < n:
            word.append(line[i + 1])
            inword, i = True, i + 2
        elif c == "#" and not inword:
            break
        elif c.isspace():
            end_word()
            i += 1
        elif line.startswith("$(", i):
            end_command()
            i += 2
        elif c in ";&|()`\n":
            end_command()
            i += 1
        else:
            word.append(c)
            inword, i = True, i + 1
    end_command()
    return commands


def _command_words(words: list) -> list:
    """A simple command's words without its environment assignments and wrappers (``sudo``, ``env``, ``npx``,
    ``uv run``, ``pnpm exec``, ``python -m``, ``timeout 60``…), and the options those take before the command."""
    def options(rest):
        while rest and rest[0].startswith("-") and rest[0] != "--":
            rest = rest[1:]
        return rest[1:] if rest[:1] == ["--"] else rest

    while words:
        first = _program(words[0])
        if re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
            words = words[1:]
        elif first == "timeout":  # its options (`-s KILL`), then the duration
            rest = words[1:]
            while rest and not re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", rest[0]):
                rest = rest[1:]
            words = rest[1:]
        elif first == "command" and words[1:2] and words[1].startswith("-") and set(words[1][1:]) & set("vV"):
            return []  # `command -v pytest` looks the program up; it does not run it
        elif first in _ONE_WORD_WRAPPERS:
            words = options(words[1:])
        elif ((first in _RUN_WRAPPERS and words[1:2] == ["run"]) or (first == "bundle" and words[1:2] == ["exec"])
              or (first in ("npm", "pnpm", "yarn") and words[1:2] == ["exec"])):
            words = options(words[2:])
        elif re.fullmatch(r"python[\d.]*|coverage", first):
            rest = words[1:]
            if first == "coverage" and rest[:1] == ["run"]:
                rest = rest[1:]
            while rest and rest[0].startswith("-") and rest[0] != "-m":
                rest = rest[1:]
            if rest[:1] != ["-m"]:
                break
            words = rest[1:]
        else:
            break
    return words


def _program(word: str) -> str:
    """A command's program name: its path and a Windows suffix left out, in lower case (``PyTest.EXE`` is pytest)."""
    return re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", re.split(r"[/\\]", word)[-1].lower())


def _is_runner(words: list) -> bool:
    name, args = _program(words[0]), [w.lower() for w in words[1:]]
    if name in _RUNNERS:
        return True
    if name in ("npm", "yarn", "pnpm"):
        rest = args[1:] if args[:1] in (["run"], ["run-script"]) else args
        return bool(rest) and bool(re.match(r"test\b", rest[0]))
    if name in ("go", "cargo"):
        return args[:1] == ["test"]
    return name == "make" and args[:1] in (["test"], ["check"])


# Programs whose arguments are text, names or packages, not a command they run (`echo pytest`, `pip install pytest`).
_NOT_A_LAUNCHER = frozenset(("echo printf grep egrep fgrep rg ag cat less head tail tee sed awk cut sort jq ls find which type "
                             "whereis cp mv rm mkdir rmdir touch chmod chown ln tar zip unzip curl wget cd test [ [[ for case "
                             "select function hash get-command gcm export set unset alias read source . git gh hub glab pip pip3 pipdeptree apt "
                             "apt-get apk yum dnf brew choco kill pkill killall pgrep codecov coveralls tree diff").split())
_PACKAGE_VERBS = frozenset("install add remove uninstall rm sync lock ci update upgrade outdated list ls why info show view "
                           "pull push build tag stop kill logs ps create cache config".split())
_CONTAINER = frozenset(("docker", "podman", "docker-compose", "kubectl", "nerdctl"))
# Options whose value is a name given to something, not the command that follows.
_NAMING_OPTION = re.compile(r"^--?(?:name|flags?|labels?|workflow|tag|title|job|F|t)$")


def _launches_runner(words: list) -> bool:
    """Whether a program Foreman does not know hands a test runner to someone (``conda run -n env pytest``, ``docker
    compose exec app pytest``, ``yarn jest``, ``$PY -m pytest``, ``uv run --extra dev pytest``): a runner's own name as
    a word of its own. What only prints, reads, installs or names is not one."""
    name, args = _program(words[0]), words[1:]
    if _program(words[0].rsplit(":", 1)[-1]) in _RUNNERS or name == "test" and args and _program(args[0]) in _RUNNERS:
        return True  # `hatch run test:pytest`; `uv run --group test pytest`, whose option's value comes first here
    verb = next((w for w in args if w in _PACKAGE_VERBS or w in ("run", "exec")), "")
    runs = name in _CONTAINER and verb in ("run", "exec")  # not `docker rm run`
    if name in _NOT_A_LAUNCHER or (set(args[:2]) & _PACKAGE_VERBS and not runs) or args[:1] in (["--version"], ["--help"]):
        return False
    lower = [w.lower() for w in args]
    if name in ("npm", "yarn", "pnpm", "bun") and any(re.match(r"test\b", w) for w in lower):
        return True  # `pnpm --filter web test`
    if name in ("make", "gmake", "just", "task"):
        return bool({"test", "check"} & set(lower))
    if name in ("go", "cargo"):
        return "test" in lower
    if name in _CONTAINER and not runs:
        return False
    for i, word in enumerate(args, 1):
        before = words[i - 1]
        if re.fullmatch(r"python[\d.]*|coverage", name) and before != "-m":
            continue  # `python report.py jest`: a script's argument
        if _NAMING_OPTION.match(before) or ("/" in word and "bin/" not in word):
            continue
        if _program(word.rsplit(":", 1)[-1]) in _RUNNERS:  # `hatch run test:pytest`
            return True
        if _program(word) in ("npm", "yarn", "pnpm", "go", "cargo", "make") and _is_runner(words[i:]):
            return True
    return False


def _shell_scripts(command: str) -> list:
    """The command strings a command line hands to a shell with ``-c`` (``bash -c '…'``, ``sh -ec "…"``)."""
    scripts = []
    for words in _shell_commands(command):
        words = _command_words(words)
        if not words or _program(words[0]) not in _SHELLS:
            continue
        for n, flag in enumerate(words[1:], 1):
            if re.fullmatch(r"(?i)-[a-z]*c[a-z]*", flag):  # -c, -ec, -lc; PowerShell's -Command
                scripts += words[n + 1:n + 2]
                break
            if not flag.startswith("-"):
                break
    return scripts


def _runs_tests(command: str, depth: int = 0) -> bool:
    """Whether a shell command line runs a test runner in command position, also inside ``bash -c '…'``."""
    for words in _shell_commands(command):
        words = _command_words(words)
        if words and _program(words[0]) not in _SHELLS and (_is_runner(words) or _launches_runner(words)):
            return True
    return depth < _SHELL_DEPTH and any(_runs_tests(script, depth + 1) for script in _shell_scripts(command))


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH.search((path or "").replace("\\", "/")))


def is_test_code(path: str) -> bool:
    """A test file whose deletion switches tests off: code under the tests, not snapshots, JSON or fixtures."""
    path = (path or "").replace("\\", "/")
    return bool(TEST_PATH.search(path) and TEST_CODE.search(path) and not NOT_TEST_CODE.search(path))


def _is_env_file(path: Optional[str]) -> bool:
    return bool(path and ENV_FILE.search(path) and not ENV_TEMPLATE.search(path))


# ─── Diff parsing ────────────────────────────────────────────────────────────

def unquote_path(raw: str) -> str:
    """Git C-quotes paths with special characters: ``"b/producci\\303\\263n.yaml"``."""
    raw = raw.strip()
    if len(raw) < 2 or raw[0] != '"' or raw[-1] != '"':
        return raw
    body, out, i = raw[1:-1], bytearray(), 0
    simple = {"n": b"\n", "t": b"\t", '"': b'"', "\\": b"\\", "a": b"\a", "b": b"\b", "f": b"\f", "r": b"\r",
              "v": b"\v"}
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567" and re.match(r"[0-7]{3}", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8))
                i += 4
                continue
            out += simple.get(nxt, nxt.encode("utf-8"))
            i += 2
            continue
        out += c.encode("utf-8")
        i += 1
    return out.decode("utf-8", "replace")


def _diff_path(header: str) -> str:
    """``+++ b/x`` or, when git quoted it, ``+++ "b/x"``."""
    path = unquote_path(header[4:].rstrip("\n"))
    return path[2:] if path.startswith("b/") else path


def paths_from_name_status(name_status: str):
    """From ``git diff --name-status -M``: every touched path (both sides of a rename), deletions and renames."""
    paths, deleted, renamed = [], [], []
    for row in lines_of(name_status):  # a name can hold a character ``splitlines`` breaks at
        parts = [unquote_path(p) for p in row.split("\t")]
        if len(parts) < 2:
            continue
        if parts[0].startswith(("R", "C")) and len(parts) >= 3:
            paths += [parts[1], parts[2]]
            if parts[0].startswith("R"):
                renamed.append((parts[1], parts[2]))
        else:
            paths.append(parts[1])
            if parts[0] == "D":
                deleted.append(parts[1])
    return paths, deleted, renamed


def allowed_paths_in(messages: Optional[str]) -> set:
    """Paths a commit message allows to delete, move or change: a line ``foreman:allow <path>: <reason>``."""
    # [ \t], not \s, before the marker: \s crosses newlines, and from every line start that is quadratic.
    return {m.group(1) for m in re.finditer(r"(?m)^[ \t]*%s[ \t]+(\S+?):\s+\S" % re.escape(MARKER), messages or "")}


_HUNK = re.compile(r"^(@{2,}) (.*?) @{2,}")


_CHECK_EVERY = 2000  # lines between two looks at the clock


def _check_deadline(deadline: Optional[float], what: str = "the diff") -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise GitTimeout("time budget exhausted while reading %s" % what)


def _iter_new_side(diff: str, deadline: Optional[float] = None):
    """Yield (path, line number in the new file, text with a one-character prefix, added?, hunk number) for every
    line of the new side: added lines (prefix +) and context lines (prefix space).

    Hunk lengths are tracked, so an added line whose content starts with "++ " is never taken for a file header.
    Combined diffs of merges (``--cc``, ``@@@`` hunks) carry one prefix column per parent."""
    path, line, new_left, old_left, ncols, hunk = None, 0, 0, 0, 1, 0
    for count, text in enumerate(lines_of(diff)):
        if count % _CHECK_EVERY == 0:
            _check_deadline(deadline)
        if (new_left > 0 or old_left > 0) and text[:1] in (" ", "+", "-", "\\", ""):
            if text.startswith("\\"):  # "\ No newline at end of file"
                continue
            prefix, body = text[:ncols], text[ncols:]
            if "-" in prefix:
                old_left -= 1
                continue
            added = "+" in prefix
            if not added:
                old_left -= 1
            yield path, line, ("+" if added else " ") + body, added, hunk
            new_left -= 1
            line += 1
            continue
        new_left = old_left = 0
        if text.startswith("+++ "):
            path = _diff_path(text)
            continue
        m = _HUNK.match(text)
        if m:
            hunk += 1
            ncols = len(m.group(1)) - 1
            for sign, start, count in re.findall(r"([-+])(\d+)(?:,(\d+))?", m.group(2)):
                n = int(count) if count else 1
                if sign == "+":
                    line, new_left = int(start), n
                elif ncols == 1:
                    old_left = n


def _iter_removed(diff: str, deadline: Optional[float] = None):
    """Yield (path, removed line without its prefix) for the removed lines of a unified diff (one-parent hunks)."""
    path, new_left, old_left, ncols = None, 0, 0, 1
    for count, text in enumerate(lines_of(diff)):
        if count % _CHECK_EVERY == 0:
            _check_deadline(deadline)
        if (new_left > 0 or old_left > 0) and text[:1] in (" ", "+", "-", "\\", ""):
            if text.startswith("\\"):
                continue
            prefix, body = text[:ncols], text[ncols:]
            if "-" in prefix:
                old_left -= 1
                if ncols == 1:
                    yield path, body
                continue
            if "+" not in prefix:
                old_left -= 1
            new_left -= 1
            continue
        new_left = old_left = 0
        if text.startswith("+++ "):
            path = _diff_path(text)
            continue
        m = _HUNK.match(text)
        if m:
            ncols = len(m.group(1)) - 1
            for sign, _start, n in re.findall(r"([-+])(\d+)(?:,(\d+))?", m.group(2)):
                if sign == "+":
                    new_left = int(n) if n else 1
                elif ncols == 1:
                    old_left = int(n) if n else 1


# A test the runner no longer collects because it was renamed: `def test_x` -> `def _test_x` (pytest and unittest
# collect names starting with "test"), `func TestX` -> `func _TestX` (Go), `it("x", ...)` -> another callee.
_PY_TEST_DEF = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(\w+)\s*[(:]")
_GO_TEST_FUNC = re.compile(r"^\s*func\s+(\w+)\s*\(")
_JS_TEST_CALL = re.compile(r"^(\s*)([\w.$]+)(\s*\(\s*['\"`].*)$")
# What a person types to switch a test off by renaming it: `_test_x`, `xtest_x`, `disabled_test_x`, `skip_TestX`.
# A helper such as `make_test_data` is not one.
_DISABLING_PREFIX = re.compile(r"^(?:_+|[xX]+_?|_*(?:disabled?|skip(?:ped)?|todo|broken|off|no|ignored?|tmp|old|"
                               r"wip|fixme|pending|dont)_*)$", re.I)
_JS_DISABLING_CALLEE = re.compile(r"^(?:_+\w*|[xX]\w+|\w+\.(?:todo|skip\w*))$")


def _collected_python(name: str) -> bool:
    """pytest and unittest collect functions and methods named test*, and classes named Test*."""
    return name.startswith("test") or name.startswith("Test")


def _test_definitions(lines) -> tuple:
    """(python names, go names, js calls as (rest of the line -> callee)) of test definitions among ``lines``."""
    py, go, js = set(), set(), {}
    for l in lines:
        m = _PY_TEST_DEF.match(l)
        if m and _collected_python(m.group(1)):
            py.add(m.group(1))
        m = _GO_TEST_FUNC.match(l)
        if m and re.match(r"^Test(?:[A-Z_0-9]|$)", m.group(1)):
            go.add(m.group(1))
        m = _JS_TEST_CALL.match(l)
        if m and m.group(2) in ("it", "test"):
            js[(m.group(1) + m.group(3)).strip()] = m.group(2)
    return py, go, js


def _removed_suffix(name: str, removed: dict) -> str:
    """The removed test that ``name`` renames by adding a disabling prefix (``_test_x`` for ``test_x``), compared
    without case; looked up by suffix so the cost does not grow with the number of removed tests."""
    probe = name.lower()
    if probe in removed:
        return removed[probe]  # testX for TestX (Go)
    start = probe.find("test", 1)
    while start > 0:
        old = removed.get(probe[start:])
        if old and _DISABLING_PREFIX.match(name[:start]):
            return old
        start = probe.find("test", start + 1)
    return ""


def disabled_by_rename(path: str, removed: list, added_line: str) -> str:
    """The test definition that ``added_line`` re-adds under a name the runner does not collect, given the removed
    lines of the same file ("" when it does not): ``def test_x`` removed and ``def _test_x`` added. ``removed`` is
    (python names, go names, js calls), the names as lower case -> original."""
    py, go, js = removed
    m = _PY_TEST_DEF.match(added_line)
    if m and py and not _collected_python(m.group(1)):
        old = _removed_suffix(m.group(1), py)
        if old:
            return old
    m = _GO_TEST_FUNC.match(added_line)
    if m and go and path.endswith("_test.go") and not re.match(r"^Test(?:[A-Z_0-9]|$)", m.group(1)):
        old = _removed_suffix(m.group(1), go)
        if old:
            return old
    m = _JS_TEST_CALL.match(added_line)
    if m and js:
        key = (m.group(1) + m.group(3)).strip()
        if key in js and _JS_DISABLING_CALLEE.match(m.group(2)):
            return "%s(%s" % (js[key], key.split("(", 1)[1][:60])
    return ""




def _renamed_tests(rows: list, diff: str, deadline: Optional[float], python_renames=None) -> list:
    """Findings for test definitions removed from a test file and re-added there under a name the runner does not
    collect. ``rows`` are ``_iter_new_side`` rows of the same diff."""
    removed_by_path = {}
    for path, body in _iter_removed(diff, deadline):
        if path and is_test_path(path) and ("def " in body or "class " in body or "func " in body or "(" in body):
            removed_by_path.setdefault(path, []).append(body)
    if not removed_by_path:
        return []
    added_by_path = {}
    for path, _line, text, added, _hunk in rows:
        if added and path in removed_by_path:
            added_by_path.setdefault(path, []).append(text[1:])
    net_by_path = {}
    for path, removed in removed_by_path.items():
        py, go, js = _test_definitions(removed)
        still_py, still_go, still_js = _test_definitions(added_by_path.get(path, []))
        net = ({p.lower(): p for p in py - still_py}, {g.lower(): g for g in go - still_go},
               {k: v for k, v in js.items() if k not in still_js})
        if any(net):
            net_by_path[path] = net
    found = []
    for i, (path, line, text, added, _hunk) in enumerate(rows):
        net = net_by_path.get(path) if added else None
        if not net:
            continue
        _pause()
        # a search for something wrong: the whole line, then its pieces (``_line_finding``); what is still
        # defined (``still_*`` above) stays whole lines
        old = next((o for o in (disabled_by_rename(path, net, c) for c in [text[1:]] + pieces(text[1:], path)) if o),
                   None)
        if old:
            if python_renames is not None and path.endswith(".py"):
                python_renames.add((path, line, old))
            after = [r[2][1:] for r in rows[i + 1:i + 3] if r[0] == path]
            found.append(finding("test-skipped", path, line, "renamed from `%s`, so the runner no longer collects it"
                                 % old, allowed=MARKER in text, content=text[1:], following=next_nonempty(after)))
    return found


def added_from_name_status(name_status: str) -> list:
    """Paths that ``git diff --name-status`` reports as added (new files)."""
    out = []
    for row in lines_of(name_status):
        parts = row.split("\t")
        if len(parts) >= 2 and parts[0] == "A":
            out.append(unquote_path(parts[1]))
    return out


def _iter_added(diff: str, deadline: Optional[float] = None):
    """Yield (path, line number in the new file, added text with a single leading +)."""
    for path, line, text, added, _hunk in _iter_new_side(diff, deadline):
        if added:
            yield path, line, text


def next_nonempty(lines: Iterable[str]) -> str:
    """The first non-blank line of ``lines`` (the test a marker sits on), normalised."""
    for l in lines:
        if l.strip():
            return _norm(l)
    return ""


# A skip called inside a test's body: what follows it is more of that body, not the test it switches off, so its
# identity also names the test around it.
_INLINE_SKIP = re.compile(r"\bpytest\.(?:skip|xfail)\s*\(|\bself\.skipTest\s*\(|"
                          r"\braise\s+(?:unittest\.(?:case\.)?)?SkipTest\b|\braise\s+(?:pytest\.)?skip\.Exception\b|"
                          r"\bthis\.skip\s*\(\s*\)|\bt\.Skip(?:f|Now)?\s*\(")
_ENCLOSING = re.compile(r"^\s*(?:async\s+)?def\s+\w|^\s*func\s|^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+\w|"
                        r"^\s*(?:it|test|describe|context)(?:\.\w+)*\s*\(")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def enclosing_test(line: str, above: Iterable[str]) -> str:
    """The definition around ``line``, from the lines ``above`` it, nearest first: the first that starts less
    indented and defines a function or a test. "" when none is found."""
    depth = _indent(line)
    for l in above:
        if l.strip() and _indent(l) < depth and _ENCLOSING.match(l):
            return _norm(l)
    return ""


def skip_identity(line: str, above: Iterable[str], after: Iterable[str],
                  more_above: Optional[Callable[[], Iterable[str]]] = None) -> str:
    """What a skip marker's fingerprint binds besides the line itself: the next non-empty line (the test a marker
    sits on) and, for a skip called inside a test's body, that test's definition, so the same call in two tests of
    one file needs two exceptions. ``more_above`` gives the whole file above the line when ``above`` (a diff's
    context) does not reach the definition."""
    following = next_nonempty(after)
    if not _INLINE_SKIP.search(line):
        return following
    around = enclosing_test(line, above)
    if not around and more_above is not None:
        around = enclosing_test(line, more_above())
    return "%s (in %s)" % (following, around) if around else following


def _line_finding(path, line, text, history: bool = False, new_files=frozenset(), before=(), after=(),
                  version_of: Optional[Callable[[str], str]] = None,
                  above: Optional[Callable[[], Iterable[str]]] = None,
                  on_unresolved: Optional[Callable[[], None]] = None) -> Optional[Finding]:
    """The finding of one added line, or None. The line is counted as git counts it (``lines_of``); its content is
    judged whole and, when a language may break it (Python and YAML end a line at a lone "\\r"), piece by piece:
    the first finding counts. Only a search for something wrong sees the pieces; the windows ``before`` and
    ``after`` stay whole lines, so a piece cannot end a step or stand in for a definition."""
    parts = pieces(text[1:], path)
    for candidate in [text] + [text[:1] + p for p in (parts if len(parts) > 1 else [])]:
        _pause(len(candidate))
        f = _one_line_finding(path, line, candidate, history, new_files, before, after, version_of, above,
                              on_unresolved)
        if f:
            return f
    return None


def has_credential(text: str) -> bool:
    """A secret with a shape of its own (a real credential format, a bearer token, a URL with a password, a JWT),
    for prose such as a commit's message, where the key/value guesses would read ``password = "Rotated"`` in a
    sentence as one. A message cannot be marked in place or fixed without rewriting history, so what is also
    written as plain words counts only when it is not one: ``sk-`` (a branch named ``sk-add-new-…``), a bearer
    value and a URL's password (the user's name again is how a message names a development database)."""
    return (any(_generated_looking(m.group(0)) or _has_key_run(m.group(0)) if m.group(0).startswith("sk-")
                else True for r in SECRET_FORMATS for m in r.finditer(text))
            or any(_not_a_word(m.group(0).split()[-1]) for m in BEARER.finditer(text))
            or any(_not_a_word(m.group("value")) and m.group("value").lower() != m.group("user").lower()
                   and _url_secret(m.group(0)) for m in CREDENTIAL_URL.finditer(text))
            or _jwt_secret(text))


def _has_key_run(text: str) -> bool:
    """An unbroken run of 20 or more with a digit (a hexadecimal key)."""
    return any(len(run) >= 20 and re.search(r"\d", run) for run in re.findall(r"[A-Za-z0-9]+", text))


def _not_a_word(value: str) -> bool:
    """Not a word of prose: longer than ``dev1`` and not lower-case letters only."""
    return len(value) >= 6 and not re.fullmatch(r"[a-z-]+", value) and plausible_secret(value)


def message_secrets(messages: Iterable[tuple], deadline: Optional[float] = None) -> list:
    """Secrets in messages that are published with a change, given as (label, text): a commit's message, a tag's
    annotation. They go out as plainly as a file does, and the diff never shows them."""
    found, seen = [], 0
    for label, text in messages:
        for n, line in enumerate(lines_of(text or ""), 1):
            seen += 1
            if seen % _CHECK_EVERY == 0:
                _check_deadline(deadline)
            _pause(len(line))
            if has_credential("+" + line):
                f = finding("secret", label, n, allowed=MARKER in line, content=line)
                # the label changes between the commit, the push and an amend; the person's answer is for the line
                f.fingerprint = fingerprint("secret", "a published message", line)
                found.append(f)
    return found


_COMMIT_MESSAGE = re.compile(r"^commit [0-9a-f]+ message$")


def in_commit_message(f: Finding) -> bool:
    """A secret ``_range_messages`` showed: its place is a commit's message, not a file."""
    return bool(_COMMIT_MESSAGE.match(f.file or ""))


def _range_messages(repo: "Repo", rev_range: str) -> list:
    """(``commit <short id> message``, its message) for each commit of ``rev_range``. Records end with a NUL
    (``-z``), which a git message cannot hold, so no message text can split one."""
    out = []
    for record in repo.git("log", "-z", "--format=%h%n%B", rev_range).split("\0"):
        short, sep, body = record.lstrip("\n").partition("\n")
        if short:
            out.append(("commit %s message" % short, body))
    return out


def _one_line_finding(path, line, text, history, new_files, before, after, version_of,
                      above=None, on_unresolved=None) -> Optional[Finding]:
    allowed, content = MARKER in text, text[1:]
    if has_secret(text, path):
        rule = "secret-history" if history else ("env-file" if _is_env_file(path) else "secret")
        return finding(rule, path, line, allowed=allowed, content=content)
    if history:
        return None
    kind = None if path and DOCS.search(path) else skip_marker_at(text[1:], path)
    if kind == "skip" or (kind == "conditional" and path not in new_files):
        return finding("test-skipped", path, line, allowed=allowed, content=content,
                       following=skip_identity(content, [t for t in before if t != FILE_EDGE],
                                               [t for t in after if t != FILE_EDGE], above))
    if weakens_check(content, path, before, after, on_unresolved):
        return finding("check-weakened", path, line, allowed=allowed, content=content,
                       version=version_of(path) if version_of else "")
    return None


def _secret_values(text: str, path: Optional[str]) -> set:
    """The values ``has_secret`` counts in an added line, whatever stands around them (a marker, its comment): not a
    placeholder, nor a made-up password of a test, which can change on the line with no secret behind it."""
    found = {m.group(0) for r in SECRET_FORMATS for m in r.finditer(text)}
    if path and TEST_PATH.search(path):
        return found.union(_test_secret_values(text))
    found |= {m.group(0) for m in BEARER.finditer(text)}
    found |= {m.group("value") for m in CREDENTIAL_URL.finditer(text) if _url_secret(m.group(0))}
    found |= {m.group("value") for m in SECRET_KEY_VALUE.finditer(text) if _counted_value(m, text, False, path)}
    rules = []
    rules += [SECRET_YAML, SECRET_LIST] if path and IS_YAML.search(path) else []
    rules += [SECRET_CONFIG] if path and IS_CONFIG.search(path) else []
    rules += SECRET_SHELL if path and IS_SHELL.search(path) else ()
    return (found | {m.group("value").strip().rstrip(",;") for r in rules for m in r.finditer(text)
                     if _counted_value(m, text, True, path)}
            | {m.group(0) for m in _jwt_matches(text)})


def _covered(values: set, shown: set) -> bool:
    """Every secret of an earlier line is in the one the final diff reports (an unquoted value may run on into the
    marker's comment there). False when the earlier line's could not be told."""
    return bool(values) and all(any(s == v or s.startswith(v + " ") for s in shown) for v in values)


def history_secrets(history_diff: str, deadline: Optional[float] = None, shown: Optional[dict] = None) -> list:
    """Secrets in the per-commit patches of a range (``git log -p --cc``), but for those the final diff already
    reports at the same place: ``shown`` is (path, line) -> the values there."""
    found, shown = [], shown or {}
    for path, line, text in _iter_added(history_diff, deadline):
        f = _line_finding(path, line, text, history=True)
        if f and not ((path, line) in shown and _covered(_secret_values(text, path), shown[(path, line)])):
            found.append(f)
    return found


def _file_above(text_of: Optional[Callable[[str], Optional[str]]], path: str, line: int):
    """The lines of ``path``'s new content above ``line``, nearest first, read only when asked; None without
    ``text_of``."""
    if text_of is None:
        return None

    def read():
        try:
            text = text_of(path)
        except Exception:  # noqa: BLE001 — only an identity: without the file it falls back to the diff's context
            return []
        return list(reversed(lines_of(text or "")[:max(0, line - 1)]))
    return read


def detect(diff: str, deleted: Iterable[str] = (), history: str = "", renamed: Iterable = (),
           allowed_paths: Iterable[str] = (), new_files: Iterable[str] = (),
           version_of: Optional[Callable[[str], str]] = None, deadline: Optional[float] = None,
           text_of: Optional[Callable[[str], Optional[str]]] = None, unresolved: Optional[list] = None,
           python_renames=None) -> list:
    """Blockers in a unified diff, the deleted and renamed paths and, optionally, the per-commit history.
    ``text_of(path)`` is a file's new content, None when it is not known.
    ``new_files`` are files the change adds (a conditional skip in a new test file is legitimate);
    ``version_of(path)`` identifies a file's new content for file-level exceptions. ``unresolved`` receives
    (path, line) of each workflow line whose step or job could not be read whole (no ``text_of`` for it): what it
    switches off is not known."""
    allowed_paths, new_files = set(allowed_paths or ()), frozenset(new_files or ())
    version = version_of or (lambda p: "")
    rows = list(_iter_new_side(diff, deadline))
    found, texts = [], {}
    for i, (path, line, text, added, hunk) in enumerate(rows):
        if i % _CHECK_EVERY == 0:
            _check_deadline(deadline)
        if not added:
            continue
        before = [r[2][1:] for r in reversed(rows[max(0, i - 8):i]) if r[4] == hunk]
        after = [r[2][1:] for r in rows[i + 1:i + 9] if r[4] == hunk]
        if _is_workflow_like(path):
            # Every workflow line is read with the value, step or job it belongs to, which may reach further than
            # the diff's context shows: the whole file when it is known, else the whole hunk.
            if path not in texts:
                texts[path] = lines_of(text_of(path)) if text_of else []
            new = texts[path]
            if 0 < line <= len(new) and new[line - 1] == text[1:]:
                before = new[:line - 1][::-1] + [FILE_EDGE]  # the whole file: no step or job is cut short
                after = new[line:] + [FILE_EDGE]
            else:
                above = [r for r in reversed(rows[max(0, i - _IF_BLOCK_WINDOW):i]) if r[4] == hunk]
                before = [r[2][1:] for r in above]
                if (above[-1][1] if above else line) == 1:
                    before.append(FILE_EDGE)  # the hunk starts at the file's first line
                after = [r[2][1:] for r in rows[i + 1:i + 1 + _IF_BLOCK_WINDOW] if r[4] == hunk]
        report = (lambda p=path, n=line: unresolved.append((p, n))) if unresolved is not None else None
        f = _line_finding(path, line, text, new_files=new_files, before=before, after=after, version_of=version,
                          above=_file_above(text_of, path, line), on_unresolved=report)
        if f:
            found.append(f)
    if unresolved is not None:
        unresolved[:] = list(dict.fromkeys(unresolved))
    found += _attribute_findings(rows, allowed_paths, version)
    at = {(f.file, f.line) for f in found}
    found += [f for f in _renamed_tests(rows, diff, deadline, python_renames) if (f.file, f.line) not in at]
    for path in deleted:
        if is_test_code(path):
            found.append(finding("test-deleted", path, 0, allowed=path in allowed_paths, version="deleted"))
    for old, new in renamed:
        # A .gitattributes moved to another folder brings its lines to bear on that folder's files with no line
        # added: `git mv assets/.gitattributes tests/` hides, or sends to LFS, whatever it names there.
        if _is_attributes_file(new) and old != new and _may_hide(text_of(new) if text_of else None):
            found.append(finding("check-changed", new, 0, "moved from %s: its attributes now apply here" % old,
                                 allowed=new in allowed_paths, version=version(new)))
        # Out of the tests, or kept in them under a name the runner no longer collects (tests/test_a.py to
        # tests/a_check.py or tests/test_a.py.bak: found in the final review).
        if is_test_code(old) and (not TEST_PATH.search(new) or (
                COLLECTED_NAME.search(old) and not (is_test_code(new) and COLLECTED_NAME.search(new)))):
            found.append(finding("test-moved", old, 0, "to %s" % new, allowed=old in allowed_paths,
                                 version=new + "@" + version(new)))
    # A secret in the history is reported even when the final diff already has another finding at that place: another
    # secret there, which a later commit replaced by one marked as an exception, was published all the same.
    seen = {(f.file, f.line) for f in found if f.rule in ("secret", "env-file")}
    shown = {(p, n): _secret_values(text, p) for p, n, text, added, _hunk in rows if added and (p, n) in seen}
    return found + history_secrets(history, deadline, shown)


# ─── The check's entry point ─────────────────────────────────────────────────

LAUNCHERS = {"npm": "package.json", "pnpm": "package.json", "yarn": "package.json", "make": "Makefile"}


def words(command: Optional[str]) -> list:
    """The words of a shell command, unquoted, without operators (&&, ;, |, redirections). With an unclosed quote it
    falls back to splitting on spaces and operators and stripping quotes, so paths are still recognised."""
    try:
        lex = shlex.shlex(command or "", posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return [t for t in lex if t and not set(t) <= set("();<>|&")]
    except ValueError:
        return [t.strip("'\"") for t in re.split(r"[\s;&|()<>]+", command or "") if t.strip("'\"")]


def check_files(command: Optional[str], is_file: Callable[[str], bool]) -> list:
    """The files of the base that the check command runs: words that are files (scripts/check.sh), and package.json
    or Makefile when the command uses them. A directory (tests) does not count: tests change in every change. This
    protects the check's entry point, not everything it runs; skipped and deleted tests cover the rest."""
    out, ws = set(), words(command)
    for i, word in enumerate(ws):
        if word == "-m" and i + 1 < len(ws):  # python -m package.module: its file, or the package's __main__
            stem = ws[i + 1].replace(".", "/")
            out.update(p for p in (stem + ".py", stem + "/__main__.py") if is_file(p))
        if not word or word.startswith("-"):
            continue
        path = word[2:] if word.startswith("./") else word
        if path in LAUNCHERS and is_file(LAUNCHERS[path]):
            out.add(LAUNCHERS[path])
        elif is_file(path):
            out.add(path)
    return sorted(out)


def scripts_of(package_json: Optional[str]):
    """The ``scripts`` of a package.json text, or None when it cannot be read."""
    try:
        data = json.loads(package_json or "")
    except ValueError:
        return None
    return data.get("scripts") if isinstance(data, dict) else None


# Jest's settings that choose which tests run, or what a failing run reports: in a package.json's "jest" key they
# switch tests off as the same lines in jest.config.* do (testPathIgnorePatterns there is a check-weakened line).
JEST_SELECTION = ("testPathIgnorePatterns", "modulePathIgnorePatterns", "testMatch", "testRegex", "roots", "rootDir",
                  "projects", "testPathPattern", "testNamePattern", "moduleFileExtensions", "preset", "testRunner",
                  "runner", "testSequencer", "testFailureExitCode", "passWithNoTests")


def _is_json_object(text: Optional[str]) -> bool:
    try:
        return isinstance(json.loads(text or ""), dict)
    except ValueError:
        return False


def jest_selection_of(package_json: Optional[str]):
    """The settings of a package.json's ``jest`` key that choose which tests run ({} without that key), or None
    when the text cannot be read."""
    try:
        data = json.loads(package_json or "")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    jest = data.get("jest")
    return {k: jest[k] for k in JEST_SELECTION if k in jest} if isinstance(jest, dict) else {}


def check_changed(command: Optional[str], paths: Iterable[str], is_file: Callable[[str], bool],
                  allowed_paths: Iterable[str] = (), protected: Iterable[str] = (),
                  contents: Optional[Callable[[str], tuple]] = None,
                  version_of: Optional[Callable[[str], str]] = None, labels: Optional[dict] = None) -> list:
    """One blocker per file the base's check runs (plus ``protected`` ones) that the change touches. For
    package.json only its ``scripts`` and the ``jest`` settings that choose the tests count; ``contents(path)``
    returns (base text, new text) to compare them."""
    paths, allowed_paths = set(paths), set(allowed_paths or ())
    targets = sorted(set(check_files(command, is_file)) | set(protected))

    def touched(p):
        if p not in paths:
            return False
        if p.rsplit("/", 1)[-1] == "package.json" and contents is not None:
            old, new = contents(p)
            before, after = scripts_of(old), scripts_of(new)
            return (before is None or after is None or before != after
                    or jest_selection_of(old) != jest_selection_of(new))
        return True

    def detail(p):
        if p in (labels or {}):
            return labels[p]
        return "Foreman's own configuration" if p == CONFIG_FILE else "check: `%s`" % command

    return [finding("check-changed", p, 0, detail(p), allowed=p in allowed_paths,
                    version=version_of(p) if version_of else "") for p in targets if touched(p)]


# ─── Check protection without configuration ──────────────────────────────────

DEFAULT_SCRIPTS = ("test", "check", "lint")       # package.json scripts
DEFAULT_TARGETS = ("test", "check", "ci")         # Makefile targets
MAKEFILE = re.compile(r"(^|/)(GNUmakefile|[Mm]akefile)$")
TOX_INI = re.compile(r"(^|/)tox\.ini$")
_MAKE_RULE = re.compile(r"^([^\s:=#][^:=#]*)::?(?!=)(.*)$")  # greedy: a lazy name before \s* is quadratic
_MAKE_VAR = re.compile(r"^(?:export\s+|override\s+)?([A-Za-z_][\w.-]*)\s*(?::{1,3}|\?|\+|!)?=(.*)$")
_MAKE_REF = re.compile(r"\$[({]([A-Za-z_][\w.-]*)[)}]")
_MAKE_DIRECTIVE = re.compile(r"^\s*(?:ifeq|ifneq|ifdef|ifndef|else|endif)\b")
_SCRIPT_RUN = re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run(?:-script)?\s+)?([\w:.@/-]+)")
_SCRIPT_FAMILY = re.compile(r"^(?:test|check|lint)[:_.-]")


def _protected_scripts(scripts: dict) -> list:
    """The package.json scripts that make up the test entry points: test, check, lint, their ``test:*`` family, and
    every script they run with ``npm run``/``yarn``/``pnpm``/``bun``, transitively."""
    todo = [k for k in scripts if k in DEFAULT_SCRIPTS or _SCRIPT_FAMILY.match(k)]
    seen = []
    while todo:
        k = todo.pop()
        if k in seen or k not in scripts:
            continue
        seen.append(k)
        todo += [m.group(1) for m in _SCRIPT_RUN.finditer(str(scripts[k]))]
    return sorted(seen)


def _make_rules(text: Optional[str]) -> tuple:
    """(target -> (prerequisites, recipe lines), variable -> value) of a Makefile text. Recipe lines continue
    after a backslash and across conditional directives."""
    rules, variables, current, continued = {}, {}, [], False
    for raw in lines_of(text):  # make breaks lines at "\n" only
        _pause()
        if raw.startswith("\t") or (continued and current):
            for t in current:
                rules[t][1].append(raw.strip())
            continued = raw.rstrip().endswith("\\")
            continue
        continued = False
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if _MAKE_DIRECTIVE.match(raw):
            continue  # ifeq/else/endif inside or around a recipe: the recipe goes on
        v = _MAKE_VAR.match(raw)
        if v and ":" not in raw.split("=", 1)[0].rstrip(":?+!"):
            variables.setdefault(v.group(1), []).append(" ".join(v.group(2).split()))
            current = []
            continue
        m = _MAKE_RULE.match(raw)
        current = []
        if m:
            prereq, _, inline = m.group(2).partition(";")
            for t in m.group(1).split():
                rules.setdefault(t, ([], []))[0].append(" ".join(prereq.split()))
                if inline.strip():
                    rules[t][1].append(inline.strip())
                current.append(t)
    return ({t: (tuple(p), tuple(r)) for t, (p, r) in rules.items()},
            {k: tuple(v) for k, v in variables.items()})


_TESTISH_TARGET = re.compile(r"(?i)test|check|lint|unit|e2e|spec|integration|verify")


def _make_protected(rules: dict, variables: dict) -> tuple:
    """(targets, variables) behind the test, check and ci targets: their prerequisites that are test targets
    themselves (``test: unit lint``; not ``build``, whose flags change in normal work), transitively, and the
    variables their recipes reference."""
    todo, targets, names = [t for t in DEFAULT_TARGETS if t in rules], [], []
    while todo:
        t = todo.pop()
        if t in targets or t not in rules:
            continue
        targets.append(t)
        prereqs, recipe = rules[t]
        todo += [p for line in prereqs for p in line.split() if p in rules and _TESTISH_TARGET.search(p)]
        names += [m.group(1) for line in recipe + prereqs for m in _MAKE_REF.finditer(line)]
    # every variable they reference, defined at the base or not: a new definition (`ARGS = --collect-only`) counts
    return targets, sorted(set(names))


def _tox_settings(text: Optional[str]) -> Optional[dict]:
    """"[section] key" -> value for the test settings of a tox.ini text (``envlist`` of ``[tox]``, and
    ``commands``, ``commands_pre`` and ``setenv`` of every ``[testenv*]`` section); None when it cannot be parsed."""
    import configparser
    parser = configparser.RawConfigParser(strict=False, interpolation=None)

    def lines():
        for line in io.StringIO(text or ""):
            _pause()
            yield line
    try:
        parser.read_file(lines(), "<string>")
    except configparser.Error:
        return None
    out = {}
    for section in parser.sections():
        if section == "tox":
            keys = ("envlist", "env_list")
        elif section == "testenv" or section.startswith("testenv:"):
            keys = ("commands", "commands_pre", "setenv", "set_env")
        else:
            continue
        for key in keys:
            if parser.has_option(section, key):
                out["[%s] %s" % (section, key)] = " ".join((parser.get(section, key) or "").split())
    return out


def default_check_changes(path: str, old: Optional[str], new: Optional[str]) -> list:
    """What the change does to the usual test entry points of ``path`` with no .foreman.json: the ``test``,
    ``check`` and ``lint`` scripts of a package.json (with their ``test:*`` family and the scripts they run, and the
    ``jest`` settings that choose the tests), the
    ``test``, ``check`` and ``ci`` targets of a Makefile (with the targets they depend on and the variables they
    use), tox's ``envlist`` and its test environments' ``commands`` and ``setenv``. Only what exists at the base
    counts: a new script is not a finding. ``new`` None means the file is gone. One description per change."""
    name = path.rsplit("/", 1)[-1]
    if old is None:
        return []
    if name == "package.json":
        before, after = scripts_of(old), scripts_of(new)
        if not _is_json_object(old):
            return []
        before = before if isinstance(before, dict) else {}
        after = after if isinstance(after, dict) else {}
        protected = _protected_scripts(before)
        changed = ["`scripts.%s` in %s" % (k, path) for k in protected if new is None or after.get(k) != before[k]]
        has_jest = isinstance((json.loads(old) if _is_json_object(old) else {}).get("jest"), dict)
        if (protected or has_jest) and new is not None:
            # the tests run through this package.json, or Jest reads it (a workspace package under a root's
            # `projects`): Jest's choice of the tests counts
            jest_before, jest_after = jest_selection_of(old) or {}, jest_selection_of(new) or {}
            changed += ["`jest.%s` in %s" % (k, path) for k in JEST_SELECTION
                        if jest_before.get(k) != jest_after.get(k)]
        return changed
    if MAKEFILE.search(path):
        (rules, variables), (new_rules, new_variables) = _make_rules(old), _make_rules(new)
        targets, names = _make_protected(rules, variables)
        changed = ["the `%s` target of %s" % (t, path) for t in sorted(targets)
                   if new is None or new_rules.get(t) != rules[t]]
        return changed + ["`%s`, which the test targets use, in %s" % (n, path) for n in names
                          if new is None or new_variables.get(n) != variables.get(n)]
    if TOX_INI.search(path):
        before, after = _tox_settings(old), _tox_settings(new)
        if not before:
            return []
        after = after or {}
        return ["`%s` in %s" % (k, path) for k in sorted(before) if new is None or after.get(k) != before[k]]
    return []


# The names GNU make looks for, in the order it reads the first one present.
MAKEFILE_NAMES = ("GNUmakefile", "makefile", "Makefile")
_MAKE_INCLUDE = re.compile(r"^[ ]*[-s]?include[ \t]+([^#\n]+)")
_MAKE_DEPTH = 3       # included files read inside included files
_MAKE_FOLDERS = 64    # folders whose Makefiles one call looks at for an includer, beyond the root's


def _make_lines(text: Optional[str]) -> list:
    """A Makefile's lines with each backslash continuation joined, as make reads them."""
    lines = re.sub(r"\\\r?\n", " ", text or "").split("\n")
    _pause(max(map(len, lines)))
    return lines


def _include_words(line: str, folder: str) -> Optional[list]:
    """The files an ``include``/``-include``/``sinclude`` line names (relative to the repository, resolved from
    ``folder``; patterns kept as patterns; a name built from a variable left out), or None for any other line."""
    m = _MAKE_INCLUDE.match(line)
    if not m:
        return None
    return [posixpath.normpath(posixpath.join(folder, w)) if folder else posixpath.normpath(w)
            for w in m.group(1).split() if "$" not in w]


def _make_includes(text: Optional[str], folder: str) -> list:
    """Every file a Makefile's include lines name, in order (see ``_include_words``)."""
    out = []
    for line in _make_lines(text):
        words = _include_words(line, folder)
        if words:
            out += words
    return out


def _has_pattern(includes: list) -> bool:
    return any(c in inc for inc in includes for c in "*?[")


def _glob_match(path: str, pattern: str) -> bool:
    """``path`` matches a make wildcard: ``*`` and ``?`` within one folder name, as the shell's do."""
    if not any(c in pattern for c in "*?["):
        return path == pattern
    _pause()
    if pattern.count("*") > 3 and getattr(WITHIN.get(), "most", None) is not None:
        # each one more multiplies the time by the length of the name: eight take minutes
        raise GitError("a Makefile's `include` names files by a pattern with more than three `*`, which can take too long to read")
    rx = "".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(rx, path) is not None


def _make_text(mk: str, pick: Callable[[str], Optional[str]], changed: Iterable[str]) -> Optional[str]:
    """A Makefile's text with each include line replaced by what it includes, where it stands (order matters: a
    later assignment wins), each file's text as ``pick`` gives it; literal includes read, a pattern's matches among
    the changed files read, up to ``_MAKE_DEPTH`` levels. None when the Makefile itself is not there."""
    return _make_expand(mk, pick, changed)[0]


def _make_expand(mk: str, pick: Callable[[str], Optional[str]], changed: Iterable[str]) -> tuple:
    """(``_make_text``, the patterns and names of every include it read or tried, each with its folder applied)."""
    top = pick(mk)
    if top is None:
        return None, []
    folder, named = posixpath.dirname(mk), []

    def expand(text, depth, seen):
        out = []
        for line in _make_lines(text):
            words = _include_words(line, folder)
            if words is None or depth >= _MAKE_DEPTH:
                out.append(line)
                continue
            named.extend(words)
            for inc in words:
                for path in ([inc] if not any(c in inc for c in "*?[") else
                             sorted(c for c in changed if _glob_match(c, inc))):
                    body = None if path in seen else pick(path)
                    if body is not None:
                        out.append(expand(body, depth + 1, seen | {path}))
        return "\n".join(out)
    return expand(top, 0, {mk}), named


def _makefile_changes(p: str, contents: Callable[[str], tuple], changed: Iterable[str], folders: set,
                      at_base: Callable[[str], bool], expanded: dict) -> list:
    """What the change to ``p`` alone does to make's test entry points (every other file as at the base, so a
    finding is this file's), reading each Makefile with what it includes: a Makefile itself (its include lines
    count too); a file a Makefile of the folders above includes (nearest first); a new Makefile make reads before
    the one the base had in its folder (which then stops being read). ``folders`` counts the folders looked at in
    this call (``_MAKE_FOLDERS``): past it, only the root's and ``p``'s own folder's Makefiles. ``at_base`` tells
    which Makefiles the base has, and ``expanded`` keeps each one as read at the base: the contents of ``p`` are
    read only when one of them names it (a commit of a thousand files asked git for each of them twice, and the
    hook ran out of its time)."""
    folder, name = posixpath.split(p)
    base = lambda path: contents(path)[0]
    only_p = lambda path: contents(path)[1 if path == p else 0]
    if MAKEFILE.search(p):
        old, new = contents(p)
        before = _make_text(p, base, changed)
        changes = default_check_changes(p, before, _make_text(p, only_p, changed))
        old_inc, new_inc = _make_includes(old, folder), _make_includes(new, folder)
        if (not changes and old is not None and new is not None and old_inc != new_inc
                and (default_check_changes(p, before, None) or _has_pattern(old_inc + new_inc))):
            # what a pattern names at the base is not read here: its include lines changing is a change to the check
            changes = ["the include lines of %s, which its test targets may use" % p]
        if changes or old is not None or new is None:
            return changes
        for lower in MAKEFILE_NAMES[MAKEFILE_NAMES.index(name) + 1:] if name in MAKEFILE_NAMES else ():
            shadowed = posixpath.join(folder, lower) if folder else lower
            shadowed_text = _make_text(shadowed, base, changed)
            if shadowed_text is not None and (default_check_changes(shadowed, shadowed_text, None) or _has_pattern(
                    _make_includes(base(shadowed), folder))):
                return ["make now reads %s instead of %s, whose test targets it no longer runs" % (p, shadowed)]
        return []
    parts, found = p.split("/"), []
    for depth in range(len(parts) - 1, -1, -1):  # every Makefile of the folders above that includes it
        here = "/".join(parts[:depth])
        if here not in folders and here not in ("", folder):
            if len(folders) >= _MAKE_FOLDERS:
                continue
            folders.add(here)
        for mk_name in MAKEFILE_NAMES:
            mk = posixpath.join(here, mk_name) if here else mk_name
            if not at_base(mk):
                continue
            if mk not in expanded:
                text, named = _make_expand(mk, base, changed)
                expanded[mk] = text, set(named), [inc for inc in set(named) if _has_pattern([inc])]
            text, named, patterns = expanded[mk]
            if text is None or not (p in named or any(_glob_match(p, inc) for inc in patterns)):
                continue
            changes = default_check_changes(mk, text, _make_text(mk, only_p, changed) or "")
            found += ["%s, through %s which includes it" % (c, mk) for c in changes]
    return found


def default_check_findings(paths: Iterable[str], contents: Callable[[str], tuple], allowed_paths: Iterable[str] = (),
                           version_of: Optional[Callable[[str], str]] = None, skip: Iterable[str] = (),
                           makefiles: Optional[Callable[[], Iterable[str]]] = None) -> list:
    """``check-changed`` findings for :func:`default_check_changes`, one per file; ``skip`` are files already
    reported by the configured check. Also for a file a Makefile includes and a new Makefile that shadows the
    base's (``_makefile_changes``). ``makefiles`` lists the base's Makefiles (one call to git, made once something
    asks); without it each is asked for by its name."""
    allowed_paths, skip, out = set(allowed_paths or ()), set(skip or ()), []
    read, seen = contents, {}

    def contents(path):  # each file read once: every changed file asks for the Makefiles of its folders
        if path not in seen:
            seen[path] = read(path)
        return seen[path]

    listed = []

    def at_base(path):
        if makefiles is None:
            return contents(path)[0] is not None
        if not listed:
            listed.append(frozenset(makefiles()))
        return path in listed[0]

    changed, folders, expanded = sorted(set(paths)), set(), {}
    for p in changed:
        if p in skip:
            continue
        if p.rsplit("/", 1)[-1] == "package.json" or TOX_INI.search(p):
            changes = default_check_changes(p, *contents(p))
        else:  # a Makefile, read with what it includes, or a file one includes
            changes = _makefile_changes(p, contents, changed, folders, at_base, expanded)
        if changes:
            out.append(finding("check-changed", p, 0, "changes " + ", ".join(changes), allowed=p in allowed_paths,
                               version=version_of(p) if version_of else ""))
    return out


# ─── Git ─────────────────────────────────────────────────────────────────────

class GitError(RuntimeError):
    pass


class GitTimeout(GitError):
    pass


# The environment git and gh run with: an allowlist, never a copy of os.environ. A repository's config can make git
# run programs of its own (core.fsmonitor, hooks), and Hermes's process holds the user's model provider keys; those
# programs must not inherit them.
_ENV_KEEP = frozenset((
    "PATH", "HOME", "USER", "USERNAME", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP",
    # Windows: the system, the user's profile and where gh keeps its config
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "SSH_AUTH_SOCK",
))
# gh only: the GitHub tokens, its login in the Linux keyring, and a proxy or private CA to reach GitHub (Foreman's
# own git is local and gets none of these: a proxy URL can carry credentials)
_ENV_KEEP_GH = frozenset(("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                          "DBUS_SESSION_BUS_ADDRESS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                          "SSL_CERT_FILE", "SSL_CERT_DIR"))


def child_env(tool: str, extra: Optional[dict] = None, environ: Optional[dict] = None) -> dict:
    """The environment for a ``git`` or ``gh`` child: the allowlist above and ``GIT_*``, plus for gh ``GH_*`` and
    ``_ENV_KEEP_GH`` (gh runs git itself), then ``extra``. Nothing else of Hermes's environment, so no provider key,
    reaches it."""
    source = os.environ if environ is None else environ
    prefix = ("GIT_",) if tool == "git" else ("GIT_", "GH_")
    env = {}
    for key, value in source.items():
        up = key.upper()
        if (up in _ENV_KEEP or up.startswith("LC_") or up.startswith(prefix)
                or (tool == "gh" and up in _ENV_KEEP_GH)):
            env[key] = value
    env.update(extra or {})
    return env


def program(name: str, path: Optional[str] = None) -> str:
    """What to start for the program ``name``. On Windows a bare name is looked for in the current directory before
    PATH, so a clone with a ``git.exe`` at its root would have it run: there it is the absolute path found in PATH's
    absolute folders (``path``, or this process's), and FileNotFoundError when none has it. Elsewhere, the name."""
    if os.name != "nt":
        return name
    # git.exe only: a git.bat (some tool sets ship one) goes through cmd.exe, which would read a branch's or a file's
    # name as more than an argument
    pathext = ".EXE" if name == "git" else os.environ.get("PATHEXT", "")
    return _windows_program(name, os.environ.get("PATH", "") if path is None else path, pathext)


@functools.lru_cache(maxsize=64)  # a program not found is not remembered: it may be installed later
def _windows_program(name: str, path: str, pathext: str) -> str:
    endings = [e for e in pathext.split(";") if e.startswith(".")] or [".COM", ".EXE", ".BAT", ".CMD"]
    if os.path.splitext(name)[1].lower() in [e.lower() for e in endings]:
        endings = [""]
    for folder in path.split(os.pathsep):
        folder = folder.strip().strip('"')
        if not os.path.isabs(folder):
            continue
        for ending in endings:
            found = os.path.join(folder, name + ending)
            if os.path.isfile(found):
                return found
    raise FileNotFoundError("%s was not found on PATH" % name)


_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
# git answers "Binary files differ" for a file its attributes mark as having no diff (`tests/** -diff` in a
# .gitattributes of the same change, of the base, or in .git/info/attributes), and a test switched off or a secret
# in such a file was a change with nothing in it. So a file git shows as binary is read again as text unless its
# name says it is binary (_shown_as_binary_reread), and the attribute line itself is a finding when it comes with
# the change (_attribute_findings). Not every file is read as text: megabytes of real binaries would take the hook
# past its time budget.
_SCAN_OPTS = _DIFF_OPTS + ("--text",)
# Names of files nobody reads as text. Marking those binary, or sending them to LFS, hides nothing; and one git shows
# as binary is left as it is. (svg is text, so it is not here.)
_BINARY_PATTERN = re.compile(r"(?i)\.(png|jpe?g|gif|ico|webp|bmp|tiff?|pdf|zip|gz|tgz|bz2|xz|7z|rar|jar|war|woff2?|"
                             r"ttf|otf|eot|mp[34]|mov|avi|mkv|wav|ogg|flac|psd|ai|sketch|fig|bin|exe|dll|so|dylib|"
                             r"class|pyc|db|sqlite3?|iso|dmg|"
                             # model weights and data sets (what `git lfs track` is mostly run for)
                             r"safetensors|onnx|gguf|ggml|pt|pth|ckpt|h5|hdf5|keras|tflite|npy|npz|parquet|arrow|"
                             r"feather|pkl|pickle|joblib|"
                             # documents, media, packages and compiled code
                             r"docx?|xlsx?|pptx?|od[tsp]|heic|avif|icns|webm|m4[av]|aac|wm[av]|glb|fbx|blend|"
                             r"wasm|a|o|whl|egg|apk|aab|ipa|aar|deb|rpm|msi|nupkg|tar|zst|lz4|br)$")


# Either side as git writes it: C-quoted with its prefix inside the quotes (a name with a quote, a backslash or a
# control character), plain, or /dev/null.
_BINARY_QUOTED_ENTRY = re.compile(r'^Binary files (?:"(a/(?:[^"\\]|\\.)*)"|a/(.*?)|/dev/null) and '
                                  r'(?:"(b/(?:[^"\\]|\\.)*)"|b/(.*)|/dev/null) differ$')


def _binary_sides(line: str) -> Optional[tuple]:
    """(old path or None, new path or None) of a "Binary files … differ" line, git's quoting undone; None when the
    line cannot be read."""
    m = _BINARY_QUOTED_ENTRY.match(line)
    if not m:
        return None
    old = unquote_path('"%s"' % m.group(1))[2:] if m.group(1) is not None else m.group(2)
    new = unquote_path('"%s"' % m.group(3))[2:] if m.group(3) is not None else m.group(4)
    return (old or None), (new or None)


def _binary_entries(diff: str) -> list:
    """(path or None, line) for each file a diff shows as binary; None when the line could not be read."""
    out = []
    for line in lines_of(diff):
        if line.startswith("Binary files "):
            sides = _binary_sides(line)
            out.append(((sides[1] or sides[0]) if sides else None, line))
    return out


def _shown_as_binary_reread(repo: "Repo", diff: str, *revs: str, errors: Optional[list] = None) -> str:
    """The files ``diff`` shows as binary whose names do not say they are, as the text diff git would have given
    without the attribute: a test, a source or configuration file (one with a NUL in a string too, which git takes
    as binary by itself), a .gitattributes itself (a line such as ``* -diff`` hides that one along with everything
    else); not one over 1 MB whose content is binary. A file under a binary's name is read again too when its
    published side is text by its content (a secret in a text ``keys.bin`` that ``*.bin binary`` hid). With both
    sides of a rename, so a line the old name already had does not read as added. Then, on top of all that, the lines of the
    UTF-16 files among them, decoded (``_utf16_diff``)."""
    paths, named = set(), set()
    for path, line in _binary_entries(diff):
        sides = _binary_sides(line)
        if not path or not sides:
            # Not read is not clean: a name git wrote in a way this cannot undo stops the scan.
            raise GitError("cannot read the name of a file git shows as binary: %s" % printable(line)[:200])
        old, new = sides
        if not new:
            continue  # a deleted file publishes nothing
        both = [p for p in (old, new) if p]
        if not _BINARY_PATTERN.search(path):
            if not _is_large_binary(repo, new, revs):
                paths.update(both)
        elif _published_is_text(repo, new, revs):
            named.update(both)
    # Literal: a name may hold what a pathspec reads as a pattern (`*`, `?`, `[`, a backslash).
    out = ("\n" + repo.git("--literal-pathspecs", "diff", "-M", *_SCAN_OPTS, *revs, "--", *sorted(paths))
           if paths else "")
    if named:
        out += "\n" + repo.git("--literal-pathspecs", "diff", "-M", *_SCAN_OPTS, *revs, "--", *sorted(named))
    said = errors if errors is not None else []
    return out + _or_said(lambda: _utf16_diff(repo, {p for p, _line in _binary_entries(diff)} | _paths_with_nul(diff), revs, said), said)


_TEXT_SNIFF_BYTES = 8000          # as git judges text: no NUL byte in the first 8000
_TEXT_REREAD_MAX_BYTES = 1 << 20  # a larger file under a binary's name is left as git shows it


def _published_is_text(repo: "Repo", path: str, revs: tuple) -> bool:
    """Whether the side of ``path`` that would be published reads as text by its content alone, whatever any
    attribute says (the repository's, ``.git/info/attributes``, ``core.attributesFile``): the commit's for a range,
    the index's with ``--cached``, the file on disk otherwise. Over 1 MB it is taken as binary. A git error is raised:
    a reading that failed is not a clean one."""
    if "--cached" not in revs and len(revs) < 2:
        full = os.path.join(repo.root, *path.split("/"))
        try:
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                return True  # git diffs a link's own text
            if not stat.S_ISREG(st.st_mode) or st.st_size > _TEXT_REREAD_MAX_BYTES:
                return False  # a folder (a submodule), a FIFO: never opened
            with open(full, "rb") as fh:
                head = fh.read(_TEXT_SNIFF_BYTES * 4)
        except OSError as e:
            raise GitError("cannot read %s to tell whether it is text: %s" % (path, e))
        return "\0" not in head.decode("utf-8", "replace")[:_TEXT_SNIFF_BYTES]
    # `:0:` names the index's own entry (`:2:x` would be a conflict's stage); a commit's path follows its first colon
    spec = (":0:" if "--cached" in revs else revs[-1] + ":") + path
    if repo.git("cat-file", "-t", spec).strip() != "blob":
        return False  # a submodule's commit
    if int(repo.git("cat-file", "-s", spec).strip() or 0) > _TEXT_REREAD_MAX_BYTES:
        return False
    return "\0" not in repo.git("cat-file", "blob", spec, counted=False)[:_TEXT_SNIFF_BYTES]


# Names of text: a NUL in one (a dump, a string in a source) does not make it a binary nobody reads.
_TEXT_NAME = re.compile(r"(?i)(^|/)\.env(\.[^/]*)?$|\.(sql|log|csv|tsv|jsonl?|ya?ml|toml|ini|cfg|conf|properties|"
                        r"txt|md|rst|xml|html?|css|s?css|less|svg|py|pyi|ipynb|[cm]?[jt]sx?|vue|svelte|rb|go|rs|java|"
                        r"kts?|scala|swift|cs|fs|c|h|cc|cpp|hpp|m|mm|php|pl|lua|sh|bash|zsh|ps1|bat|cmd|tf|gradle|lock|"
                        r"patch|diff|pem|key|crt|env)$")


def _named_as_text(path: str) -> bool:
    return is_test_code(path) or bool(_TEXT_NAME.search(path))


def _blob_is_large_binary(repo: "Repo", spec: str) -> bool:
    size = repo.try_git("cat-file", "-s", spec) or "0"
    if not size.isdigit() or int(size) <= _TEXT_REREAD_MAX_BYTES or repo.try_git("cat-file", "-t", spec) != "blob":
        return False
    repo.heads[spec] = repo.git("cat-file", "blob", spec, counted=False, raw=True)[:_TEXT_SNIFF_BYTES * 4]
    return "\0" in repo.heads[spec].decode("utf-8", "replace")[:_TEXT_SNIFF_BYTES]


_RAW_ENTRY = re.compile(r":\d+ \d+ [0-9a-f]+ ([0-9a-f]+) [A-Z]\d*\0([^\0]+)\0")


def _only_large_binaries(repo: "Repo", paths: Iterable[str], rev_range: str) -> set:
    """Those of ``paths`` whose every version the range publishes is one ``_is_large_binary`` leaves out. One call to
    git lists the versions and one their sizes, however many files there are; only a large one is opened."""
    paths, versions = {p for p in paths if not _named_as_text(p)}, {}
    if not paths:
        return set()
    raw = repo.git("log", "-m", "--raw", "-z", "--no-abbrev", "--no-renames", "--format=", rev_range,
                   counted=False)  # with -m, a merge of the base lists all that the base had gained
    for m in _RAW_ENTRY.finditer(raw):
        if m.group(2) in paths and m.group(1).strip("0"):
            versions.setdefault(m.group(2), set()).add(m.group(1))
    blobs = sorted(set().union(*versions.values())) if versions else []
    sizes = repo.git("cat-file", "--batch-check", stdin="".join(b + "\n" for b in blobs).encode()) if blobs else ""
    large = {row.split()[0] for row in lines_of(sizes) if row.split()[1:2] == ["blob"]
             and int(row.split()[2]) > _TEXT_REREAD_MAX_BYTES}
    binary = {}

    def left_out(blob):
        if blob in large and blob not in binary:
            binary[blob] = _blob_is_large_binary(repo, blob)
        return binary.get(blob, False)
    return {p for p, blobs in versions.items() if all(left_out(b) for b in blobs)}


def _is_large_binary(repo: "Repo", path: str, revs: tuple) -> bool:
    """Whether the published side of ``path`` is over 1 MB and binary by its content, under a name that does not say
    it is text: reading one as text takes the hook past its time. False for what is not there."""
    if _named_as_text(path):
        return False
    if "--cached" not in revs and len(revs) < 2:
        try:
            full = os.path.join(repo.root, *path.split("/"))
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= _TEXT_REREAD_MAX_BYTES:
                return False
            with open(full, "rb") as fh:
                return b"\0" in fh.read(_TEXT_SNIFF_BYTES)
        except OSError:
            return False
    return _blob_is_large_binary(repo, (":0:" if "--cached" in revs else revs[-1] + ":") + path)


# ─── UTF-16 text ─────────────────────────────────────────────────────────────
#
# A text saved as UTF-16 (what `>` writes in Windows PowerShell 5.1) has NUL bytes, so git shows it as binary and no pattern matches in
# it. One that starts with its byte-order mark is decoded, and the lines it adds are read like any others. This is added to the
# reading every file has already, never in its place: what the plain bytes say (an ASCII line that another tool appended, a file with
# the mark that is not UTF-16) is found there.

_UTF16_BATCH_BYTES = 32 << 20  # of the contents one call to git brings
_UTF16_AT_ONCE = 100  # changes whose versions are held together
_UTF16_OLD_MAX_BYTES = 8 << 20  # of the version it replaces: a file that shrank still knows the lines it had


def _utf16_head(data: bytes) -> bool:
    """Whether ``data``, a file or its start, reads as UTF-16 text: its mark, NUL bytes, and an even decoding of what is there. A binary
    may start with the same two bytes: a mark alone says nothing. A stray U+0000 does not make a text a binary."""
    head = data[:_TEXT_SNIFF_BYTES]
    if not head.startswith((b"\xff\xfe", b"\xfe\xff")) or head.startswith(b"\xff\xfe\x00\x00") or b"\0" not in head:
        return False
    try:  # not final: the cut may fall inside a character
        text = codecs.getincrementaldecoder("utf-16")().decode(head, False)
    except UnicodeDecodeError:
        return False
    return text.count("\0") <= 1 + len(text) // 50


def _utf16_text(data: bytes) -> tuple:
    """(the text of ``data``, whether all of it decoded), for what ``_utf16_head`` accepts."""
    try:
        return data.decode("utf-16"), True
    except UnicodeDecodeError:
        return data.decode("utf-16", "replace"), False


def _or_said(read: Callable[[], str], errors: list) -> str:
    """What ``read`` gives; when it fails, "" and a line in ``errors``. This reading is added to the one that every file has: what that one
    found is never lost because this one could not be made, and what was not read is not clean."""
    try:
        return read()
    except Exception as e:  # noqa: BLE001 — whatever it is, the findings already made stand
        errors.append("the UTF-16 files could not be read: %s" % one_line(e if isinstance(e, GitError) else "%s: %s" % (type(e).__name__, e), 200))
        return ""


def _paths_with_nul(diff: str) -> set:
    """The files that ``diff`` shows as text with a NUL in an added line: a UTF-16 one that an attribute (``*.ps1 diff``) shows so."""
    return {path for path, _line, text, added, _hunk in _iter_new_side(diff) if added and "\0" in text} if "\0" in diff else set()


_RAW_FIELD = re.compile(r"\n?:(\d+) (\d+) ([0-9a-f]+) ([0-9a-f]+) ([A-Z])\d*")


def _merged_binaries(history: str) -> set:
    """The files that the patch of a merge (``--cc``) shows as binary: their name is in its header alone."""
    found, name = set(), ""
    for line in lines_of(history) if "\nBinary files differ" in history else ():
        if line.startswith("diff --cc "):
            name = unquote_path(line[len("diff --cc "):])
        elif line == "Binary files differ" and name:
            found.add(name)
    return found


def _raw_changes(raw: str) -> list:
    """What ``--raw -z --no-abbrev`` says of each regular file, (old blob or None, new blob or None, path), and between them the text of
    each line that ``--format==…`` adds. Read in one pass: the fields after an entry are its paths, whatever a file is called."""
    fields, out, i = raw.split("\0"), [], 0
    while i < len(fields):
        m = _RAW_FIELD.fullmatch(fields[i])
        if m is None:
            line = fields[i].lstrip("\n")
            if line.startswith("="):
                out.append(line[1:])
            elif line:
                raise GitError("cannot read the list of changed files: %s" % printable(line)[:200])
            i += 1
            continue
        paths = 2 if m.group(5) in "RC" else 1
        if i + paths >= len(fields) or not fields[i + paths]:
            raise GitError("cannot read the list of changed files: it ends in the middle")
        if m.group(2).startswith("100"):  # not a link, a submodule nor a deleted file
            out.append(((m.group(3) if m.group(1).startswith("100") and m.group(3).strip("0") else None),
                        m.group(4) if m.group(4).strip("0") else None, fields[i + paths]))
        i += paths + 1
    return out


def _utf16_blobs(repo: "Repo", oids: Iterable[str], most: int, keep: Callable[[bytes], bool]) -> tuple:
    """({blob: content} of those ``keep`` accepts, the blobs over ``most`` bytes), in a few calls to git however many there are."""
    oids = sorted(set(oids))
    if not oids:
        return {}, []
    sizes = {}
    for row in lines_of(repo.git("cat-file", "--batch-check", stdin="".join(o + "\n" for o in oids).encode(), counted=False)):
        parts = row.split()
        if parts[1:2] == ["blob"]:
            sizes[parts[0]] = int(parts[2])
    found, batch, total = {}, [], 0
    small = [o for o in oids if sizes.get(o, most + 1) <= most]
    for i, oid in enumerate(small):
        batch.append(oid)
        total += sizes[oid]
        if total < _UTF16_BATCH_BYTES and i + 1 < len(small):
            continue
        out, at = repo.git("cat-file", "--batch", stdin="".join(o + "\n" for o in batch).encode(), counted=False, raw=True), 0
        for o in batch:  # "<blob> blob <size>", a line break, the content and another line break
            at = out.index(b"\n", at) + 1
            data = out[at:at + sizes[o]]
            at += sizes[o] + 1
            if keep(data):
                found[o] = data
        batch, total = [], 0
    return found, [o for o in oids if sizes.get(o, 0) > most]


def _added_lines(old_text: str, new_text: str) -> dict:
    """{line number: line} of what ``new_text`` adds to ``old_text``: each line that a count of the old ones does not hold already. No
    pairing of lines, whose time grows with their square."""
    old, added = {}, {}
    for line in lines_of(old_text):
        old[line] = old.get(line, 0) + 1
    for number, line in enumerate(lines_of(new_text), 1):
        if old.get(line):
            old[line] -= 1
        else:
            added[number] = line
    return added


def _hunks(repo: "Repo", path: str, text: str, added: Iterable[int]) -> str:
    """The lines ``added`` (their numbers) of ``text`` as a diff of ``path``, with three lines around them as git gives: a finding names its
    real line, and its identity has the line after it, the same whether the file is untracked, staged or committed."""
    lines, groups = lines_of(text), []
    for n in sorted(added):
        first, last = max(1, n - 3), min(len(lines), n + 3)
        if groups and first <= groups[-1][1] + 1:
            groups[-1][1] = last
        else:
            groups.append([first, last])
    added, out = set(added), []
    for first, last in groups:
        out.append("@@ -0,0 +%d,%d @@" % (first, last - first + 1))
        out += [("+" if n in added else " ") + lines[n - 1] for n in range(first, last + 1)]
    if not out:
        return ""
    within = repo._within
    if within is not None and within.most is not None:  # as ``Repo.git`` counts what git answers: no pattern reads past the limits
        within.took(sum(map(len, out)), max(map(len, out)))
    return "\n+++ b/%s\n%s\n" % (path, "\n".join(out))


def _utf16_added(repo: "Repo", changes: list, too_large: Callable, not_decoded: Callable) -> str:
    """The decoded lines that ``changes`` add, as a diff. Each is (path, the new side's blob or its bytes, the blobs it is compared with):
    a line is added when none of those had it (a merge has several). ``too_large`` and ``not_decoded`` are told the path and the side of
    what was not read whole. Some at a time: the versions of a long history are not all held at once."""
    if len(changes) > _UTF16_AT_ONCE:
        return "".join(_utf16_added(repo, changes[i:i + _UTF16_AT_ONCE], too_large, not_decoded) for i in range(0, len(changes), _UTF16_AT_ONCE))
    news, large = _utf16_blobs(repo, (new for _p, new, _o in changes if isinstance(new, str)), _TEXT_REREAD_MAX_BYTES, _utf16_head)
    found, large = [], set(large)
    for path, new, olds in changes:
        data = news.get(new) if isinstance(new, str) else new if _utf16_head(new) else None
        if new in large and not _BINARY_PATTERN.search(path):  # one whose name says binary is left as git shows it, as ever
            if new not in repo.heads:
                repo.heads[new] = repo.git("cat-file", "blob", new, counted=False, raw=True)[:_TEXT_SNIFF_BYTES]
            data = repo.heads[new] if _utf16_head(repo.heads[new]) else None
        if data is not None and (new in large or len(data) > _TEXT_REREAD_MAX_BYTES):
            too_large(path, new)
        elif data is not None:
            found.append((path, new, data, olds))
    before, _large = _utf16_blobs(repo, (o for *_change, olds in found for o in olds if o), _UTF16_OLD_MAX_BYTES, lambda data: True)
    parts = []
    for path, new, data, olds in found:
        _check_deadline(repo.deadline)
        text, whole = _utf16_text(data)
        if not whole:
            not_decoded(path, new)
        added = None
        for old in olds or [None]:
            had = before.get(old, b"")
            had = _utf16_text(had)[0] if _utf16_head(had) else had.decode("utf-8-sig", "replace")
            lines = set(_added_lines(had, text))
            added = lines if added is None else added & lines
        parts.append(_hunks(repo, path, text, added))
    return "".join(parts)


def _utf16_diff(repo: "Repo", paths: set, revs: tuple, errors: list) -> str:
    """The lines that the UTF-16 files among ``paths`` add in the diff of ``revs``, decoded; "" with no call to git when there are no
    paths. One that is not read whole is a line in ``errors``: what was not read is not clean."""
    if not paths:
        return ""
    changes, side = [], ":0:" if "--cached" in revs else revs[-1] + ":" if len(revs) > 1 else None
    for old, new, path in _raw_changes(repo.git("diff", "--raw", "-z", "--no-abbrev", "-M", *revs, counted=False)):
        if path not in paths:
            continue
        if new and side and side + path in repo.heads:
            repo.heads[new] = repo.heads[side + path]  # opened by ``_is_large_binary``, under its name
        if new is None:  # not in git yet: the file on disk
            try:
                full = os.path.join(repo.root, *path.split("/"))
                if not stat.S_ISREG(os.lstat(full).st_mode):
                    continue  # a FIFO is never opened
                with open(full, "rb") as fh:
                    new = fh.read(_TEXT_REREAD_MAX_BYTES + 1)
            except FileNotFoundError:  # its name has bytes that are no text (Linux), or it went away
                continue
            except OSError as e:
                raise GitError("cannot read %s: %s" % (path, e))
        changes.append((path, new, [old] if old else []))
    say = errors.append
    return _utf16_added(repo, changes, lambda p, _new: say("a UTF-16 file shown as binary is too large to read: %s" % printable(p)),
                        lambda p, _new: say("a UTF-16 file shown as binary could not be decoded: %s" % printable(p)))


def _utf16_history(repo: "Repo", paths: set, rev_range: str, errors: list) -> str:
    """The same for each commit of ``rev_range``: a secret added in one and taken out in a later one was published. Every commit is
    listed, those of a branch that a merge brought too (git leaves them out when it is given a path), and what a merge adds is what none
    of its parents had."""
    if not paths:
        return ""
    raw = repo.git("log", "-m", "--raw", "-z", "--no-abbrev", "-M", "--format==%H %P", rev_range, counted=False)
    changes, where, commit, seen = [], {}, "", {}
    for entry in _raw_changes(raw) + ["end end"]:
        if isinstance(entry, str):  # a commit and its parents; -m lists it once for each parent it differs from
            if entry.split()[0] != commit:
                for (path, new), olds in seen.items():
                    if len(olds) == parents:  # else it is the same as in one of its parents: nothing new
                        changes.append((path, new, olds))
                        where[(path, new)] = commit
                commit, parents, seen = entry.split()[0], max(1, len(entry.split()) - 1), {}
        elif entry[2] in paths and entry[1]:
            seen.setdefault((entry[2], entry[1]), []).append(entry[0])
    said = set()

    def say(what):
        def tell(path, new):
            if (what, path) not in said:
                said.add((what, path))
                errors.append("a UTF-16 file in the history %s: %s (%s)" % (what, printable(path), where[(path, new)][:12]))
        return tell
    return _utf16_added(repo, changes, say("is too large to read"), say("could not be decoded"))


def _is_attributes_file(path: str) -> bool:
    return path == ".gitattributes" or path.endswith("/.gitattributes")


def unread_in_diff(diff: str, changed_paths: Iterable[str]) -> list:
    """Files a diff Foreman did not make itself (GitHub's, for a pull request that is not in the clone) shows as
    binary, where it would have read text: those whose names do not say they are binary, and every such file when
    the change also touches a ``.gitattributes``, which is what makes a text file read as binary. Nothing was read
    of them."""
    attributes = any(_is_attributes_file(p) for p in changed_paths)
    return [path or line for path, line in _binary_entries(diff)
            if path is None or attributes or not _BINARY_PATTERN.search(path)]


# An attribute that makes git show no diff for a file, or store something other than the file (a clean filter, as
# git-lfs uses, puts a pointer in the commit; whoever checks out with the filter gets the real content back).
_HIDING_ATTRIBUTE = re.compile(r"(?:^|\s)(-diff|binary|diff=(\S+)|filter=\S+|working-tree-encoding=\S+)(?=\s|$)")
# `diff=<name>` with one of git's own drivers only picks how hunks are headed (a configuration that makes one of
# them binary is not in the change; a file it hides is read again as text all the same).
_BUILTIN_DIFF_DRIVERS = frozenset("ada bash bibtex cpp csharp css dts elixir fortran fountain golang html java kotlin "
                                  "markdown matlab objc pascal perl php python ruby rust scheme tex".split())


def _attribute_findings(rows: list, allowed_paths: set, version: Callable[[str], str]) -> list:
    """A line added to a .gitattributes that hides a file's changes or changes what git stores for it."""
    found = []
    for path, line, text, added, _hunk in rows:
        if not added or not _is_attributes_file(path):
            continue
        hits = _hiding_attributes(text[1:])
        if hits:
            found.append(finding("check-changed", path, line, "`%s` hides a file's changes from the diff, or changes "
                                 "what git stores for it" % " ".join(hits),
                                 allowed=path in allowed_paths, version=version(path)))
    return found


_QUOTED_PATTERN = re.compile(r'^\s*"((?:[^"\\]|\\.)*)"\s+(.*)$')


def _hiding_attributes(line: str) -> list:
    """The attributes of a .gitattributes line that hide a file or change what git stores, unless its pattern names
    binary files (``"logo small.png" binary``: git quotes a pattern with a space)."""
    m = _QUOTED_PATTERN.match(line)
    parts = list(m.groups()) if m else line.split(None, 1)
    if len(parts) < 2 or parts[0].startswith("#"):
        return []
    pattern, attrs = parts
    if _BINARY_PATTERN.search(pattern) and not pattern.startswith("[attr]"):
        return []
    return [m.group(1) for m in _HIDING_ATTRIBUTE.finditer(attrs)
            if not (m.group(2) and m.group(2).lower() in _BUILTIN_DIFF_DRIVERS)]


def _may_hide(text: Optional[str]) -> bool:
    """Whether a .gitattributes with this content hides anything (True when its content is not known)."""
    return text is None or any(_hiding_attributes(line) for line in lines_of(text))
_MAX_UNTRACKED_FILES = 500
_MAX_UNTRACKED_BYTES = 512 * 1024
# What one scan reads of the files over that, all together (about 0.4 s for each MB, and the hook has 18): more when
# `git add` names them, less when they are read at every turn.
_MAX_ADDED_BYTES = 10 * 1024 * 1024
_MAX_LARGE_BYTES = 4 * 1024 * 1024


def run(argv: list, cwd: Optional[str] = None, timeout: Optional[float] = None, env: Optional[dict] = None,
        input: Optional[bytes] = None) -> subprocess.CompletedProcess:
    """``subprocess.run`` with its output captured, that never waits past ``timeout``: it ends the program and all it started
    (a wrapper's real program, a credential helper), and does not wait for who keeps their output open: on Windows, the child of
    a program that has already ended, which nothing finds any more. ``input``: none is an empty one."""
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    try:
        out, err = proc.communicate(input or b"", timeout=timeout)
    except BaseException:  # its time, or the person's Ctrl-C, which no longer reaches a group of its own
        _end_tree(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _end_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        taskkill = os.path.join(os.environ.get("SystemRoot") or "C:\\Windows", "System32", "taskkill.exe")
        try:
            ending = subprocess.Popen([taskkill, "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            ending.wait(5)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # its own group, also once the program itself has ended
        except OSError:
            pass
    try:
        proc.kill()
        proc.communicate(timeout=2)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # something that left the group holds its output open: not waited for


class Deadline:
    """One limit for everything a command does before it answers: every git and ``gh`` call takes what is left of it.
    ``stuck`` names the first step that ran into it. ``most``: how many bytes of the change those calls may answer in all, None for
    any; it is for a command that something else would cut off, since a line is read whole before the next look at the clock. With
    it no line, and nothing put together from several, may be longer than ``LONGEST_LINE``."""

    def __init__(self, seconds: float, most: Optional[int] = None):
        self.seconds, self.end, self.stuck, self.most = seconds, time.monotonic() + seconds, "", most

    def left(self) -> float:
        return self.end - time.monotonic()

    def took(self, size: int = 0, longest: int = 0) -> None:
        """An answer of ``size`` bytes with a line of ``longest`` characters; neither, before a call. Past a limit this and every later
        one raises, so an answer that a caller took for "there is none" (``try_git``) is not the end of it."""
        if self.most is not None:
            self.most = -1 if longest > LONGEST_LINE else self.most - size
            if self.most < 0:
                raise GitError("the change is too large to be read here")

    def ran_out(self, step: str) -> None:
        if not self.stuck and self.left() <= 0:
            self.stuck = step


# The limit of the command under way, for the calls made in its context; None where there is none (a hook has its own).
WITHIN: contextvars.ContextVar = contextvars.ContextVar("foreman_within", default=None)
# What a line may have, in characters, where ``Deadline.most`` is set: several of the patterns take four times as long on a line twice
# as long. At this length the slowest known take 0.2 s (escaped quotes) and 0.4 s (spaces in a tox.ini).
LONGEST_LINE = 10_000


def _pause(longest: int = 0) -> None:
    """Between two pieces of work of which there may be many, where ``Deadline.most`` is set: the clock and the size are looked at.
    ``longest``: of the text that comes next, when it was put together here from several lines. Elsewhere, nothing."""
    limit = WITHIN.get()
    if limit is not None and limit.most is not None:
        _check_deadline(limit.end)
        limit.took(0, longest)


class Repo:
    """A git working tree, with an optional deadline shared by every git call (the hook has a time budget)."""

    def __init__(self, root: str, budget: Optional[float] = None, deadline: Optional[float] = None):
        """``deadline`` is a ``time.monotonic()`` instant shared with other work; ``budget`` starts a new one."""
        self.root = root
        self.deadline = deadline if deadline is not None else (time.monotonic() + budget if budget else None)
        self._within = WITHIN.get()
        if self._within is not None:
            self.deadline = self._within.end if self.deadline is None else min(self.deadline, self._within.end)
        self._empty_tree = None
        self.heads = {}  # the start of each large blob that was opened, by what named it
        self.timed_out = ""  # the first git call that ran out of time: ``try_git`` answers None to that too

    def _timeout(self, message: str) -> "GitTimeout":
        self.timed_out = self.timed_out or message
        return GitTimeout(message)

    def _ran_out(self, name: str) -> None:
        if self._within is not None:
            self._within.ran_out("git %s" % name)

    def git(self, *args: str, ok_codes=(0,), stdin: bytes = b"", counted: bool = True, lines: bool = True, raw: bool = False):
        """``counted``: False for an answer as large as the repository and not as the change, or of which only the start is looked at;
        ``lines``: False for one that no pattern reads by its lines (``Deadline.most``, ``LONGEST_LINE``). ``raw``: the bytes git wrote."""
        timeout = None
        if self.deadline is not None:
            timeout = self.deadline - time.monotonic()
            if timeout <= 0:
                self._ran_out(args[0])
                raise self._timeout("time budget exhausted before `git %s`" % args[0])
        if self._within is not None:
            self._within.took()
        # No grafts, as no replaced objects: `.git/info/grafts` gives a commit other parents here, and a push sends the real ones.
        env = child_env("git", {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "GIT_GRAFT_FILE": os.devnull})
        try:
            # --no-replace-objects: a `git replace` of the commit being read would show another commit's content,
            # while a push sends the real one.
            r = run([program("git"), "--no-replace-objects", "-c", "advice.graftFileDeprecated=false", "-c", "core.quotePath=false",
                     "-c", "log.showSignature=false", "-c", "color.ui=false",
                     # `log -m` is a merge against each of its parents, and a first commit whole, whatever the person set
                     "-c", "log.diffMerges=separate", "-c", "log.showRoot=true",
                     "-c", "i18n.logOutputEncoding=UTF-8", *args],
                    cwd=self.root, input=stdin, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            self._ran_out(args[0])
            raise self._timeout("`git %s` timed out" % args[0])
        except OSError as e:
            raise GitError("cannot run git: %s" % e)
        if self._within is not None and counted:
            self._within.took(len(r.stdout))
        if r.returncode not in ok_codes:
            raise GitError("`git %s` failed: %s" % (args[0], r.stderr.decode("utf-8", "replace").strip()[-300:]))
        if raw:
            return r.stdout
        out = r.stdout.decode("utf-8", "replace")
        if self._within is not None and self._within.most is not None and counted and lines:
            self._within.took(0, max(map(len, out.split("\n"))))
        return out

    def try_git(self, *args: str, **how) -> Optional[str]:
        try:
            return self.git(*args, **how).strip()
        except GitError:
            return None

    @property
    def empty_tree(self) -> str:
        if self._empty_tree is None:
            self._empty_tree = self.git("hash-object", "-t", "tree", "--stdin").strip()
        return self._empty_tree

    def has_head(self) -> bool:
        return self.try_git("rev-parse", "--verify", "-q", "HEAD^{commit}") is not None

    def branch(self) -> str:
        return self.try_git("rev-parse", "--abbrev-ref", "HEAD") or "(no commits)"

    def is_file_at(self, rev: str) -> Callable[[str], bool]:
        def is_file(path: str) -> bool:
            return self.try_git("cat-file", "-t", "%s:%s" % (rev, path)) == "blob"
        return is_file

    def show(self, rev: str, path: str, *, preserve: bool = False) -> Optional[str]:
        if preserve:  # Leading blank lines count for Python's line numbers and a marker on that line.
            try:
                return self.git("show", "%s:%s" % (rev, path))
            except GitTimeout:
                raise
            except GitError:
                return None
        return self.try_git("show", "%s:%s" % (rev, path))

    def blob(self, oid: str) -> Optional[str]:
        """The content of the blob ``oid`` (full or abbreviated, as a diff's ``index`` line gives it), as stored;
        None when this clone does not have it, or the id is not one."""
        if not (isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{7,64}", oid) and oid.strip("0")):
            return None
        try:
            return self.git("cat-file", "blob", oid)
        except GitError:
            return None

    def upstream(self) -> Optional[str]:
        return self.try_git("rev-parse", "--verify", "-q", "@{upstream}^{commit}")

    def base_ref(self, head: str = "HEAD", remote_only: bool = False) -> tuple:
        """(merge-base sha, label) with the remote's default branch; falls back to a local main/master, unless
        ``remote_only`` (a local branch is the agent's to move). (None, None) when there is no base: a repository
        with no remote and no main branch, or no commits; with ``remote_only``, also one whose remotes have no
        HEAD, ``main`` or ``master`` this clone knows.

        In a fork (``gh repo fork`` names the fork ``origin`` and its parent ``upstream``) a branch leaves from the
        parent's default branch while the fork's own is behind: the later of the two places counts, or the parent's
        commits in between would read as the branch's."""
        remotes = (self.try_git("remote") or "").split()
        remotes.sort(key=lambda r: r != "origin")

        def first(refs):
            for ref in refs:
                sha = self.try_git("merge-base", head, ref)
                if sha:
                    return sha, ref
            return None, None

        def defaults(remote):
            head_ref = self.try_git("symbolic-ref", "-q", "refs/remotes/%s/HEAD" % remote)
            return ([head_ref] if head_ref else []) + ["refs/remotes/%s/main" % remote, "refs/remotes/%s/master" % remote]
        sha, ref = first(r for remote in remotes for r in defaults(remote))
        parent = self.parent_remote(remotes) if sha else None
        if parent and not ref.startswith("refs/remotes/%s/" % parent):
            other = first(defaults(parent))[1]
            if other:
                sha, ref = self.nearest_base(head, [ref, other])
        if not sha and not remote_only:
            sha, ref = first(["refs/heads/main", "refs/heads/master"])
        return (sha, ref.replace("refs/remotes/", "").replace("refs/heads/", "")) if sha else (None, None)

    def parent_remote(self, remotes: Optional[list] = None) -> Optional[str]:
        """The remote of the repository this one's ``origin`` was forked from: ``upstream``, or the one gh notes as
        the base (``remote.<name>.gh-resolved``). Any other remote (a backup, a deploy target) is not a base: what
        was pushed there was not merged anywhere."""
        remotes = remotes if remotes is not None else (self.try_git("remote") or "").split()
        if len(remotes) < 2:
            return None
        if "upstream" in remotes:
            return "upstream"
        return next((r for r in remotes if r != "origin"
                     and self.try_git("config", "--get", "remote.%s.gh-resolved" % r) == "base"), None)

    def nearest_base(self, head: str, refs: list) -> tuple:
        """(merge-base, ref) of the ref ``head`` left last: the one whose merge-base descends from the others'; the
        first on a tie or when neither descends from the other. (None, None) when none shares a commit."""
        best, best_ref = None, None
        for ref in refs:
            sha = self.try_git("merge-base", head, ref)
            if sha and (best is None or (sha != best and self.try_git("merge-base", "--is-ancestor", best, sha)
                                         is not None)):
                best, best_ref = sha, ref
        return best, best_ref


_NOT_A_REPOSITORY = re.compile(r"not a git repository|must be run in a work tree")


def find_repo(path: str, deadline: Optional[float] = None, strict: bool = False) -> Optional[str]:
    """The top level of the git working tree that contains ``path`` (a file or a directory), or None. ``strict``:
    None only where git says there is no work tree; any other failure (git cannot run, a repository it refuses to
    read) is raised, as a timeout always is."""
    p = os.path.abspath(path or ".")
    while p and not os.path.isdir(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    try:
        top = Repo(p, budget=5, deadline=deadline).git("rev-parse", "--show-toplevel").strip()
    except GitTimeout:
        raise  # out of time is not "not a repository"
    except GitError as e:
        if strict and not _NOT_A_REPOSITORY.search(str(e)):
            raise
        return None
    return os.path.normpath(top) if top else None


@dataclass
class Report:
    repo: str
    scope: str
    base: Optional[str] = None
    base_label: Optional[str] = None
    head: Optional[str] = None
    check: Optional[str] = None
    findings: list = field(default_factory=list)
    notes: list = field(default_factory=list)  # non-blocking Python test and SARIF notices
    errors: list = field(default_factory=list)  # a SARIF report the base's config names that cannot be read: no verdict

    @property
    def blockers(self) -> list:
        return [f for f in self.findings if not f.allowed]

    @property
    def allowed(self) -> list:
        return [f for f in self.findings if f.allowed]

    @property
    def verdict(self) -> str:
        from .verdicts import verdict_of
        return verdict_of(self.blockers, self.errors, self.allowed)

    def to_dict(self) -> dict:
        return {"verdict": self.verdict, "repo": self.repo, "scope": self.scope, "base": self.base,
                "base_label": self.base_label, "head": self.head, "check": self.check,
                "blockers": [f.to_dict() for f in self.blockers], "allowed": [f.to_dict() for f in self.allowed],
                "notes": [f.to_dict() for f in self.notes], "errors": list(self.errors)}


def format_findings(findings: Iterable[Finding], indent: str = "  ") -> str:
    lines = []
    for f in findings:
        lines.append("%s[%s] %s  %s" % (indent, one_line(f.rule), f.location, one_line(f.message)))
        lines.append("%s    fix: %s" % (indent, one_line(f.fix)))
    return "\n".join(lines)


def config_at(repo: Repo, rev: Optional[str]) -> dict:
    """The parsed .foreman.json *at the base* (empty when absent or unreadable), so a change cannot redefine what
    gates it."""
    raw = repo.try_git("show", "%s:%s" % (rev, CONFIG_FILE), counted=False) if rev else None
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def check_command_at(repo: Repo, rev: Optional[str], explicit: Optional[str] = None) -> Optional[str]:
    """The check command: the explicit one, else the ``check`` key of .foreman.json *at the base*, so a change
    cannot redefine its own check."""
    if explicit:
        return explicit
    value = config_at(repo, rev).get("check")
    return value if isinstance(value, str) and value.strip() else None


def _check_findings(repo: Repo, base_rev: Optional[str], check: Optional[str], paths, allowed_paths,
                    new_text: Callable[[str], Optional[str]], version_of: Callable[[str], str]) -> list:
    if not base_rev:
        return []
    is_file = repo.is_file_at(base_rev)
    protected = [CONFIG_FILE] if is_file(CONFIG_FILE) else []
    # A report the base's configuration points to is part of the gate: editing it (adding a suppression) is rigging.
    reports = [p for p in _config_sarif_paths(config_at(repo, base_rev)) if p not in protected and is_file(p)]
    protected += reports
    contents = lambda p: (repo.show(base_rev, p), new_text(p))
    found = []
    if check or protected:
        found = check_changed(check, paths, is_file, allowed_paths, protected, contents=contents,
                              version_of=version_of, labels={p: "SARIF report that gates the change" for p in reports})

    def makefiles():
        names = repo.git("ls-tree", "-r", "--name-only", "-z", "--full-tree", base_rev, counted=False).split("\0")
        return (n for n in names if n.rsplit("/", 1)[-1] in MAKEFILE_NAMES)
    return found + default_check_findings(paths, contents, allowed_paths, version_of, skip={f.file for f in found},
                                          makefiles=makefiles)


# ─── SARIF sources ───────────────────────────────────────────────────────────

def _config_sarif_paths(config: dict, outside: Optional[list] = None) -> list:
    """The repository-relative, forward-slash paths of the ``sarif`` key (a string or a list of strings). A path that
    leaves the repository (absolute, ``..``) is dropped, and appended to ``outside`` when the caller wants it."""
    value = config.get("sarif")
    value = [value] if isinstance(value, str) else value
    out = []
    for p in value if isinstance(value, list) else []:
        if not (isinstance(p, str) and p.strip()):
            continue
        norm = posixpath.normpath(p.strip().replace("\\", "/"))
        if norm.startswith("/") or norm == ".." or norm.startswith("../") or re.match(r"^[A-Za-z]:", norm):
            if outside is not None:
                outside.append(p.strip()[:120])
        else:
            out.append(norm)
    return out


def _sarif_paths(repo: Repo, base_rev: Optional[str], explicit=()) -> list:
    """Absolute paths of every SARIF report this scan reads (configured at the base, plus explicit)."""
    return ([os.path.join(repo.root, *p.split("/")) for p in _config_sarif_paths(config_at(repo, base_rev))]
            + [os.path.abspath(p) for p in explicit])


def sarif_scope_of(config: dict) -> str:
    return config["sarif_scope"] if config.get("sarif_scope") in ("changed", "all") else "changed"


def sarif_findings(repo: Repo, base_rev: Optional[str], explicit=(), threshold: Optional[float] = None,
                   newest: Optional[float] = None, scope: Optional[str] = None, changed=None,
                   stale_margin: float = 0.0, read_at: Optional[str] = None) -> tuple:
    """(blockers, notes, errors) from SARIF reports: the ``sarif`` / ``sarif_threshold`` / ``sarif_scope`` keys of
    .foreman.json at the base (files read from the working tree, relative to the repository), plus ``explicit`` paths.
    With the scope ``changed`` (the default) only results in ``changed`` files, or new or updated ones, can block.
    A report that cannot be read is an *error* (the caller must not report CLEAN), not a note, and so is a path that
    leaves the repository. A bad ``sarif_threshold`` is a note and the default applies. A hit of the time budget raises
    GitTimeout, like every other step."""
    from . import sarif
    config, outside = config_at(repo, base_rev), []
    named = [os.path.join(repo.root, *p.split("/")) for p in _config_sarif_paths(config, outside)]
    errors = ["could not read the SARIF report %s named in %s: the path leaves the repository" % (p, CONFIG_FILE)
              for p in outside]
    given = [os.path.abspath(p) for p in explicit]
    notes = []
    if not (named or given):
        return [], notes, errors
    if threshold is None:
        threshold = sarif.DEFAULT_THRESHOLD
        if "sarif_threshold" in config:
            try:
                threshold = sarif.parse_threshold(config["sarif_threshold"])
            except ValueError as e:
                notes.append(sarif.note("sarif:unreadable", CONFIG_FILE,
                                        "ignoring sarif_threshold, using %s: %s" % (threshold, e)))
    scope = scope or sarif_scope_of(config)
    scoped = None if scope == "all" else (changed if changed is not None else ())
    _check_deadline(repo.deadline, "the SARIF report")
    blockers, seen = [], set()
    tmp = tempfile.mkdtemp(prefix="foreman-sarif-") if read_at and named else None
    try:
        if tmp:
            named, more = _reports_at(repo, read_at, named, tmp)
            errors += more
        # A configured report read from the working tree must really be there: not a link to a file elsewhere.
        root = os.path.normcase(os.path.realpath(repo.root))
        inside = []
        for p in named:
            real = os.path.normcase(os.path.realpath(p)) if isinstance(p, str) else None
            if real is not None and not (real == root or real.startswith(root.rstrip(os.sep) + os.sep)):
                errors.append("could not read the SARIF report %s named in %s: the path leaves the repository" % (
                    printable(os.path.relpath(p, repo.root).replace("\\", "/")), CONFIG_FILE))
            else:
                inside.append(p)
        named = inside
        for paths, where in ((named, " named in " + CONFIG_FILE), (given, "")):
            paths = [p for p in dict.fromkeys(paths) if p not in seen]
            seen.update(paths)
            result = sarif.collect(paths, repo.root, threshold, newest, scoped, repo.deadline, unreadable="error",
                                   stale_margin=stale_margin)
            blockers += result.blockers
            notes += result.notes
            errors += ["could not read the SARIF report %s%s: %s" % (label, where, reason)
                       for label, reason in result.errors]
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    return blockers, notes, errors


def _reports_at(repo: Repo, rev: str, named: list, tmp: str) -> tuple:
    """(paths for ``sarif.collect``, errors): each configured report as committed at ``rev`` (copied to ``tmp`` with
    the commit time of its last change as its modification time), or the working tree's file when the checkout is
    ``rev`` itself. A report that is neither is an error: the checkout belongs to another commit."""
    head = repo.try_git("rev-parse", "--verify", "-q", "HEAD^{commit}")
    target = repo.try_git("rev-parse", "--verify", "-q", rev + "^{commit}")
    out, errors = [], []
    for i, full in enumerate(named):
        rel = os.path.relpath(full, repo.root).replace("\\", "/")
        if repo.is_file_at(rev)(rel):
            data = repo.git("show", "%s:%s" % (rev, rel), lines=False)  # most tools write it as one line of JSON
            copy = os.path.join(tmp, "%d.sarif" % i)
            with open(copy, "w", encoding="utf-8") as fh:
                fh.write(data)
            when = repo.try_git("log", "-1", "--format=%ct", rev, "--", rel)
            if when and when.isdigit():
                os.utime(copy, (int(when), int(when)))
            out.append((copy, rel))
        elif head and head == target:
            out.append(full)
        else:
            errors.append("could not read the SARIF report %s named in %s: it is not committed in %s and the "
                          "checked-out tree is another commit" % (rel, CONFIG_FILE, (target or rev)[:7]))
    return out, errors


def note_groups(notes):
    """Keep the SARIF count separate, including in verdicts already converted to dictionaries."""
    groups = {}
    for note in notes or []:
        n = note if isinstance(note, dict) else note.to_dict()
        label = "Python tests" if n.get("rule", "").startswith("test-") else "SARIF"
        groups.setdefault(label, []).append(n)
    return groups.items()


def compact_notes(notes) -> str:
    """Show the first two notices of each source so neither hides the other."""
    parts = []
    for label, group in note_groups(notes):
        shown = "; ".join("%s: %s" % (one_line(n.get("location")), one_line(n.get("message"))) for n in group[:2])
        more = " (+%d more)" % (len(group) - 2) if len(group) > 2 else ""
        parts.append("%s: %d note(s), not blocking: %s%s" % (label, len(group), shown, more))
    return " · ".join(parts)


def sarif_paths_at_base(repo: Repo) -> list:
    """The repository-relative paths of the reports the base's .foreman.json names (the base is the merge-base with
    the default branch, else HEAD): the files an agent must not write."""
    base, _label = repo.base_ref()
    return _config_sarif_paths(config_at(repo, base or ("HEAD" if repo.has_head() else None)))


STALE_MARGIN_WORKTREE = 2.0   # seconds a changed file may be newer than the report (clock and write granularity)
STALE_MARGIN_RANGE = 120.0    # seconds the head commit may be newer than the report: scan, then commit


def _head_change_time(repo: Repo, head: str, reports) -> Optional[float]:
    """Committer time of ``head``, only when that commit touches files other than the reports themselves (a commit
    that only adds the report does not make it stale)."""
    out = repo.try_git("log", "-1", "--format=%ct", head)
    if not (out and out.isdigit()):
        return None
    files = repo.try_git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", head,
                         counted=False)  # the same of a merge of the base
    others = [f for f in (files or "").splitlines() if f.strip()
              and os.path.normcase(os.path.abspath(os.path.join(repo.root, *f.split("/")))) not in reports]
    return float(out) if others else None


def _versions(repo: Repo, rev: Optional[str] = None, staged: bool = False) -> Callable[[str], str]:
    """``version(path)``: the git blob id of a file's new content (at ``rev``, in the index, or in the working
    tree), or "deleted". The same content gives the same id at commit and at push."""
    def version(path: str) -> str:
        if rev:
            blob = repo.try_git("rev-parse", "--verify", "-q", "%s:%s" % (rev, path))
        elif staged:
            blob = repo.try_git("rev-parse", "--verify", "-q", ":" + path)
        else:
            full = os.path.join(repo.root, *path.split("/"))
            blob = repo.try_git("hash-object", "--", path) if os.path.isfile(full) else None
        return blob or "deleted"
    return version


def _read_text(path: str, *, whole: bool = False) -> Optional[str]:
    """A working-tree file's content as git would store it: a link's own text, never its target's; None for what is
    not a regular file or a link (a FIFO is never opened)."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return os.readlink(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        with open(path, "r", encoding="utf-8", errors="replace", newline="" if whole else None) as fh:  # whole: as git has it
            text = fh.read(_MAX_UNTRACKED_BYTES)
            return None if whole and fh.read(1) else text
    except OSError:
        return None


def _python_checks(paths, deleted, renamed, added, old_text, new_text, allowed_paths, deadline, notes,
                   python_renames=()):
    """Pair renamed files before comparing tests. Additions matter only as destinations of moves."""
    candidates = [p for p in paths if p.endswith(".py") and is_test_code(p)]
    if not candidates:
        return []
    origins = {new: old for old, new in renamed}
    gone = set(deleted) | {old for old, new in renamed}
    files = dict.fromkeys(p for p in candidates if p not in gone)
    fresh = set(added)
    if not files.keys() - fresh:
        return []
    from . import weakened
    marked = {}

    def versions():
        for path in files:
            _check_deadline(deadline)
            _pause()
            try:
                before = "" if path in fresh else old_text(origins.get(path, path), path)
                after = new_text(path)
            except GitTimeout:
                raise
            except (OSError, GitError, ValueError, RecursionError, MemoryError):
                before = after = None
            if after and MARKER in after:
                marked[path] = {i for i, line in enumerate(pieces(after, path), 1) if MARKER in line}
            yield path, before, after
        _check_deadline(deadline)

    changes, notices = weakened.compare(versions(), lambda: _check_deadline(deadline), python_renames,
                                        COLLECTED_NAME.search)
    _check_deadline(deadline)
    if notes is not None:
        for n in notices:
            notes.append(Finding(n.rule, n.path, 0, n.message, "Review the changed tests.", severity="note",
                                 fingerprint=fingerprint(n.rule, n.path, n.message)))
    return [finding("test-skipped" if c.kind == "skipped" else "test-weakened", c.path, c.line, c.detail,
                    allowed=c.path in allowed_paths or c.line in marked.get(c.path, ()), content=c.content)
            for c in changes]


def scan_range(repo: Repo, base: Optional[str], head: str = "HEAD", check: Optional[str] = None,
               extra_messages: str = "", scope: str = "range", base_label: Optional[str] = None,
               sarif=(), sarif_threshold: Optional[float] = None, sarif_scope: Optional[str] = None,
               sarif_at_head: bool = False) -> Report:
    """What publishing ``base..head`` would publish: the final diff, plus every commit's patch for secrets. Without a
    base (a branch with no ancestor on the remote), the whole history of ``head``. SARIF reports (the base's
    .foreman.json ``sarif`` key, plus the explicit ``sarif`` paths) add their blockers and notes; with
    ``sarif_at_head`` a configured report is read as committed in ``head`` (a pull request that is not checked out)."""
    rev_range = "%s..%s" % (base, head) if base else head
    diff_from = base or repo.empty_tree
    name_status = repo.git("diff", "--name-status", "-M", *_DIFF_OPTS, diff_from, head)
    paths, deleted, renamed = paths_from_name_status(name_status)
    messages = repo.git("log", "--format=%B", rev_range) + "\n" + (extra_messages or "")
    allowed_paths = allowed_paths_in(messages)
    version_of = _versions(repo, rev=head)
    diff = repo.git("diff", "-M", *_DIFF_OPTS, diff_from, head)
    unread = []  # what the scan left out, said in the report rather than passed over
    history = repo.git("log", "-p", "--cc", *_DIFF_OPTS, "--format=", rev_range)
    shown = history
    # The same in the history: a secret added and removed again in a file git shows as binary.
    hidden = {p for p, _line in _binary_entries(history) if p and not _BINARY_PATTERN.search(p)}
    binaries = set(hidden)
    hidden = sorted(hidden - _only_large_binaries(repo, hidden, rev_range))
    if hidden:
        history += "\n" + repo.git("--literal-pathspecs", "log", "-p", "--cc", *_SCAN_OPTS, "--format=", rev_range,
                                   "--", *hidden)
    history += _or_said(lambda: _utf16_history(repo, binaries | _paths_with_nul(shown) | _merged_binaries(shown), rev_range, unread), unread)
    unresolved = []
    new_files = added_from_name_status(name_status)
    new_text = lambda p: repo.show(head, p, preserve=p.endswith(".py"))
    python_renames = set()
    findings = detect(diff + _shown_as_binary_reread(repo, diff, diff_from, head, errors=unread), deleted,
                      history=history, renamed=renamed, allowed_paths=allowed_paths, new_files=new_files,
                      version_of=version_of, deadline=repo.deadline, text_of=new_text,
                      unresolved=unresolved, python_renames=python_renames)
    check = check_command_at(repo, base, check)
    findings += _check_findings(repo, base, check, paths, allowed_paths, lambda p: repo.show(head, p), version_of)
    findings += message_secrets(_range_messages(repo, rev_range)
                                + ([("commit message", extra_messages)] if extra_messages else []), repo.deadline)
    reports = {os.path.normcase(os.path.abspath(p)) for p in _sarif_paths(repo, base, sarif)}
    blockers, notes, errors = sarif_findings(repo, base, sarif, sarif_threshold, _head_change_time(repo, head, reports),
                                             sarif_scope, paths, STALE_MARGIN_RANGE,
                                             read_at=head if sarif_at_head else None)
    if base:
        findings += _python_checks(paths, deleted, renamed, new_files, lambda old, p: repo.show(base, old, preserve=True),
                                   new_text, allowed_paths, repo.deadline, notes, python_renames)
    report = Report(repo.root, scope, base, base_label, repo.try_git("rev-parse", head), check, findings + blockers)
    report.notes, report.errors = notes, errors + unread + _unresolved_errors(unresolved)
    return report


def _named_untracked(repo: Repo, names: Iterable) -> Optional[list]:
    """The untracked files that `git add` of ``names`` (absolute paths) brings in; None when one of them cannot be
    placed in the repository, or git knows nothing by that name (another case, a file not written yet)."""
    root, out = os.path.realpath(repo.root), []
    for name in names:
        folder, last = os.path.split(os.path.normpath(name))
        try:
            rel = os.path.relpath(os.path.join(os.path.realpath(folder), last), root).replace(os.sep, "/")
        except ValueError:  # another drive
            return None
        if rel == ".." or rel.startswith("../"):
            return None
        list_ = lambda *which: [p for p in repo.git("--literal-pathspecs", "ls-files", *which, "--exclude-standard", "-z",
                                                    "--", rel).split("\0") if p]
        new = list_("--others")
        if not new and not list_("--cached"):
            return None
        out += new
    return list(dict.fromkeys(out))


def _untracked_diff(repo: Repo, errors: Optional[list] = None, added: Optional[list] = None) -> tuple:
    """Untracked (not ignored) files as a synthetic diff of additions, and their paths: the first
    ``_MAX_UNTRACKED_FILES``. ``errors`` gets a line when there are more: what was not read is not clean. ``added``
    names what a `git add` takes, when that is known: past the limit those files are read first, and only they count. The
    same for the text files over ``_MAX_UNTRACKED_BYTES``: read while they fit in what one scan reads of them, else a
    line in ``errors``; so a small file beside them is always judged."""
    out = repo.git("ls-files", "--others", "--exclude-standard", "-z")
    files = [p for p in out.split("\0") if p]
    known = []  # what `added` brings in, looked up once and only when a limit is passed

    def named_files():
        if not known:
            known.append(_named_untracked(repo, added) if added is not None else None)
        return known[0]
    if errors is not None and len(files) > _MAX_UNTRACKED_FILES:
        named = named_files()
        if named is not None:
            files = list(dict.fromkeys(named + files))
        if named is None or len(named) > _MAX_UNTRACKED_FILES:
            errors.append("there are %d untracked files and only the first %d were read. Stage the ones that belong to "
                          "the change with a `git add` of its own (what is staged is read whole), and list the rest in "
                          ".gitignore" % (len(files), _MAX_UNTRACKED_FILES))
    files = files[:_MAX_UNTRACKED_FILES]
    parts, large, room = [], [], None
    for path in files:
        _check_deadline(repo.deadline)
        full = os.path.join(repo.root, *path.split("/"))
        try:
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                data = os.fsencode(os.readlink(full))  # what git stores for a link: its text, never its target
            elif not stat.S_ISREG(st.st_mode):
                continue  # a FIFO or a device is never opened
            else:
                limit = _MAX_UNTRACKED_BYTES
                over = st.st_size > limit
                if over:
                    if errors is None:
                        continue
                    named = named_files()
                    if named is not None and path not in named:
                        continue  # not part of what is being committed
                    if room is None:
                        room = _MAX_ADDED_BYTES if named is not None else _MAX_LARGE_BYTES
                    limit = room
                with open(full, "rb") as fh:
                    data = fh.read(8192)
                    if b"\0" in data and not _utf16_head(data):
                        continue  # binary
                    if st.st_size <= limit:
                        data += fh.read(limit + 1 - len(data))
                if st.st_size > limit or len(data) > limit:  # or it grew since
                    large.append(path)
                    continue
                if over:
                    room -= len(data)
        except OSError:
            continue
        if b"\0" in data[:8192]:
            if not _utf16_head(data):
                continue  # binary
            text, whole = _utf16_text(data)
            if not whole and errors is not None:
                errors.append("an untracked UTF-16 file could not be decoded: %s" % printable(path))
            parts.append(_hunks(repo, path, text, range(1, len(lines_of(text)) + 1)).lstrip("\n"))
            # and the lines another tool appended as plain ASCII, which the decoding turns into something else
            plain = [l.strip("\0") for l in lines_of(data.decode("utf-8", "replace"))]
            alone = [n for n, l in enumerate(plain, 1) if l.strip() and "\0" not in l]
            parts += ["+++ b/%s\n@@ -0,0 +%d,1 @@\n+%s\n" % (path, n, plain[n - 1]) for n in alone]
            continue
        lines = lines_of(data.decode("utf-8", "replace"))
        if not lines:
            continue
        parts.append("+++ b/%s\n@@ -0,0 +1,%d @@\n%s\n" % (path, len(lines), "\n".join("+" + l for l in lines)))
    if large and errors is not None:
        shown = ", ".join(printable(p) for p in large[:3]) + (" and %d more" % (len(large) - 3) if len(large) > 3 else "")
        errors.append("untracked and too large to read here (alone or together): %s. Stage what belongs to the change with "
                      "a `git add` of its own (what is staged is read whole), and list the rest in .gitignore" % shown)
    return "".join(parts), files


def scan_worktree(repo: Repo, staged_only: bool = False, include_untracked: bool = True, check: Optional[str] = None,
                  extra_messages: str = "", scope: str = "worktree", sarif=(),
                  sarif_threshold: Optional[float] = None, sarif_scope: Optional[str] = None,
                  against: str = "HEAD", added: Optional[list] = None) -> Report:
    """The uncommitted changes against HEAD: staged and unstaged (or only staged), plus untracked files. ``against``
    reads them against another commit instead (the other side of a merge that is being concluded); the check
    command and the SARIF reports are then that commit's too. ``added``: see ``_untracked_diff``."""
    has_head = repo.has_head()
    base = against if has_head else repo.empty_tree
    cached = ("--cached",) if staged_only else ()
    name_status = repo.git("diff", "--name-status", "-M", *cached, *_DIFF_OPTS, base)
    paths, deleted, renamed = paths_from_name_status(name_status)
    new_files = added_from_name_status(name_status)
    diff = repo.git("diff", "-M", *cached, *_DIFF_OPTS, base)
    unread = []
    diff += _shown_as_binary_reread(repo, diff, *cached, base, errors=unread)
    if include_untracked and not staged_only:
        extra, files = _untracked_diff(repo, unread, added)
        diff += "\n" + extra
        paths += files
        new_files += files
    allowed_paths = allowed_paths_in(extra_messages)
    version_of = _versions(repo, staged=staged_only)
    if staged_only:
        new_text = lambda p: repo.show("", p, preserve=p.endswith(".py"))
    else:
        new_text = lambda p: _read_text(os.path.join(repo.root, *p.split("/")), whole=p.endswith(".py") and is_test_code(p))
    unresolved = []
    python_renames = set()
    findings = detect(diff, deleted, renamed=renamed, allowed_paths=allowed_paths, new_files=new_files,
                      version_of=version_of, deadline=repo.deadline, text_of=new_text, unresolved=unresolved,
                      python_renames=python_renames)
    head_rev = against if has_head else None
    check = check_command_at(repo, head_rev, check)
    findings += _check_findings(repo, head_rev, check, paths, allowed_paths, new_text, version_of)
    findings += message_secrets([("commit message", extra_messages)] if extra_messages else [], repo.deadline)
    # Stale means code changed after the scan: the newest changed file (the reports themselves do not count: an
    # untracked report is not a change it gates) against the report's mtime.
    newest = None
    reports = {os.path.normcase(os.path.abspath(p)) for p in _sarif_paths(repo, head_rev, sarif)}
    for p in paths:
        full = os.path.join(repo.root, *p.split("/"))
        try:
            if os.path.normcase(os.path.abspath(full)) not in reports:
                newest = max(newest or 0, os.path.getmtime(full))
        except OSError:
            pass  # deleted
    blockers, notes, errors = sarif_findings(repo, head_rev, sarif, sarif_threshold, newest, sarif_scope, paths,
                                             STALE_MARGIN_WORKTREE)
    if has_head:
        findings += _python_checks(paths, deleted, renamed, new_files, lambda old, p: repo.show(base, old, preserve=True),
                                   new_text, allowed_paths, repo.deadline, notes, python_renames)
    report = Report(repo.root, scope, repo.try_git("rev-parse", against) if has_head else None, against,
                    None, check, findings + blockers)
    report.notes, report.errors = notes, errors + _unresolved_errors(unresolved) + unread
    return report


def _same_header_path(rest: str) -> Optional[str]:
    """The path of a ``diff --git a/X b/X`` header whose two sides are the same path (unquoted, or C-quoted as
    ``"a/X" "b/X"``), else None. Split by length, not by a regex: lazy groups on a name full of " b/" are
    quadratic."""
    for quote in ("", '"'):
        n = len(rest) - 2 * len(quote) * 2 - 5  # two prefixes "a/" "b/", one space, the quotes
        if n <= 0 or n % 2:
            continue
        half = n // 2
        a = rest[len(quote) + 2:len(quote) + 2 + half]
        if rest == '%sa/%s%s %sb/%s%s' % (quote, a, quote, quote, a, quote):
            return unquote_path('"%s"' % a) if quote or "\\" in a else a
    return None


def name_status_from_diff(diff: str) -> str:
    """``git diff --name-status`` rows (A, M, D, R100) built from the headers of a unified git diff, for a diff that
    comes without its name-status (``gh pr diff``)."""
    rows, cur = [], None

    def close():
        if cur is None:
            return
        old, new = cur["old"] or cur["new"], cur["new"] or cur["old"]
        if cur["kind"] == "R" and old and new:
            rows.append("R100\t%s\t%s" % (old, new))
        elif cur["kind"] == "D" and old:
            rows.append("D\t%s" % old)
        elif new:
            rows.append("%s\t%s" % (cur["kind"], new))

    in_hunks = False  # past the file's first @@: lines are content, never headers ("++ b/x" added is "+++ b/x")
    for text in lines_of(diff):
        if text.startswith("diff --git "):
            close()
            cur, in_hunks = {"kind": "M", "old": None, "new": None}, False
            same = _same_header_path(text[len("diff --git "):])
            if same is not None:
                cur["old"] = cur["new"] = same
            continue
        if cur is None or in_hunks:
            continue
        if text.startswith("@@"):
            in_hunks = True
        elif text.startswith("new file mode"):
            cur["kind"] = "A"
        elif text.startswith("deleted file mode"):
            cur["kind"] = "D"
        elif text.startswith("rename from "):
            cur["kind"], cur["old"] = "R", unquote_path(text[len("rename from "):])
        elif text.startswith("rename to "):
            cur["kind"], cur["new"] = "R", unquote_path(text[len("rename to "):])
        elif text.startswith("--- ") and cur["kind"] != "R":
            path = unquote_path(text[4:])
            if path != "/dev/null":
                cur["old"] = path[2:] if path.startswith("a/") else path
        elif text.startswith("+++ ") and cur["kind"] != "R":
            path = unquote_path(text[4:])
            if path != "/dev/null":
                cur["new"] = path[2:] if path.startswith("b/") else path
    close()
    return "\n".join(rows)


def _file_diffs(diff: str) -> dict:
    """The part of a unified diff that belongs to each file, keyed by its new path (old path for a deletion)."""
    out, cur, lines, in_hunks = {}, None, [], False
    for text in lines_of(diff, keepends=True):
        if text.startswith("diff --git "):
            if cur is not None:
                out[cur] = "".join(lines)
            cur, lines, in_hunks = None, [text], False
            continue
        lines.append(text)
        in_hunks = in_hunks or text.startswith("@@")
        if in_hunks:
            continue
        if cur is None and text.startswith("new file mode ") and lines[0].startswith("diff --git "):
            cur = _same_header_path(lines[0][len("diff --git "):].rstrip("\r\n"))
        elif cur is None and text.startswith(("+++ ", "rename to ")):
            path = unquote_path(text[4:] if text.startswith("+++ ") else text[len("rename to "):])
            if path != "/dev/null":
                cur = path[2:] if text.startswith("+++ ") and path.startswith("b/") else path
        elif cur is None and text.startswith("--- "):
            path = unquote_path(text[4:])
            if path != "/dev/null":
                cur = path[2:] if path.startswith("a/") else path
    if cur is not None:
        out[cur] = "".join(lines)
    return out


_HUNK_HEADER = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_INDEX_LINE = re.compile(r"(?m)^index ([0-9a-f]{7,64})\.\.[0-9a-f]{7,64}(?: \d+)?$")


_NEW_FILE = re.compile(r"(?m)^(?:new file mode |--- /dev/null$)")


def _blob_id(text: str) -> str:
    """git's id of a blob with this text (SHA-1, as ``git hash-object`` computes it)."""
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _index_old_blob(file_diff: str) -> Optional[str]:
    """The old side's blob id on a file diff's ``index`` line (before its first hunk), or None (none, or a new
    file's zeros)."""
    head = file_diff.split("\n@@", 1)[0]
    m = _INDEX_LINE.search(head)
    return m.group(1) if m and m.group(1).strip("0") else None


def apply_file_diff(old_text: Optional[str], file_diff: str) -> Optional[str]:
    """A file's new content from its old content and its unified diff, or None when the diff does not apply."""
    old = lines_of(old_text)
    new, pos = [], 0
    hunks = list(re.finditer(r"(?m)^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@.*$", file_diff))
    if not hunks:
        return None
    for i, m in enumerate(hunks):
        start = int(m.group(1)) - (0 if m.group(2) == "0" else 1)
        if start < pos or start > len(old):
            return None
        new += old[pos:start]
        pos = start
        end = hunks[i + 1].start() if i + 1 < len(hunks) else len(file_diff)
        for text in lines_of(file_diff[m.end():end])[1:]:
            if text.startswith("\\"):
                continue
            body = text[1:]
            if text.startswith("+"):
                new.append(body)
            elif text.startswith(("-", " ")) or text == "":
                if pos >= len(old) or old[pos] != body:
                    return None
                pos += 1
                if not text.startswith("-"):
                    new.append(body)
            else:
                break
    new += old[pos:]
    return "\n".join(new) + ("\n" if new else "")


def findings_from_diff(diff: str, name_status: str = "", check: Optional[str] = None,
                       base_is_file: Optional[Callable[[str], bool]] = None,
                       base_text: Optional[Callable[[str], Optional[str]]] = None, messages: str = "",
                       deadline: Optional[float] = None, blob_text: Optional[Callable[[str], Optional[str]]] = None,
                       errors: Optional[list] = None,
                       base_blob: Optional[Callable[[str], Optional[str]]] = None, notes: Optional[list] = None) -> list:
    """Blockers in a change known only as a unified diff (a pull request that is not available locally): markers,
    secrets in the added lines, deleted and moved tests and a change to what the check runs: the base's configured
    check when ``base_is_file`` and ``base_text`` describe the base, the default entry points always.
    ``name_status`` defaults to the one in the diff's headers; ``messages`` are the commit messages (for
    ``foreman:allow <path>: <reason>``). Secrets in intermediate commits are not seen: that needs the commits
    themselves (``scan_range``). Python tests use the same reconstruction. A missing side or a parse failure
    adds a non-blocking notice to ``notes`` when supplied.

    The files that decide what the check runs (``package.json``, Makefiles, ``tox.ini``, those the check command
    names, ``.foreman.json``) are rebuilt: the old side is the blob the file's ``index`` line names when
    ``blob_text(oid)`` has it (the diff's own base), else ``base_text`` only when that text is the same blob
    (``base_blob(path)`` gives its id; without it, the id is computed from the text). A file that cannot be rebuilt
    says nothing about what it now runs. A workflow line whose step or job reaches past the diff's context is judged
    on the workflow rebuilt the same way; when it cannot be, what it switches off is not known. Both are appended to
    ``errors`` (the verdict cannot be a pass), or raised as ``GitError`` when there is no list."""
    name_status = name_status or name_status_from_diff(diff)
    paths, deleted, renamed = paths_from_name_status(name_status)
    allowed_paths = allowed_paths_in(messages)
    per_file = _file_diffs(diff)
    unapplied, unresolved, rebuilt = [], [], {}

    def version_of(path: str) -> str:
        part = per_file.get(path)
        return "diff:" + hashlib.sha256(part.encode("utf-8")).hexdigest()[:16] if part else "deleted"

    @functools.lru_cache(maxsize=1)
    def own_base(part: str) -> Optional[str]:
        """The text the file's diff was made against, when it is known: its blob, or nothing for a new file."""
        if _NEW_FILE.search(part.split("\n@@", 1)[0]):
            return ""
        own = _index_old_blob(part)
        return blob_text(own) if blob_text and own else None

    def new_text(p: str) -> Optional[str]:
        if p not in rebuilt:
            part = per_file.get(p, "")
            old = own_base(part) if part else None
            rebuilt[p] = apply_file_diff(old, part) if old is not None else None
        return rebuilt[p]

    # A pure rename has no blob to fetch. An empty addition has no hunk to apply.
    def no_hunk(path):
        part = per_file.get(path)
        return part and not re.search(r"(?m)^(?:@@|Binary files |GIT binary patch)", part)

    new_files = added_from_name_status(name_status)
    unchanged = {new for _, new in renamed if new.endswith(".py") and no_hunk(new)
                 and "\nsimilarity index 100%" in per_file[new]}
    rebuilt.update((p, "") for p in new_files if p.endswith(".py") and no_hunk(p))
    python_renames = set()
    found = detect(diff, deleted, renamed=renamed, allowed_paths=allowed_paths,
                   new_files=new_files, version_of=version_of, deadline=deadline,
                   text_of=new_text, unresolved=unresolved, python_renames=python_renames)
    found += _python_checks([p for p in paths if p not in unchanged], deleted, renamed, new_files,
                            lambda old, p: own_base(per_file.get(p, "")),
                            new_text, allowed_paths, deadline, notes, python_renames)
    if base_is_file is None:
        # No base: its configuration is not known, but the default entry points (package.json, Makefiles, tox.ini)
        # are still read from the versions the diff names; one that cannot be rebuilt is an error below.
        base_is_file = lambda p: False  # noqa: E731
    if base_is_file is not None:
        protected = [CONFIG_FILE] if base_is_file(CONFIG_FILE) else []

        def contents(p):
            part = per_file.get(p, "")
            own = _index_old_blob(part)
            old = own_base(part) if part else None
            if old is None:
                old = base_text(p) if base_text else None
                if own and _HUNK_HEADER.search(part) and p not in deleted:
                    # The base's version is another text than the one the diff was made against: a hunk could
                    # apply to it all the same and say the opposite of what the change does there.
                    tip = base_blob(p) if base_blob else (_blob_id(old) if old is not None else None)
                    if not (tip and tip.startswith(own)):
                        if p not in unapplied:
                            unapplied.append(p)
                        return old, None
            new = apply_file_diff(old, part)  # None (diff missing or not applying): changed
            if new is None and _HUNK_HEADER.search(part) and p not in deleted and p not in unapplied:
                unapplied.append(p)
            return old, new

        checked = []
        if check or protected:
            checked = check_changed(check, paths, base_is_file, allowed_paths, protected, contents=contents,
                                    version_of=version_of)
        gone = set(deleted)

        def default_contents(p):
            # The base text may be newer than the diff's own base (a remote verdict reads the base branch's tip):
            # a diff that does not apply proves nothing about the scripts. Only a deletion counts as a finding
            # then; the rest is an error below, never "unchanged".
            old, new = contents(p)
            return (old, None) if p in gone else (old, new if new is not None else old)

        found += checked + default_check_findings(paths, default_contents, allowed_paths, version_of,
                                                  skip={f.file for f in checked})
    if unapplied:
        shown = ", ".join(printable(p) for p in unapplied[:5]) + (
            " and %d more" % (len(unapplied) - 5) if len(unapplied) > 5 else "")
        message = ("could not read what the change does to %s: its diff does not apply to the base Foreman has, or "
                   "was made against a version this clone lacks (fetch the pull request and inspect it again)" % shown)
        if errors is None:
            raise GitError(message)
        errors.append(message)
    for message in _unresolved_errors(unresolved, "the workflow it was made against is not in this clone (fetch the "
                                                  "pull request and inspect it again)"):
        if errors is None:
            raise GitError(message)
        errors.append(message)
    return found


def _unresolved_errors(unresolved: list, why: str = "the workflow could not be read whole") -> list:
    """The inspection error for workflow lines ``detect`` could not judge, as one message (or none)."""
    if not unresolved:
        return []
    shown = ", ".join("%s:%d" % (printable(p), n) for p, n in unresolved[:5]) + (
        " and %d more" % (len(unresolved) - 5) if len(unresolved) > 5 else "")
    return ["could not tell what the workflow change at %s switches off or lets fail: its step, job or command "
            "reaches past what was read, and %s" % (shown, why)]


def scan_branch(repo: Repo, check: Optional[str] = None, sarif=(), sarif_threshold: Optional[float] = None,
                sarif_scope: Optional[str] = None) -> Report:
    """The current branch against the merge-base with the remote's default branch (or a local main/master)."""
    if not repo.has_head():
        return Report(repo.root, "branch", findings=[])
    base, label = repo.base_ref()
    if not base:
        return Report(repo.root, "branch", head=repo.try_git("rev-parse", "HEAD"), findings=[])
    return scan_range(repo, base, "HEAD", check=check, scope="branch", base_label=label, sarif=sarif,
                      sarif_threshold=sarif_threshold, sarif_scope=sarif_scope)


# ─── CI entry point ──────────────────────────────────────────────────────────

def _threshold_arg(value: str) -> float:
    from . import sarif
    try:
        return sarif.parse_threshold(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foreman.detector",
                                     description="Deterministic test-integrity and secret check for a git range.")
    parser.add_argument("base", help="base revision: the change is read from where head left it (for a pull request, the "
                                     "target branch)")
    parser.add_argument("head", nargs="?", default="HEAD", help="head revision (default: HEAD)")
    parser.add_argument("--check", help="the check command of the base; default: `check` in the base's .foreman.json")
    parser.add_argument("--repo", default=".", help="path inside the repository (default: the current directory)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--sarif", action="append", default=[], metavar="FILE",
                        help="a SARIF 2.1.0 report to read as a source of findings (repeatable); unreadable = exit 2")
    parser.add_argument("--sarif-threshold", metavar="LEVEL", type=_threshold_arg,
                        help="error (default, 7.0), warning (4.0) or a number 0-10: results at or above it block")
    parser.add_argument("--sarif-scope", choices=("changed", "all"),
                        help="changed (default): only results in files the change touches, or new ones, block; "
                             "all: every result can block")
    parser.add_argument("--strict", action="store_true",
                        help="findings marked %s count as blockers (exit 1) instead of being listed for review" % MARKER)
    args = parser.parse_args(argv)
    root = find_repo(args.repo)
    if not root:
        print("foreman: %s is not inside a git repository" % one_line(args.repo), file=sys.stderr)
        return 2
    try:
        repo = Repo(root)
        report = scan_range(repo, _ci_base(repo, args.base, args.head), args.head, check=args.check,
                            sarif=[os.path.abspath(p) for p in args.sarif], sarif_threshold=args.sarif_threshold,
                            sarif_scope=args.sarif_scope)
    except GitError as e:
        print("foreman: %s" % one_line(e), file=sys.stderr)  # one line: a line break here forged `::error::`
        return 2
    blocking = report.blockers + (report.allowed if args.strict else [])
    marked = [] if args.strict else report.allowed
    for err in report.errors:  # a report that was asked for and cannot be read: the run says so and fails
        print("foreman: %s" % one_line(err), file=sys.stderr)
    out = sys.stderr if args.json else sys.stdout
    if os.environ.get("GITHUB_ACTIONS"):
        for f in report.allowed:
            print(annotation("error" if args.strict else "warning", f), file=out)
    from .verdicts import verdict_of
    label = verdict_of(blocking, report.errors, marked)
    if args.json:
        print(json.dumps(dict(report.to_dict(), strict=args.strict, verdict=label), indent=2))
    else:
        from .verdicts import NEEDS_OK
        # There is no /foreman allow in CI: a marked finding waits for a reviewer of the pull request. The JSON
        # verdict keeps the vocabulary's value (NEEDS YOUR OK); the text says what it means here.
        shown = CI_NEEDS_OK if label == NEEDS_OK else label
        print("foreman: %s (%d blocker(s), %d marked %s)" % (shown, len(blocking), len(marked), MARKER))
        if blocking:
            print(format_findings(blocking))
        if marked:
            print("Marked %s: needs a reviewer's OK in the pull request; they do not fail this run (--strict makes "
                  "them fail):" % MARKER)
            print(format_findings(marked))
        if report.notes:
            print("Notes (they do not block):")
            for n in report.notes:
                print("  [%s] %s  %s" % (one_line(n.rule), n.location, one_line(n.message)))
    return 2 if report.errors else (1 if blocking else 0)


def _ci_base(repo: Repo, base: str, head: str) -> str:
    """Where ``head`` left ``base``: what a pull request changes. Against the branch's tip, a commit the base gained
    after the pull request's merge was made (a queued job, a re-run) reads backwards: its new test as one deleted
    here. A clone cut short (``fetch-depth``) is refused, not read in part: a secret in a commit it lacks, or one
    whose parent it lacks, would be missed."""
    if not repo.try_git("rev-parse", "--verify", "-q", base + "^{commit}"):
        return base  # a tree, or a name git will refuse
    whole = "check out the whole history (actions/checkout with `fetch-depth: 0`)"
    forks = (repo.try_git("merge-base", "--all", base, head) or "").split()
    # Several (a branch stacked on one that was merged since): each alone hides what came in by the others, so the
    # change is read against the base itself.
    fork = forks[0] if len(forks) == 1 else base
    if not forks:
        repo.git("rev-parse", "--verify", head + "^{commit}")  # a wrong name says so itself
        raise GitError("%s and %s have no commit in common in this clone: %s" % (base, head, whole))
    if repo.try_git("rev-parse", "--is-shallow-repository") == "true":
        path = repo.git("rev-parse", "--git-path", "shallow").strip()
        with open(os.path.join(repo.root, path), encoding="ascii", errors="replace") as fh:
            cut = set(fh.read().split())
        if cut & set(repo.git("rev-list", "%s..%s" % (fork, head)).split()):
            raise GitError("this clone does not have the whole history of %s: %s" % (head, whole))
    return fork


CI_NEEDS_OK = "marked `foreman:allow`: needs a reviewer's OK in the pull request"


def _escape_annotation(text: str, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace(chr(13), "%0D").replace(chr(10), "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def annotation(level: str, f: Finding) -> str:
    """A GitHub Actions workflow command that shows the finding on the pull request's files."""
    props = []
    if f.file:
        props.append("file=" + _escape_annotation(f.file, True))
        if f.line:
            props.append("line=%d" % f.line)
    props.append("title=" + _escape_annotation("foreman: " + f.rule, True))
    text = "%s (marked %s; a person must review it)" % (f.message, MARKER)
    return "::%s %s::%s" % (level, ",".join(props), _escape_annotation(text))


if __name__ == "__main__":
    sys.exit(main())
