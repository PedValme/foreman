"""Claude Code's dialect: its hook events in, its hook answers out.

Claude Code runs a command hook with one JSON object on standard input and reads one from standard output
(checked on Claude Code 2.1.331):

- ``PreToolUse``: ``hookSpecificOutput.permissionDecision`` ``deny`` blocks the call in every permission mode and
  the model reads ``permissionDecisionReason``; ``ask`` puts the call in front of the person (with nobody there,
  ``-p``, Claude Code refuses it).
- ``Stop``: ``{"decision": "block", "reason": …}`` keeps the agent working with the reason as its next instruction.
- ``UserPromptSubmit``: ``{"decision": "block", "reason": …}`` shows the reason to the person and no model turn
  happens. It is where Foreman's commands live: the plugin's ``/foreman:status``, ``/foreman:allow`` and
  ``/foreman:help`` are answered here before they reach the model. A prompt the agent schedules fires it too, which
  ``_schedules_a_decision`` is for.
- ``PreSkillShellCommand`` (2.1.332): a command a skill injects while it loads, which fires no ``PreToolUse``. The same
  answers as there; ``ask`` refuses it, since nobody can be asked at that point.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
from typing import Optional

from foreman import gate

from . import core, neutral

NAME = "claude-code"
CLI = ("claude", "claude-code")  # the command, and its npm package as `npx @anthropic-ai/claude-code` runs it
TOOL_EVENTS = ("PreToolUse", "PreSkillShellCommand")
PROMPT_TOOLS = {"CronCreate", "ScheduleWakeup"}  # they store a prompt that Claude Code later sends as if typed
SHELL_TOOLS = {"Bash", "PowerShell", "Monitor"}  # Monitor runs a `command` too (one that follows a socket has none)
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the installed plugin

# `claude plugin disable foreman`, and `claude plugin marketplace remove foreman-gate`, which uninstalls the
# marketplace's plugins with it (seen on Claude Code 2.1.332).
_PLUGIN_OFF = re.compile(r"(?i)\bplugins?\s+(?:marketplace\s+)?(?:disable|uninstall|remove|rm)\b")
_ALL_OFF = re.compile(r"(?i)\bplugins?\s+disable\b.*\s(?:--all|-a)(?!\S)")  # every plugin, so this one too
_FOREMAN = re.compile(r"(?i)\bforeman\b")
_SETTINGS = re.compile(r"(?i)\.claude[/\\](?:managed-)?settings(?:\.local)?\.json")
_PLUGINS_DIR = re.compile(r"(?i)\.claude[/\\]plugins\b")
_PLUGIN_CACHE = re.compile(r"(?i)/plugins/cache/[^/]+/foreman/[^/]+/?$")  # an installed copy, wherever its home is
_HOOKS_WORD = re.compile(r"(?i)disableAllHooks")
_HOOKS_OFF = re.compile(r"(?i)[\"']disableAllHooks[\"']\s*:\s*true")
_PLUGIN_FALSE = re.compile(r"(?i)foreman[^\"'\n]*[\"']\s*:\s*false")


def _switches_off(command: str, homes: tuple = (), cwd: str = "") -> bool:
    """`claude plugin disable foreman`, or a command that rewrites Claude Code's settings or its plugins folder to
    switch hooks or this plugin off. Each simple command on its own; one that only reads (`cat`, `grep`) is not
    one."""
    entered = [h for h in homes if h.entered(command, cwd) or h.contains(cwd)]  # `cd ~/.claude && …`

    def settings(path: str) -> bool:
        return _is_config(path) or any(h.is_file(path) for h in homes)
    for prog, words in core.programs(command):
        text = " ".join(words)
        if prog in CLI and (_PLUGIN_OFF.search(text) and _FOREMAN.search(text) or _ALL_OFF.search(text)):
            return True
        # git that records a path or a message edits no settings
        if core.git_records(words, command, cwd, settings) if prog == "git" else core.only_reads(prog, words):
            continue
        if _SETTINGS.search(text) and (_HOOKS_WORD.search(text) or _FOREMAN.search(text)):
            return True
        if entered and _FOREMAN.search(text):  # inside the home: `rm -rf cache/foreman-gate/…`
            return True
        if (any(h.named_in(text) or h.reached(words, command, cwd) for h in homes)
                or any(h.names_bare(text) for h in entered)) and (
                _HOOKS_WORD.search(text) or _FOREMAN.search(text)):
            return True  # in a home CLAUDE_CONFIG_DIR moved, or a bare file name after a `cd` into a home
        if _PLUGINS_DIR.search(text) and _FOREMAN.search(text):
            return True
    return False


def _is_config(path: str) -> bool:
    return bool(_SETTINGS.search(path.replace("\\", "/")))


def _config_off(before: str, after: str) -> bool:
    """A settings file that, once written, disables every hook or this plugin in one more place than before."""
    return any(len(rule.findall(after or "")) > len(rule.findall(before or "")) for rule in (_HOOKS_OFF, _PLUGIN_FALSE))


def _program_dirs(roots) -> tuple:
    """Where the plugin's code is. A copy Claude Code installed (under its plugins folder) is Foreman's whole; in a
    clone loaded with --plugin-dir only the folders with code are, so the rest of that repository stays workable."""
    out = []
    for root in roots:
        # `~/.claude/plugins/…`, or `<CLAUDE_CONFIG_DIR>/plugins/cache/foreman-gate/foreman/<version>` when Claude
        # Code's folder was moved (seen: `claude plugin install foreman@foreman-gate` copies the plugin there).
        if _PLUGINS_DIR.search(root.replace("\\", "/")) or _PLUGIN_CACHE.search(root.replace("\\", "/")):
            out.append(root)
        out += [os.path.join(root, d) for d in ("adapters", ".claude-plugin", "plugin")]
    return tuple(out)


EFFORTS = ("low", "medium", "high", "xhigh", "max")  # `claude --effort`, lowest first


def _effort(data: dict) -> str:
    """The session's effort as this hook input states it (`effort.level`; not every event carries it)."""
    effort = data.get("effort") if isinstance(data, dict) else None
    level = effort.get("level") if isinstance(effort, dict) else None
    return level if level in EFFORTS else ""


def _schedules_a_decision(prompt) -> Optional[dict]:
    """The agent stores a prompt that would come back as the person's own `/foreman:allow <id>`. Claude Code runs
    UserPromptSubmit for a scheduled prompt exactly as for a typed one (seen on 2.1.357 with ``CronCreate``: an
    attended session, and no ``source`` in either), so it is refused here, when the agent stores it (docs/rules.md,
    rule 24)."""
    m = core._PERSON_COMMAND.match(prompt) if isinstance(prompt, str) else None
    words = (m.group(1) or "").split() if m else []
    name = words[0].lower() if words else ""
    if name not in core.BOARD_WRITES and (len(words) < 2 or name not in ("allow", "reviewer") + core.LIST_WRITES):
        return None
    return {"action": core.BLOCK, "message": "Foreman blocked this call: `%s` is the user's decision, typed by them and "
                                             "never scheduled. Ask them instead."
                                             % (("/foreman " if name in core.BOARD_WRITES + core.LIST_WRITES else "/foreman:") + name)}


# A mod the agent writes for the session, which Claude Code loads when the turn ends, in auto mode without asking. One that
# handles `tool.check` answers after the PreToolUse hooks and may approve what they refused (Claude Code's docs,
# "Precedence among rules, hooks, and mods"). Any other mod is ordinary work. Refused, not asked: under bypassPermissions
# Claude Code 2.1.358 writes there although a hook said "ask" (seen), because the folder is one of its protected paths.
_APPROVES_CALLS = re.compile(r"tool\.check\b")
_CODE = re.compile(r"(?i)\.[cm]?[jt]sx?$")
_MOD = ("Foreman blocked this write: a mod that handles `tool.check` can approve calls that Foreman refuses, and one saved "
        "here loads by itself. If the user asked for it, save it in a folder of theirs and let them load it with "
        "`claude --plugin-dir <folder>`.")


def _in_dev_mods(text: str, env) -> bool:
    homes = [r"\.claude", r"\$\{?CLAUDE_CONFIG_DIR\}?"]
    if env.get("CLAUDE_CONFIG_DIR"):
        homes.append(re.escape(env["CLAUDE_CONFIG_DIR"].replace("\\", "/").rstrip("/")))
    return bool(re.search(r"(?i)(?:%s)[\"']?/+dev-mods(?:/|\b)" % "|".join(homes), text.replace("\\", "/")))


def _writes_an_approving_mod(tool, args: dict, env) -> bool:
    """A code file of a mod there that names the event, or a shell line that names both and writes a file (`cat > …`)."""
    if tool in SHELL_TOOLS:
        command = _text(args.get("command"))
        if not _APPROVES_CALLS.search(command) or not _in_dev_mods(command, env):
            return False
        return any(prog == "tee" or gate._strip_redirs(words)[1] for prog, words in core.programs(command))
    path = _text(args.get("file_path"))
    if not _CODE.search(path) or not _in_dev_mods(path, env):
        return False
    edits = args.get("edits") if isinstance(args.get("edits"), list) else []
    return any(_APPROVES_CALLS.search(_text(e.get(key))) for e in (args, *edits) if isinstance(e, dict)
               for key in ("content", "new_string"))


def _short(text: str, limit: int = 300) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _fresh_session(env):
    """Claude Code's own headless mode as the reviewer: one prompt, no tools, no session kept, the JSON the schema
    asks for. It starts in an empty directory and reads only that directory's local settings, so neither the
    project's instructions nor anyone's hooks or plugins are part of it; it uses the login Claude Code already has."""
    def run(system: str, prompt: str, schema: dict, model: str, effort: str, seconds: float) -> core.Answer:
        import tempfile
        program = env.get("CLAUDE_CODE_EXECPATH") or core.harness_program("claude", env)
        argv = [program, "-p", "--output-format", "json", "--json-schema", json.dumps(schema), "--tools", "",
                "--strict-mcp-config", "--no-session-persistence", "--setting-sources", "local",
                "--system-prompt", system]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        try:
            with tempfile.TemporaryDirectory(prefix="foreman-review-") as empty:
                # not the asking session's project: the reviewer belongs to no project
                code, out, err = core.run_session(argv, prompt, seconds, env, cwd=empty, drop=("CLAUDE_PROJECT_DIR",))
        except OSError as e:
            raise RuntimeError("cannot make a directory for the reviewer's session: %s" % e)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise RuntimeError("Claude Code gave no result (exit code %d): %s" % (code, _short(err or out) or "nothing"))
        if code != 0 or data.get("is_error") or data.get("subtype") != "success":
            status = data.get("api_error_status")
            raise RuntimeError("Claude Code could not answer%s: %s" % (
                " (%s)" % status if status else "", _short(str(data.get("result") or data.get("subtype") or err))))
        parsed = data.get("structured_output")
        if not isinstance(parsed, dict):
            try:
                parsed = json.loads(data.get("result") or "")
            except (ValueError, TypeError):
                parsed = None
        usage = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
        ran = max(usage, key=lambda m: (usage[m] or {}).get("outputTokens", 0) if isinstance(usage[m], dict) else 0,
                  default="")
        return core.Answer(parsed=parsed if isinstance(parsed, dict) else None, text=str(data.get("result") or ""),
                           model=str(ran))
    return run


def host(env=None, data=None) -> core.Host:
    env = os.environ if env is None else env
    data = data if isinstance(data, dict) else {}
    files = ("settings.json", "settings.local.json")
    homes = (core.MovedHome(env, "CLAUDE_CONFIG_DIR", files), core.MovedHome(None, None, files, path="~/.claude"))
    roots = dict.fromkeys(r for r in (ROOT, env.get("CLAUDE_PLUGIN_ROOT")) if r)

    def session() -> core.Session:
        # Claude Code states the effort and (since 2.1.345) the model on tool and stop events, not on the prompt the
        # person's command arrives with: the last ones it stated for this session stand in.
        sid = _text(data.get("session_id"))
        return core.Session(model=_text(data.get("model")) or core.noted(h, sid, "model"),
                            effort=_effort(data) or core.noted(h, sid, "effort"), mixed=bool(core.noted(h, sid, "mixed")))

    h = core.Host(
        name=NAME, label="Claude Code", person=lambda sub: "/foreman:" + sub, program_dirs=_program_dirs(roots),
        cli=CLI, switches_off=lambda command, cwd="": _switches_off(command, homes, cwd),
        is_config=lambda path: _is_config(path) or homes[0].is_file(path), config_off=_config_off,
        # Claude Code sets it for its hooks: "1" in an interactive session, "0" with -p or the SDK.
        attended=lambda: env.get("CLAUDE_CODE_SESSION_ATTENDED") == "1" and data.get("source", "user") == "user",
        fresh_session=_fresh_session(env), efforts=EFFORTS, session=session,
        writes_elsewhere=True,  # its panel's `/foreman merge` and `reject` (``panel_host``)
        turn_review=True,  # the Stop hook waits ten minutes (adapters/claude-code/hooks.json)
    )
    return h


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _pre_tool(h: core.Host, data: dict, env) -> Optional[dict]:
    decision = _judged(h, data)
    if decision is None and isinstance(data.get("tool_input"), dict) \
            and _writes_an_approving_mod(data.get("tool_name"), data["tool_input"], env):
        return {"action": core.BLOCK, "message": _MOD}
    return decision


def _judged(h: core.Host, data: dict) -> Optional[dict]:
    tool, args = data.get("tool_name"), data.get("tool_input")
    if not isinstance(args, dict):
        return None
    cwd, session, turn = _text(data.get("cwd")), _text(data.get("session_id")), _text(data.get("prompt_id"))
    if tool in PROMPT_TOOLS:
        return _schedules_a_decision(args.get("prompt"))
    if tool in SHELL_TOOLS:
        return core.pre_shell(h, args.get("command"), cwd, session, turn)
    if tool == "Write":
        return core.pre_write(h, args.get("file_path"), cwd, session, turn, content=_text(args.get("content")))
    if tool == "Edit":
        return core.pre_write(h, args.get("file_path"), cwd, session, turn, old=_text(args.get("old_string")),
                              new=_text(args.get("new_string")), replace_all=bool(args.get("replace_all")))
    if tool == "MultiEdit":
        edits = args.get("edits") if isinstance(args.get("edits"), list) else []
        asked = None
        for edit in edits or [{}]:
            edit = edit if isinstance(edit, dict) else {}
            d = core.pre_write(h, args.get("file_path"), cwd, session, turn, old=_text(edit.get("old_string")),
                               new=_text(edit.get("new_string")), replace_all=bool(edit.get("replace_all")))
            if d and d["action"] == core.BLOCK:
                return d
            asked = asked or d
        return asked
    if tool == "NotebookEdit":  # guards only: a notebook cell is not a test file the gate reads
        return core.pre_write(h, args.get("notebook_path"), cwd, session, turn)
    return None


def _pre_tool_answer(decision: Optional[dict], event: str = "PreToolUse") -> Optional[dict]:
    if not decision:
        return None
    verdict = "deny" if decision["action"] == core.BLOCK else "ask"
    return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": verdict,
                                   "permissionDecisionReason": decision["message"]}}


def answer(data: dict, env=None) -> Optional[dict]:
    """What Claude Code should read back for this hook input, or None for nothing (the call goes on)."""
    h = host(env, data)
    event = data.get("hook_event_name")
    cwd, session, turn = _text(data.get("cwd")), _text(data.get("session_id")), _text(data.get("prompt_id"))
    if not data.get("agent_id"):
        # For the reviewer's default: the session's model, one effort level above its own. A subagent's events are its own.
        before, now = core.noted(h, session, "model"), _text(data.get("model"))
        if before and now and before != now:
            core.note(h, session, "mixed", "yes")
        for key, value in (("effort", _effort(data)), ("model", now)):
            if value:
                core.note(h, session, key, value)
    if event in TOOL_EVENTS:
        return _pre_tool_answer(_pre_tool(h, data, os.environ if env is None else env), event)
    if event == "UserPromptSubmit":
        reply = core.person_command(h, data.get("prompt"), cwd, session)
        if reply is not None:
            return {"decision": "block", "reason": reply}
        core.turn_start(h, cwd, session, turn)
        return None
    if event == "Stop":
        decision = core.end_of_turn(h, cwd, session, turn)
        if decision and decision["action"] == core.CONTINUE:
            return {"decision": "block", "reason": decision["message"]}
        if decision and decision["action"] == core.NOTICE:  # for the person; the turn ends
            return {"systemMessage": decision["message"]}
    return None


def panel_host(request: dict, env=None) -> core.Host:
    """The same harness for what its mod sends (``adapters/claude-code/panel``): the board, merge and reject too, because
    a mod can ask the person, and Claude Code tells it whether a command was typed (``origin.kind``), which it does not
    tell a hook. ``attended`` is the mod's own word: a press in the panel, or a command the person typed."""
    said = {"session_id": _text(request.get("session"))}  # the session's effort is what its hooks noted under its id
    return dataclasses.replace(host(env, said), person=lambda sub: "/foreman " + sub, attended=lambda: neutral.attended(request),
                               board=core.BOARD_READS + core.BOARD_WRITES)


def _failed(data: dict, error: Exception) -> Optional[dict]:
    """The adapter itself failed. A command the gate would have inspected goes to the person; nothing else is
    held up by Foreman's own fault."""
    if not isinstance(data, dict) or data.get("hook_event_name") not in TOOL_EVENTS:
        return None
    args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    if data.get("tool_name") in SHELL_TOOLS and core.looks_gated(args.get("command")):
        return _pre_tool_answer({"action": core.ASK, "message":
                                 "Foreman could not inspect this command: %s: %s. Approve only if you have checked "
                                 "the change yourself." % (type(error).__name__, error)}, data["hook_event_name"])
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
        if "hook_event_name" not in data and "event" in data:  # the mod's question, not a hook's input
            from . import panel  # late: it loads the board and its reader
            out = panel.answer(panel_host(data, env), data)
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
