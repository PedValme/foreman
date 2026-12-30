"""Codex's dialect: its hook events in, its hook answers out.

Codex CLI runs a command hook with one JSON object on standard input and reads one from standard output, with nearly
the field names of Claude Code (checked on Codex CLI 0.171.0, in ``codex exec``):

- ``PreToolUse``: ``tool_name`` is ``Bash`` for a shell command and ``apply_patch`` for a file edit; in both,
  ``tool_input.command`` is a string: the command line, or the ``*** Begin Patch`` text.
  ``hookSpecificOutput.permissionDecision`` ``deny`` refuses the call and the model reads
  ``permissionDecisionReason``. Codex has no ``ask``: a hook that answers it fails and the call goes on. So a
  decision that needs a person is put to them through Foreman's own server (``codex_dialog.py``), and is a refusal
  with the reason where there is none.
- ``Stop``: ``{"decision": "block", "reason": …}`` keeps the agent working with the reason as its next prompt.
- ``UserPromptSubmit``: ``{"decision": "block", "reason": …}`` drops the prompt before any model turn. It is where
  Foreman's commands live. Codex's interactive prompt refuses an unknown
  ``/name`` before any hook (read in its binary, not seen), so here they are typed as plain words, and only as
  these exact one-line prompts (``_PERSON_COMMAND``). Any other prompt goes to the model.

Nothing Codex gives a hook tells the person's prompt from one the model writes for a subagent or a resumed session. So
a prompt alone never decides (docs/rules.md, rule 24): ``allow``, ``merge``, ``reject`` and a change of reviewer are each
confirmed in Codex's own dialog, which only the person can accept, and without Foreman's server they do nothing.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import sys
from typing import Optional

from foreman import gate

from . import codex_dialog, core, neutral, notice

NAME = "codex"
CLI = ("codex",)  # the command, and its npm package (`npx @openai/codex`) as core.programs names it
SHELL_TOOLS = {"Bash"}
PATCH_TOOLS = {"apply_patch", "Edit", "Write"}  # Codex reports `apply_patch`; its documentation also names these
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # Foreman's clone or package

# Codex's settings: config.toml, hooks.json and requirements.toml in a `.codex` folder (the user's, a project's)
# or in the system folder (/etc/codex).
_SETTINGS = re.compile(r"(?i)(?:\.codex|/etc/codex)[/\\](?:config\.toml|hooks\.json|requirements\.toml)\b")
_PLUGINS_DIR = re.compile(r"(?i)\.codex[/\\]plugins\b")
_PLUGIN_CACHE = re.compile(r"(?i)/plugins/cache/[^/]+/foreman/[^/]+/?$")  # an installed copy, wherever its home is
_FOREMAN = re.compile(r"(?i)\bforeman\b")
_HOOKS_WORD = re.compile(r"(?i)hooks?\b|allow_managed_hooks_only")  # no leading \b: `printf '…\nhooks = false'`
# In a settings file: every hook off, only managed hooks, or one hook entry switched off by the person's /hooks.
_HOOKS_OFF = re.compile(r"(?im)(?:^|[\s.{,])(?:codex_)?hooks\s*=\s*false\b")
_MANAGED_ONLY = re.compile(r"(?im)\ballow_managed_hooks_only\s*=\s*true\b")
_STATE_OFF = re.compile(r"(?is)\[hooks\.state\.[^\]\n]*\][^\[]*?\benabled\s*=\s*false\b")
_PLUGIN_OFF_TOML = re.compile(r"(?is)\[plugins\.\"?foreman[^\]\n]*\][^\[]*?\benabled\s*=\s*false\b")
# Foreman's own hook, as hooks.json or an inline [hooks] table names it: `adapters/hook.py codex`.
_OWN_HOOK = re.compile(r"(?i)hook\.py[\\\"']*\s+codex\b")
_FEATURE_OFF = re.compile(r"(?i)(?:\bfeatures\s+disable\s+(?:codex_)?hooks\b|--disable[=\s]+(?:codex_)?hooks\b"
                          r"|features\.(?:codex_)?hooks\s*=\s*false)")
_PLUGIN_REMOVE = re.compile(r"(?i)\bplugins?\s+(?:remove|uninstall|rm|disable)\b")


def _reads_settings(prog: str, words: list, cwd: str, homes: tuple) -> bool:
    """`python3 -m json.tool .codex/hooks.json` with no file to write, or a plain `cp` of Codex's settings to a
    place that is not Codex's: the settings are read and stay as they are."""
    plain, writes = gate._strip_redirs(words)
    operands = [w for w in plain[1:] if not w.startswith("-")]
    if writes:
        return False
    if re.match(r"^(?:python[\d.]*|py)$", prog):
        return plain[1:3] == ["-m", "json.tool"] and len(operands) == 2  # `json.tool` and the one file it reads
    if prog != "cp" or len(operands) < 2 or not all(re.match(r"^-[afprRv]+$", w) for w in plain[1:] if w not in operands):
        return False
    to = operands[-1]
    # a relative name, a variable or a pattern: where it is, is not known here
    if not re.match(r"/|~/|[A-Za-z]:[/\\]", to) or re.search(r"[$`*?{\[]", to):
        return False
    full = gate._resolve(cwd or os.sep, to)
    return not any(_SETTINGS.search(p) or any(h.is_file(p) for h in homes)
                   for p in (full, os.path.join(full, "hooks.json")))


def _switches_off(command: str, homes: tuple = (), cwd: str = "") -> bool:
    """A command that turns Foreman off in Codex: Codex's hooks feature switched off (`codex features disable
    hooks`, a `codex --disable hooks` session), Foreman's plugin removed, or Codex's settings rewritten to drop or
    disable its hooks. Each simple command on its own; one that only reads (`cat`, `grep`) is not one."""
    entered = [h for h in homes if h.entered(command, cwd) or h.contains(cwd)]  # `cd ~/.codex && sed … config.toml`

    def settings(path: str) -> bool:
        return _is_config(path) or any(h.is_file(path) for h in homes)
    for prog, words in core.programs(command):
        text = " ".join(words)
        if prog in CLI and (_FEATURE_OFF.search(text) or (_PLUGIN_REMOVE.search(text) and _FOREMAN.search(text))):
            return True
        # git that records a path or a message edits no settings
        if core.git_records(words, command, cwd, settings) if prog == "git" else core.only_reads(prog, words):
            continue
        if not entered and _reads_settings(prog, words, cwd, homes):
            continue
        if _SETTINGS.search(text) and (_HOOKS_WORD.search(text) or _FOREMAN.search(text)):
            return True
        if entered and _FOREMAN.search(text):  # inside the home: `rm -rf cache/foreman-gate/…`
            return True
        if (any(h.named_in(text) or h.reached(words, command, cwd) for h in homes)
                or any(h.names_bare(text) for h in entered)) and (
                _HOOKS_WORD.search(text) or _FOREMAN.search(text)):
            return True  # in a home CODEX_HOME moved, or a bare file name after a `cd` into a home
        if _PLUGINS_DIR.search(text) and _FOREMAN.search(text):
            return True
    return False


def _is_config(path: str) -> bool:
    return bool(_SETTINGS.search((path or "").replace("\\", "/")))


def _config_off(before: str, after: str) -> bool:
    """Codex's settings file, once written (``after`` is ``""`` for a deletion), leaves Foreman's hooks off in one
    more way than before: hooks off, only managed hooks, a hook entry or Foreman's plugin disabled, or fewer
    references to Foreman's own hook."""
    before, after = before or "", after or ""
    for rule in (_HOOKS_OFF, _MANAGED_ONLY, _STATE_OFF, _PLUGIN_OFF_TOML):
        if len(rule.findall(after)) > len(rule.findall(before)):
            return True
    return len(_OWN_HOOK.findall(after)) < len(_OWN_HOOK.findall(before))


def _program_dirs(roots) -> tuple:
    """Where Foreman's code is. A copy Codex installed as a plugin (under its plugins folder) is Foreman's whole; in
    a clone only the folders with code are, so the rest of that repository stays workable."""
    out = []
    for root in roots:
        # `~/.codex/plugins/…`, or `<CODEX_HOME>/plugins/cache/foreman-gate/foreman/<version>` when Codex's home was
        # moved (seen: `codex plugin add foreman@foreman-gate` copies the plugin there).
        if _PLUGINS_DIR.search(root.replace("\\", "/")) or _PLUGIN_CACHE.search(root.replace("\\", "/")):
            out.append(root)
        out += [os.path.join(root, d) for d in ("adapters", ".claude-plugin", ".codex-plugin", "plugin")]
    return tuple(out)


# `model_reasoning_effort` as Codex 0.171.0's own model catalog (`codex debug models --bundled`) lists it, lowest
# first. Not every model takes every level (gpt-5.5 stops at xhigh, the luna models at max): Codex says so itself
# when one is refused, and the review shows its reason.
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")

# What every review in Codex says under its "Reviewer:" line: the limits Codex leaves no way to close
# (adapters/codex/README.md has the measurements).
REVIEWER_CAVEAT = ("In Codex the reviewer's session has no shell and a read-only sandbox, but Codex still gives it "
                   "your global instructions and a few tools Foreman found no switch for (a patch tool the sandbox "
                   "stops, sub-agents): what those could read was not verified.")
_STATUS = re.compile(r"(?<!\d)([45]\d\d)(?!\d)")


def _short(text: str, limit: int = 300) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _event_message(event: dict) -> str:
    error = event.get("error")
    for value in (event.get("message"), error.get("message") if isinstance(error, dict) else error):
        if isinstance(value, str) and value.strip():
            return value
    return ""


# Features switched off in the reviewer's session: whatever can run a command, read the person's files or data,
# reach the network or start other agents. Each name exists in Codex 0.171.0 (`--disable` refuses an unknown one).
# Read with `codex debug prompt-input` (no model call): the shell and command tools are declared by default and
# gone with the first three; the tools Codex still declares are in the README.
TOOLS_OFF = ("shell_tool", "unified_exec", "view_image", "apps", "plugins", "image_generation", "multi_agent",
             "multi_agent_v2")


def _strict(schema):
    """The schema as Codex's API takes it (seen: a 400 without it): every object closed with
    ``additionalProperties: false`` and every property required."""
    if isinstance(schema, list):
        return [_strict(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _strict(v) for k, v in schema.items()}
    if out.get("type") == "object" and isinstance(out.get("properties"), dict):
        out["additionalProperties"] = False
        out["required"] = list(out["properties"])
    return out


def _fresh_session(env):
    """Codex's own headless mode as the reviewer: one prompt, no shell or command tool, a read-only sandbox, no session kept, the JSON the
    schema asks for. It starts in an empty directory (so it reads neither the repository under review nor its
    instructions), without the user's config.toml (their hooks, servers and model settings), and uses the login
    Codex already has. Its events come back as JSON lines: the answer is the last agent message."""
    def run(system: str, prompt: str, schema: dict, model: str, effort: str, seconds: float) -> core.Answer:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="foreman-review-") as empty:
            schema_file = os.path.join(empty, "schema.json")
            with open(schema_file, "w", encoding="utf-8") as fh:
                json.dump(_strict(schema or {}), fh)
            work = os.path.join(empty, "work")
            os.mkdir(work)
            # The shell, command and image tools are switched off: the read-only sandbox stops writes and the
            # network, not reads, so a session with a shell could read any file of the person's (seen).
            argv = [core.harness_program("codex", env), "exec", "--ephemeral", "--ignore-user-config",
                    "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never", "--json",
                    "--output-schema", schema_file, "-c", 'web_search="disabled"']
            for feature in TOOLS_OFF:
                argv += ["--disable", feature]
            if system:  # Foreman's fixed rules (never the diff) as the session's own instructions
                rules = os.path.join(empty, "instructions.md")
                with open(rules, "w", encoding="utf-8") as fh:
                    fh.write(system)
                argv += ["-c", "model_instructions_file=%s" % json.dumps(rules)]  # a TOML string, also on Windows
            if model:
                argv += ["--model", model]
            if effort:
                argv += ["-c", "model_reasoning_effort=%s" % effort]
            argv.append("-")  # the prompt comes from standard input
            code, out, err = core.run_session(argv, prompt, seconds, env, cwd=work)
        text, failure = "", ""
        for line in out.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind, item = event.get("type"), event.get("item")
            if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text") if isinstance(item.get("text"), str) else text
            elif kind in ("error", "turn.failed"):
                failure = _event_message(event) or failure
        if failure or code != 0:
            reason = failure or err or out
            status = _STATUS.search(reason)
            raise RuntimeError("Codex could not answer%s: %s" % (
                " (%s)" % status.group(1) if status else "", _short(reason) or "exit code %d" % code))
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        # Codex does not say which model answered: the review then names the one asked for, or none.
        return core.Answer(parsed=parsed if isinstance(parsed, dict) else None, text=text)
    return run


def _model(data: dict) -> str:
    model = data.get("model") if isinstance(data, dict) else None
    return model if isinstance(model, str) else ""


def host(env=None, data=None) -> core.Host:
    env = os.environ if env is None else env
    data = data if isinstance(data, dict) else {}
    files = ("config.toml", "hooks.json", "requirements.toml")
    homes = (core.MovedHome(env, "CODEX_HOME", files), core.MovedHome(None, None, files, path="~/.codex"))
    roots = dict.fromkeys(r for r in (ROOT, env.get("PLUGIN_ROOT")) if r)

    def session() -> core.Session:
        # The hook input names the session's model; Codex does not give a hook the reasoning effort, so the
        # reviewer's default is not raised a level.
        return core.Session(model=_model(data))

    # Never attended (the module's docstring says why): allowing a finding is answered before core is asked.
    return core.Host(
        name=NAME, label="Codex", person=lambda sub: "foreman " + sub, program_dirs=_program_dirs(roots),
        cli=CLI, switches_off=lambda command, cwd="": _switches_off(command, homes, cwd),
        is_config=lambda path: _is_config(path) or homes[0].is_file(path), config_off=_config_off,
        fresh_session=_fresh_session(env), efforts=EFFORTS, session=session, reviewer_caveat=REVIEWER_CAVEAT,
        turn_review=True,  # the Stop hook waits ten minutes (adapters/codex/hooks.json)
        notices=True, panel=False,
        board=core.BOARD_READS, writes_elsewhere=True,  # merge and reject only once confirmed (``_decide``)
    )


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _command(args: dict):
    """The command line of a ``Bash`` call: a string, or (in older Codex) an argv list."""
    command = args.get("command")
    if isinstance(command, list) and all(isinstance(w, str) for w in command):
        if len(command) >= 3 and os.path.basename(command[0]) in ("bash", "sh", "zsh") and command[1] in ("-c", "-lc"):
            return command[2]
        return " ".join(shlex.quote(w) for w in command)
    return command


def _where(cwd: str, args: dict) -> Optional[str]:
    """Where the shell command runs: the call's own ``workdir`` when it gives one (resolved against the session's
    directory), else the hook's ``cwd``. None when the workdir is relative and there is no directory to resolve it
    against: then nobody knows where the command runs."""
    workdir = args.get("workdir")
    if isinstance(workdir, str) and workdir.strip():
        workdir = os.path.expanduser(workdir.strip())
        if os.path.isabs(workdir):
            return os.path.normpath(workdir)
        if cwd and os.path.isabs(cwd):
            return os.path.normpath(os.path.join(cwd, workdir))
        return None
    return cwd


def _shell(h: core.Host, args: dict, cwd: str, session: str, turn: str) -> Optional[dict]:
    command, where = _command(args), _where(cwd, args)
    if where is None:
        if core.looks_gated(command):
            return {"action": core.ASK, "message": "Foreman could not inspect this command: its working directory "
                                                   "%r is relative and Codex gave no directory to resolve it "
                                                   "against." % args.get("workdir")}
        where = ""  # the guards still run; the gate has nothing to inspect here
    return core.pre_shell(h, command, where, session, turn)


def _string(args: dict, *keys):
    """The first of ``keys`` whose value is a string, else None ("not given")."""
    return next((args[k] for k in keys if isinstance(args.get(k), str)), None)


def _pre_tool(h: core.Host, data: dict) -> Optional[dict]:
    tool, args = data.get("tool_name"), data.get("tool_input")
    if not isinstance(args, dict):
        return None
    cwd, session, turn = _text(data.get("cwd")), _text(data.get("session_id")), _text(data.get("turn_id"))
    if tool in SHELL_TOOLS:
        return _shell(h, args, cwd, session, turn)
    if tool in PATCH_TOOLS:
        patch = _string(args, "command", "patch", "input")
        if tool == "apply_patch" or (patch or "").lstrip().startswith("*** Begin Patch"):
            return core.pre_patch(h, patch, cwd, session, turn)
        # An `Edit` or `Write` that carries a file and its change instead of a patch: the write's own checks.
        return core.pre_write(h, _string(args, "file_path", "path"), cwd, session, turn,
                              content=_string(args, "content"), old=_string(args, "old_string", "old"),
                              new=_string(args, "new_string", "new"), replace_all=args.get("replace_all") is True)
    return None


_NEEDS_PERSON = ("Foreman refused this call because it needs a person to decide, and Codex cannot ask from a hook. "
                 "If the user has checked the change, they can run it themselves.\n\n")


# The gate's sentences that point at allowing a finding by id, after core.reword, and what to do in Codex instead,
# where allowing is not available (NO_ALLOW below).
_YOURSELF = "fix them, or commit the change yourself in your own terminal; allowing is not available in Codex"
_NO_ALLOW_WORDS = (
    (re.compile(r"ask them to review each one and run `foreman allow <id>` if they agree\."),
     "ask them to review each one: allowing is not available in Codex, so they fix the finding or commit the change "
     "themselves in their own terminal."),
    (re.compile(r"waiting for you \(`foreman allow <id>` if you agree\):"), "waiting for you (%s):" % _YOURSELF),
    (re.compile(r"`foreman allow <id>` if you agree with each one\."), _YOURSELF + "."),
    (re.compile(r"Review each one; `foreman allow <id>` lets that exact finding through for 24 hours:"),
     "Review each one, then %s:" % _YOURSELF),
    (re.compile(r"it waits until you run `foreman allow <id>`\."), "it waits for you: " + _YOURSELF + "."),
    (re.compile(r"waiting for `foreman allow <id>`"), "waiting for you: " + _YOURSELF),
    (re.compile(r"(foreman allow\s+)\[\[--deny\] <id>\](\s+)list findings the agent marked, allow one, or say no to it \(you only\)"),
     r"\1\2list the findings the agent marked"),
    (re.compile(r"is the user's decision, typed by them \(foreman allow <id>\)\. Ask them to review it\."),
     "is the user's decision, and not available in Codex: ask them to review it, then fix the finding or commit "
     "the change themselves."),
    # anything else that still names it
    (re.compile(r"`?foreman allow <id>`?"), "a fix, or a commit the user makes themselves (allowing is not "
                                             "available in Codex)"),
)


_SLASH = re.compile(r"(?<![\w/.:-])/foreman(?=[ `]|$)", re.M)


def typed_words(text: str) -> str:
    """The board's commands as they are typed here: Codex's prompt refuses a `/foreman` it does not know."""
    return _SLASH.sub("foreman", text)


def codex_words(text: str) -> str:
    """The gate's text as it applies in Codex: no advice to run `foreman allow <id>`, which Codex refuses."""
    for pattern, new in _NO_ALLOW_WORDS:
        text = pattern.sub(new, text)
    # The reviewer cannot be set from a Codex prompt: no advice to run `foreman reviewer <model> [effort]` or `default`.
    elsewhere = "in Foreman's config.json (`foreman reviewer <model>` says how)"
    for old, new in ((" `foreman reviewer default` goes back to the default.", ""),
                     ("Choose another with `foreman reviewer <model> [effort]`.", "Choose another " + elsewhere + "."),
                     ("Choose a reviewer with `foreman reviewer <model> [effort]`.", "Choose a reviewer " + elsewhere + "."),
                     # nor to turn the review at the end of every turn on or off from a prompt
                     ("`foreman reviewer every-turn on` also reviews",
                      "{\"each_turn\": {\"codex\": true}} in Foreman's config.json also reviews"),
                     ("(`foreman reviewer every-turn off` stops that)",
                      "(removing \"each_turn\" from Foreman's config.json stops that)"),
                     ("; `every-turn on|off` for when", "")):
        text = text.replace(old, new)
    return text


def _cut(text: str) -> str:
    return text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "\n… (%d more characters)" % (len(text) - MAX_SHOWN)


def _put(session: str, decision: dict, call: str = "") -> Optional[dict]:
    """What needs a person, put to them with the whole call: None when they let it run. Unchanged where nobody could be
    asked."""
    try:
        said = codex_dialog.ask(session, "%s\n\nThe agent wants to run%s\n\nLet it?" % (decision["message"], _cut(call)), [("no", "No"), ("yes", "Yes, run it")])
    except codex_dialog.Nobody:
        return decision
    if said == "yes":
        return None
    why = "The user said no." if said == "no" else "Nobody answered Foreman's question in Codex."
    return {"action": core.BLOCK, "message": "%s\n(%s)" % (decision["message"], why)}


def _call(data: dict) -> str:
    """The call as the person has to see it before letting it run: its folder, and every word of it."""
    args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    text = _command(args)
    return " in %s:\n%s" % (_where(_text(data.get("cwd")), args) or _text(data.get("cwd")) or "a folder it does not say",
                            text if isinstance(text, str) else json.dumps(args))


def _pre_tool_answer(decision: Optional[dict], session: str = "", call: str = "") -> Optional[dict]:
    if decision and decision["action"] != core.BLOCK:
        decision = _put(session, decision, call)
    if not decision:
        return None
    message = decision["message"] if codex_dialog.is_there(session) else codex_words(decision["message"])
    if decision["action"] != core.BLOCK:  # `ask`: Codex would let the call through; refuse it with the reason
        message = _NEEDS_PERSON + message
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": message}}


# The person's commands, only as these exact one-line prompts; anything else is a prompt for the model.
# `review` takes one target and `--fresh`, in either order. `reviewer` takes `default`, an effort, or a model name
# with an optional effort: a lone word has to look like a model name (a dash, dot, digit...), so that
# "foreman reviewer please look" and "foreman reviewer is slow" still reach the model.
_EFFORT_WORD = "(?:%s)" % "|".join(EFFORTS)
_MODEL_WORD = r"[A-Za-z0-9][A-Za-z0-9._:/@#+-]{0,119}"
_MODEL_LIKE = r"(?=[^\s]*[-._:/@0-9])" + _MODEL_WORD
_PERSON_COMMAND = re.compile(
    r"[ \t]*/?foreman(?:[ \t]+(?:board|prs|issues|(?:verdict|pipeline)(?:[ \t]+[^\s-]\S*)?|use(?:[ \t]+(?:\"[^\"]+\"|\S+))?"
    r"|later[ \t]+#?\d+(?:[ \t]+--undo)?|trials(?:[ \t]+(?:on|off)(?:[ \t]+--repo[ \t]+(?:\"[^\"]+\"|\S+))?)?|unfollow[ \t]+[A-Za-z0-9][^\s/]*/[^\s/]+"
    r"|merge(?:[ \t]+#?\d+)?(?:[ \t]+--(?:merge|rebase))?|reject[ \t]+#?\d+(?:[ \t]+--close)?(?:[ \t]+[^\s-].*)?|status(?:[ \t]+\S+)?|allow(?:[ \t]+\S+|[ \t]+--deny[ \t]+\S+|[ \t]+\S+[ \t]+--deny)?|help|notify(?:[ \t]+(?:on|off))?"
    r"|review(?:[ \t]+--fresh(?:[ \t]+[^\s-]\S*)?|[ \t]+[^\s-]\S*(?:[ \t]+--fresh)?)?"
    r"|reviewer(?:[ \t]+(?:default|choose|every-turn(?:[ \t]+(?:on|off))?|%s|%s(?:[ \t]+%s)?))?))?[ \t]*"
    % (_EFFORT_WORD, _MODEL_LIKE, _EFFORT_WORD), re.I)
_ALLOW_ID = re.compile(r"[ \t]*/?foreman[ \t]+allow[ \t]+\S.*", re.I)  # of what is a command: a yes or a no
NO_ALLOW = ("Foreman: allowing a finding is not available in this Codex session. A prompt does not show Foreman that you "
            "typed it, so it asks you in a dialog, and the server that opens it (Foreman's plugin for Codex) is not "
            "running here. To let a marked finding through, fix it instead, or commit the change yourself in your own "
            "terminal.")
NO_WRITES = ("Foreman: `%s` needs your confirmation in a dialog, and the server that opens it (Foreman's plugin for Codex) "
             "is not running in this session. Nothing was done.")


_SET_REVIEWER = re.compile(r"[ \t]*/?foreman[ \t]+reviewer[ \t]+\S.*", re.I)


def no_set_reviewer() -> str:
    from foreman import grants
    return ("Foreman: the reviewer cannot be set from a Codex prompt. Nothing Codex tells its hooks was shown to tell "
            "your own prompt from one the agent writes for a subagent, and a choice saved here is reported by every "
            "later review as yours. Set it yourself in %s, as {\"reviewer\": {\"codex\": {\"model\": \"<model>\", "
            "\"effort\": \"<%s>\"}}} (either may be left out or empty), or delete the file's `codex` entry to go "
            "back to the default. The review at the end of every turn is set there too, for the same reason: "
            "{\"each_turn\": {\"codex\": true}}. `foreman reviewer` shows who reviews and when." % (
                os.path.join(grants.store_dir(), "config.json"), "|".join(EFFORTS)))


_DECIDES = re.compile(r"(?i)[ \t]*/?foreman[ \t]+(allow|later|trials|unfollow|merge|reject|reviewer|notify)\b[ \t]*(.*)")
_YES_NO = [("no", "No"), ("yes", "Yes")]
MAX_QUESTIONS = 3  # as neutral.py: a question can change between two runs, when what it is about did
NOT_CONFIRMED = "Foreman: you did not confirm it, so nothing was done."
MAX_SHOWN = 1600   # of a comment, in a dialog: the rest is said to be there


def _deciding_host(h: core.Host) -> core.Host:
    """``h`` for what the person confirms in the dialog: nothing it runs decides before they accepted a question."""
    return dataclasses.replace(h, board=core.BOARD_READS + core.BOARD_WRITES, attended=lambda: True)


def _asked(h: core.Host, args: str, cwd: str, session: str) -> str:
    """A command that may ask (which repository, merge this commit): run, asked in the dialog, and run again."""
    answer = None
    for _nth in range(MAX_QUESTIONS + 1):
        said = neutral.answer(h, {"event": "command", "args": args, "cwd": cwd, "session": session, "answer": answer})
        if "question" not in said:
            return typed_words(said["reply"])
        question = said["question"]
        options = [(o["value"], o["label"]) for o in question["options"]]
        options.sort(key=lambda o: o[0] != "cancel")  # the dialog starts on the first: never on the one that merges
        value = codex_dialog.ask(session, typed_words(question["question"]), options)
        if value is None:
            return NOT_CONFIRMED
        answer = {"id": question["id"], "value": value}
    return "Foreman: the question kept changing, so nothing was done."


def _finding(h: core.Host, wanted: str, cwd: str, session: str) -> str:
    """The finding with this id as the panel shows it: where, its line, and what a yes covers. "" when none waits."""
    from . import panel  # late: it loads the board
    for a in panel.answer(h, {"event": "view", "what": "waiting", "cwd": cwd, "session": session}).get("allows") or []:
        if a["id"] == wanted:
            return "\n".join(line for line in (
                "[%s] %s%s" % (a["rule"], a["file"], ":%d" % a["line"] if a["line"] else ""), a["message"],
                "in " + a["path"], (a["marked_line"] or "").strip(), a["covers"] or "") if line)
    return ""


def _reject(h: core.Host, rest: str, cwd: str, session: str) -> str:
    """The comment a rejection posts, shown whole or cut with a word, and posted only as it was shown."""
    from . import panel  # late: it loads the board
    number, note = (rest.strip().lstrip("#").split(None, 1) + [""])[:2]
    close = bool(re.match(r"--close\b", note.strip()))
    note = re.sub(r"^--close\b", "", note.strip()).strip()
    where = {"cwd": cwd, "session": session, "number": int(number)}
    form = panel.answer(h, dict(where, event="view", what="rejection"))
    if form.get("problem") or form.get("refused"):
        return form.get("problem") or form["refused"]
    if form["needs_note"] and not note:
        return "Foreman found nothing to give as a reason for rejecting PR #%s: add a note after its number." % number
    text = form["before"] + (form["note_heading"] + note if note else "") + form["after"]
    if codex_dialog.ask(session, "Post this on PR #%s of %s%s?\n\n%s" % (
            number, form["slug"], ", and close it" if close else "", _cut(text)), _YES_NO) != "yes":
        return NOT_CONFIRMED
    done = panel.answer(h, dict(where, event="act", action="reject", note=note, close=close, repo=form["path"],
                                head=form["head"], digest=form["digest"]))
    return done.get("reply") or done["refused"]  # it quotes the comment: as posted, word for word


def _models() -> list:
    """[(model, [its efforts])] as Codex lists them for the person (`codex debug models`, which calls no model), the best
    first; [] when it does not."""
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="foreman-models-") as empty:
            code, out, _err = core.run_session([core.harness_program("codex", os.environ), "debug", "models"], "", 15, os.environ, cwd=empty)
        listed = json.loads(out)["models"] if code == 0 else []
        return [(m["slug"], [e["effort"] for e in m["supported_reasoning_levels"] if e["effort"] in EFFORTS])
                for m in listed if m.get("visibility") == "list" and re.fullmatch(_MODEL_WORD, m["slug"])]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return []


def _choose_reviewer(h: core.Host, cwd: str, session: str) -> str:
    models = dict(_models())
    if not models:
        return "Foreman: Codex did not list its models. Name one: `foreman reviewer <model> [effort]`."
    model = codex_dialog.ask(session, "Which model reviews in Codex?", [("keep", "Leave it as it is")] + [(m, m) for m in models])
    if model not in models:
        return NOT_CONFIRMED
    effort = codex_dialog.ask(session, "At which effort does %s review?" % model,
                              [("keep", "Leave the reviewer as it is"), ("usual", "The model's default")] + [(e, e) for e in models[model]])
    if effort is None or effort == "keep":
        return NOT_CONFIRMED
    return typed_words(core.person_reply(h, "reviewer %s %s" % (model, "" if effort == "usual" else effort), cwd, session))


def _decide(h: core.Host, name: str, rest: str, cwd: str, session: str) -> str:
    """``allow <id>``, ``later``, ``trials``, ``unfollow``, ``merge``, ``reject`` or a change of reviewer: done once the person accepts it in the dialog."""
    h = _deciding_host(h)
    if name == "later":
        from . import panel
        return typed_words(panel.later(h, rest, cwd, session, lambda q: codex_dialog.ask(session, q, _YES_NO) == "yes"))
    if name in ("trials", "unfollow"):
        from . import panel
        return typed_words(panel.mark(h, name, rest, cwd, session, lambda q: codex_dialog.ask(session, q, _YES_NO) == "yes"))
    if name == "merge":  # its own question names the commit, the CI and the review's notes
        return _asked(h, "merge " + rest, cwd, session)
    if name == "reject":
        return _reject(h, rest, cwd, session)
    if name == "reviewer" and rest.lower() == "choose":
        return _choose_reviewer(h, cwd, session)
    if name == "allow":
        wanted = " ".join(w for w in rest.split() if w != "--deny")
        finding = _finding(h, wanted, cwd, session)
        if finding:
            question = ("Say no to this exception the agent asked for?\n\n" if "--deny" in rest.split() else
                        "Allow this exact finding for 24 hours?\n\n") + finding
        elif "--deny" in rest.split():
            question = "Take back the exception %s, if you gave it?" % wanted
        else:  # nothing to decide: the command says what it knows of that id
            return typed_words(core.person_reply(h, "allow " + rest, cwd, session))
    elif name == "notify":
        question = "Turn notices on this computer %s?" % rest.lower()
    else:
        question = "Change who reviews in Codex, or when, to `%s`?" % rest
    if codex_dialog.ask(session, question, _YES_NO) != "yes":
        return NOT_CONFIRMED
    return typed_words(core.person_reply(h, "%s %s" % (name, rest), cwd, session))


def person_reply(h: core.Host, prompt, cwd: str = "", session: str = "") -> Optional[str]:
    """Foreman's answer when ``prompt`` is exactly one of its commands, else None (the prompt goes to the model)."""
    if not isinstance(prompt, str) or not _PERSON_COMMAND.fullmatch(prompt):
        return None
    decides = _DECIDES.fullmatch(prompt)
    name, rest = (decides.group(1).lower(), decides.group(2).strip()) if decides else ("", "")
    is_there = codex_dialog.is_there(session, codex_dialog.FIND_SECONDS if name in core.BOARD_WRITES or rest else 0.0)
    if is_there:
        try:
            if name in core.BOARD_WRITES or rest:
                return _decide(h, name, rest, cwd, session)
            words = prompt.strip().lstrip("/").split(None, 1)
            reply = _asked(_deciding_host(h), words[1] if len(words) > 1 else "", cwd, session)
            return reply + ("\n`foreman reviewer choose` picks one from Codex's models." if name == "reviewer" else "")
        except codex_dialog.Nobody:
            return NO_WRITES % h.person(name or "use")
    if name in core.BOARD_WRITES or (name in core.LIST_WRITES and rest):
        return NO_WRITES % h.person(name)
    if _ALLOW_ID.fullmatch(prompt):
        return NO_ALLOW
    if _SET_REVIEWER.fullmatch(prompt):
        return no_set_reviewer()
    if name == "notify" and rest:
        return NO_WRITES % h.person("notify " + rest)
    words = prompt.strip().lstrip("/").split(None, 1)
    args = words[1] if len(words) > 1 else ""
    reply = codex_words(typed_words(core.person_reply(h, args, cwd, session))).replace(
        "who reviews: show it, set it, or `default`", "who reviews: show it (setting it is not available in Codex)")
    if args.lower() in ("allow", "help"):
        reply += "\n\n" + NO_ALLOW
    return reply


def _tell_computer(h: core.Host, session: str) -> None:
    """The turn left more waiting for the person than it found."""
    try:
        before = core.noted(h, session, "waiting") if notice.is_on(h) else ""
        now = codex_dialog.news() if before else None
        if now is not None and now[0] > int(before):
            notice.arrived(h, now[1])
            core.note(h, session, "waiting", str(now[0]))
    except Exception:  # never in the way of the turn's own answer
        core.logger.warning("foreman: the computer's notice failed", exc_info=True)


def answer(data: dict, env=None) -> Optional[dict]:
    """What Codex should read back for this hook input, or None for nothing (the call goes on)."""
    h = host(env, data)
    event = data.get("hook_event_name")
    cwd, session, turn = _text(data.get("cwd")), _text(data.get("session_id")), _text(data.get("turn_id"))
    if event == "PreToolUse":
        return _pre_tool_answer(_pre_tool(h, data), session, _call(data))
    if event == "UserPromptSubmit":
        reply = person_reply(h, data.get("prompt"), cwd, session)
        if reply is not None:
            return {"decision": "block", "reason": reply}
        core.turn_start(h, cwd, session, turn)
        if notice.is_on(h):
            found = codex_dialog.news()
            core.note(h, session, "waiting", "" if found is None else str(found[0]))
        return None
    if event == "Stop":
        decision = core.end_of_turn(h, cwd, session, turn)
        if decision and decision["action"] == core.CONTINUE:
            message = decision["message"] if codex_dialog.is_there(session) else codex_words(decision["message"])
            return {"decision": "block", "reason": message}
        _tell_computer(h, session)  # now that the turn really ends, with what its own check left waiting
        if decision and decision["action"] == core.NOTICE:  # for the person; the turn ends
            return {"systemMessage": decision["message"]}
    return None


def _failed(data: dict, error: Exception) -> Optional[dict]:
    """The adapter itself failed. A command the gate would have inspected is refused (Codex cannot ask); nothing
    else is held up by Foreman's own fault."""
    if not isinstance(data, dict) or data.get("hook_event_name") != "PreToolUse":
        return None
    args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    if data.get("tool_name") in SHELL_TOOLS and core.looks_gated(_command(args)):
        return _pre_tool_answer({"action": core.ASK, "message":
                                 "Foreman could not inspect this command: %s: %s." % (type(error).__name__, error)})
    return None


def main(stdin=None, stdout=None, env=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    raw = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig", "replace")
    try:
        data = json.loads(raw.lstrip("﻿") or "{}")
    except ValueError:
        sys.stderr.write("Foreman: the hook input is not JSON.\n")
        return 1
    if not isinstance(data, dict):
        return 0
    try:
        if "hook_event_name" not in data and data.get("event") in ("view", "check"):  # they only read: Foreman's own server, for the agent's `foreman_check`
            from . import panel  # late: it loads the board and its reader
            out = panel.answer(host(env, data), data)
        else:
            out = answer(data, env)
    except Exception as e:  # never a stack trace instead of a decision
        sys.stderr.write("Foreman: %s: %s\n" % (type(e).__name__, e))
        out = _failed(data, e)
        if out is None:
            return 1
    if out is not None:
        stdout.write(json.dumps(out))
    return 0
