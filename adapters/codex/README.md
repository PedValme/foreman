# Foreman for Codex

Under construction: still being tested, not published.

Needs Python 3.9 or newer as `python3`, and git. Outside Hermes, Foreman keeps its state (what waits for you,
each session's turn) in `~/.foreman`.

## Install it as a plugin

The repository is a Codex marketplace named `foreman-gate` holding the plugin `foreman`
(`.codex-plugin/plugin.json`, whose hooks are `plugin-hooks.json` in this folder):

```
codex plugin marketplace add PedValme/foreman
codex plugin add foreman@foreman-gate
```

Then open Codex and trust Foreman's hooks with `/hooks`: Codex skips a plugin's hooks until you review them (its
documentation), and again after an update that changes them.

Seen on Codex CLI 0.171.0 with a temporary `CODEX_HOME`, from a copy of this repository served as a git remote on
the machine itself: "Added marketplace `foreman-gate`", "Added plugin `foreman` from marketplace `foreman-gate`",
copied to `plugins/cache/foreman-gate/foreman/0.1.0`, and `codex plugin list` showed it "installed, enabled". With
the trust step skipped for that one run (`codex exec --dangerously-bypass-hook-trust`), the prompt `foreman help`
was blocked before any model turn (no tokens used), so the plugin's `UserPromptSubmit` hook ran with Codex's
dialect. The `owner/repo` form was run against GitHub too: `codex plugin marketplace add PedValme/foreman` added
the marketplace `foreman-gate`, `codex plugin add foreman@foreman-gate` installed it with its own `.codex-plugin`
manifest, and `codex plugin list` showed it "installed, enabled". The trust step with `/hooks` and the gate on a
real tool call were not tried.

Why `.codex-plugin/`: Codex 0.171.0 also reads Claude Code's `.claude-plugin/marketplace.json` and `plugin.json`
(that is how the marketplace above is found). Without `.codex-plugin/plugin.json` it installed the plugin from
Claude Code's manifest and ran Claude Code's hooks, the wrong dialect (seen: `/foreman:help` was blocked as a
command); with it, Codex takes `.codex-plugin`. Removing the marketplace (`codex plugin marketplace remove
foreman-gate`) left the installed plugin and its hooks working (seen).

## Try it from a clone, or install it by hand

Nothing is installed and nothing under `~/.codex` changes: the hooks are given for one session on the command line.
From the repository you want to work in:

```
FOREMAN=/path/to/foreman
HOOK="python3 -I $FOREMAN/adapters/hook.py codex || exit 1"
codex --dangerously-bypass-hook-trust \
  -c "hooks.PreToolUse=[{matcher=\"^(Bash|apply_patch|Edit|Write)\$\",hooks=[{type=\"command\",command=\"$HOOK\",timeout=30}]}]" \
  -c "hooks.UserPromptSubmit=[{hooks=[{type=\"command\",command=\"$HOOK\",timeout=600}]}]" \
  -c "hooks.Stop=[{hooks=[{type=\"command\",command=\"$HOOK\",timeout=600}]}]"
```

The same flags work with `codex exec`. `--dangerously-bypass-hook-trust` is there because Codex runs a hook only
after you trust it, by its hash, and a hook given with `-c` has no stored trust. The path must have no spaces.

To keep it, put `hooks.json` from this folder in `~/.codex/` (every repository) or in a trusted project's `.codex/`
(next to a `config.toml`, which Codex requires), with `/path/to/foreman` replaced, and trust the hooks once with
`/hooks` in Codex. If that file already has hooks, add Foreman's entries to them.

Use a clone you are not working in: Foreman keeps the agent out of its own code (`adapters/`, `plugin/`,
`.claude-plugin/` of the clone it runs from).

## What it does

Seen in real `codex exec` sessions on Codex CLI 0.171.0 (macOS), in `--dangerously-bypass-approvals-and-sandbox` and
in `-s workspace-write`:

- **Before the agent's shell command.** `git commit`, `git push` and `gh pr create` are inspected (the real diff, not
  the command text) and refused with the file and line when the change skips, deletes or moves tests, edits what the
  check runs, bypasses hooks or carries a secret. An agent-run `gh pr merge` is always refused.
  The command is inspected where it runs: when the model gives the shell tool a working directory, Codex 0.171.0
  hands the hook that directory as its `cwd` and no `workdir` in the tool's input (measured); a `workdir` that does
  come in the input is used instead.
- **Before a patch.** An `apply_patch` that switches off a test is refused. So is one typed in the shell (seen on 0.180:
  `cd nested && apply_patch <<…`): Codex hands Foreman that patch with the directory it applies to.
- **Before the agent finishes.** A turn in which the agent changed the working tree and left one of those in it is
  sent back once with what to undo. A turn that only talked is never sent back.
- **Your commands**, typed as a prompt and answered by the hook with no model turn: `foreman`,
  `foreman status [path]`, `foreman allow`, `foreman help`, and the review's (below): `foreman review [target]
  [--fresh]`, `foreman reviewer` (shows who reviews). A prompt that is exactly one of these lines (a leading
  `/` is accepted) is taken as a command; any other prompt, `foreman status looks wrong, why?` included, goes to the
  model. They are plain words, not `/foreman`, because Codex's interactive prompt refuses a slash command it does not
  know before any hook runs (read in Codex's program, not seen).
- **What only you can decide is asked in Codex's own dialog.** `foreman allow [--deny] <id>`, `foreman merge [pr]`,
  `foreman reject <pr> [--close] [note]` and `foreman reviewer <model> [effort]` do nothing until you accept them there
  (`foreman reviewer choose` lists Codex's own models and their efforts to pick from): a prompt does not show who
  typed it, and the dialog only you can answer. A merge shows the commit, the CI and what the stored review of that diff found, or that there
  is none, with **Review first** and, over a block, **Merge anyway**; it never waits for a reviewer by itself; a rejection,
  the comment it posts. The first option is always the one that does nothing, but for the choice of a repository.
- **The status line** counts decisions across repositories from local files, including ready open pull requests even
  with failing CI. Confirm `foreman later <pr>` in the dialog for **Not now** until the pull request changes, or
  `foreman later <pr> --undo` to put it back. Neither changes the gate. The badge never asks GitHub. Opening the board
  asks GitHub through your own `gh`. Codex lets nothing draw a panel, so `foreman status` says it as text: how many things
  wait, each of them, and how many are blocked, in progress or finished; `foreman pipeline <blocked|moving|later|history|trials>`
  lists one. `foreman trials on` marks this repository as for trials (counted nowhere, the same gate) and
  `foreman unfollow <owner/name>` leaves one that GitHub does not find, both confirmed in the dialog.
- **A notice on this computer** when a turn leaves something new waiting for you, off until `foreman notify on` (`off` stops it).
- **The board**: `foreman` alone, `foreman verdict [pr|branch]`, `pipeline`, `prs`, `issues` and `use [path|n]`.

When Foreman must ask you (it could not read a command, or the working directory does not exist), the same dialog asks
whether the agent may run it. Esc, or no answer in nine minutes, refuses the call.

The dialog comes from a small server of Foreman's that the plugin starts (`mcp.json`, `foreman_hosts/codex_dialog.py`;
[why](../../docs/decisions/0015.md)). Without it (hooks installed by hand) the four commands above say so and do nothing,
and a call that needs you is refused with the reason. With approvals off or full access Codex's terminal answers no by itself, so to
decide there, use a session that asks for approval (`-a on-request`). `codex exec` has nobody to ask.

The plugin also gives the agent one tool, `foreman_check` (the verdict as JSON; it only reads), and Codex a status line you can
choose in `/statusline`, **Foreman: what waits for you**. It replaces Codex's own line, and keeps the model and the folder.

Seen on Codex CLI 0.180.0 with the plugin installed in a temporary `CODEX_HOME` and a stand-in for the model: the board, an
exception allowed in the dialog, a push Foreman could not read asked about and refused, and the status line. The dialog itself:
drawn with approvals on request and with `approvals_reviewer = "auto_review"`, declined by Codex with `-a never` and with full
access, cancelled by `codex exec`. And on throwaway pull requests of the demo repository, a merge (reviewed by `gpt-6-luna`, asked with
its commit, merged by squash) and a rejection with a note that closed the pull request. The reviewer
chosen from the list was seen too. Not seen: the desktop app.

The review at the end of every turn is off unless you turn it on, with `foreman reviewer every-turn on` (or in Foreman's
`config.json`, `{"each_turn": {"codex": true}}`; `foreman reviewer` shows whether it is on): then a turn that changed code
and passed the gate is reviewed before it ends, and a verified BLOCKING or HIGH finding sends the agent back with
it. The `Stop` hook waits up to ten minutes for it. Seen on Codex 0.172.0 (`codex exec`, the hooks given with
`-c`): in a turn that left an assertion loosened from an exact value to "is true" in the working tree, the review
(the session's own model) found it and the `Stop` hook sent the agent back with the finding.

## The review

`foreman review [pull request|branch] [--fresh]`, typed as a prompt like your other commands, has Foreman start a
fresh `codex exec` session that did not write the code. It reads the diff and answers one JSON object; Foreman checks
that every finding quotes a line of the diff, prints a verdict (PASS, CONCERNS or BLOCK), and keeps the result. The
same diff by the same reviewer is never sent twice (`--fresh` asks again). It is advice: it grants, merges and
unblocks nothing, and Foreman's own gate decides what it decides without it.

The session is `codex exec --ephemeral --ignore-user-config --sandbox read-only`, started by Foreman in an empty
temporary directory, with the diff on standard input and Foreman's fixed rules as its instructions
(`-c model_instructions_file=<file>`; the diff never goes in that file). Codex's read-only sandbox blocks writes and
the network, not reads, so what the session can reach is decided by its tools. Foreman switches off what Codex lets it
(`--disable shell_tool unified_exec view_image apps plugins image_generation multi_agent multi_agent_v2` and
`-c web_search="disabled"`); the names were checked to exist on 0.171.0.

What was found, by `codex debug prompt-input` with an empty Codex home (it calls no model): by default Codex declares a
JavaScript `exec` tool whose nested tools include `exec_command`, `write_stdin`, `view_image`, `apply_patch` and the
MCP resource tools; with the switches above `exec_command`, `write_stdin` and `view_image` are gone from that list.
Still declared: `apply_patch` (it writes, and the read-only sandbox is what stops it; not tried), the MCP resource
readers (with `--ignore-user-config` and an empty directory no MCP server is configured, so they have nothing to
read), a clock, `request_user_input` and the sub-agent tools (the last two have no one to ask, and there is no
switch for them that took effect in that list). Not shown by that command, so not verified: the web search tool and
anything the login adds (apps, connectors); they are switched off by the flags above but a real session's tool list
was not read. Measured with a real session, before the extra switches: with the shell on, a session asked to read a
file outside its directory did; with the first three off it said it had no tool to do so.
Codex's login is the one you already have.

Who started it is not fully known. `foreman review` is a prompt, and nothing Codex tells its hooks was shown to
separate your own prompt from one the agent writes for a subagent, so a review the agent asked for in that way
cannot be told from yours. What it can do is small: it costs a model call and shows a verdict, which is advice.

**Who reviews** is shown by `foreman reviewer`, and changed with `foreman reviewer <model> [effort]` or, from a
list of the models your own Codex has, `foreman reviewer choose`, both confirmed in the dialog. The review runs without your
`config.toml`, so it cannot use a model only your configuration adds. Without Foreman's server you set it yourself in `config.json` in Foreman's state directory (`~/.foreman/config.json`), in this
shape (either field may be left out):

```
{"reviewer": {"codex": {"model": "gpt-6-luna", "effort": "medium"}}}
```

With nothing chosen it is the model this session runs on (the hook input names it), in a clean context and no more:
not another model, and the review says so in plain words. For an independent look, choose another. Effort levels,
lowest first, are the ones in Codex 0.171.0's own model catalog (`codex debug models --bundled`): `low`, `medium`,
`high`, `xhigh`, `max`, `ultra`. Not every model takes every level (the catalog gives `gpt-5.5` up to `xhigh`);
Codex refuses one the model lacks and the review says why.

Seen on Codex CLI 0.171.0 (macOS) with `gpt-6-luna` at `low`, in a throwaway repository: an `assertEqual` loosened to
`assertTrue` came back as BLOCKED, with the new line quoted as evidence. The second `foreman review` printed the
stored result and called no model. A review took about 8 seconds.

Limits in Codex:

- **`codex exec` shows nothing of a blocked prompt's reason**, and a review is a blocked prompt. In `codex exec` the
  review runs, but you read it only in the file it saves (`~/.foreman/reviews/`, the path is the last line of the
  result), not on screen. Use the interactive terminal. Not seen: the desktop app.
- **The session's effort is not known.** Codex's hook input names the session's model (`model`) and no effort, so the
  default reviewer is not raised a level above the session as it is in Claude Code, and the review says so.
- **Codex does not say which model answered**, so the review names the one you chose, or none.
- **The reviewer is not fully clean.** `--ignore-user-config` skips your `config.toml`, but Codex still loads your
  global instructions file from its home, and the reviewer sees it. Every review in Codex says so under its
  "Reviewer:" line, with the tools that could not be switched off.
  Neither `-c project_doc_max_bytes=0` (it only silenced the warning) nor `-c model_instructions_file=` (the warning
  and the global file stayed) removed it. The file is not Foreman's, and the session has no tool to act on it.
- **It takes as long as the model takes**, up to 3 minutes (retries included). Meanwhile Codex's terminal shows
  "Foreman is working", and on 0.180.0 the seconds too (seen with the plugin installed); the hook's timeout above is 600 seconds for that. A rate limit (429) or a server error (5xx) is retried by the review.

## Limits to know

- **In `codex exec`, Codex does not print a blocked prompt's reason.** `foreman status` there is answered and the
  model never runs, but you see only `hook: UserPromptSubmit Blocked`. Use the interactive terminal for your
  commands. Not seen yet: the desktop app.
- **A command typed into a running interactive shell skips the gate.** Codex's documentation says `write_stdin` (the
  agent typing into a shell it started with a terminal) does not run `PreToolUse` again. Not tried here: the models
  asked to do it declined. The commit gate in CI still sees what it commits.
- **Subagents**: a subagent's commit that skips a test is refused (seen on 0.180). By Codex's source their hooks name the
  parent's session, so what needs you is asked in the parent's terminal (read, not seen).
- **One session open in two terminals** (seen on 0.180, hooks trusted): the question appears in both and an answer in either
  one settles it; the other keeps showing its form until you close it.
- **`--dangerously-bypass-hook-trust` is for trying it only.** With it, a session that Codex says "is open in another app" and
  you then take over with `r` runs without any hook, Foreman's included: a `git commit` went unread (seen on 0.180). With the
  hooks trusted in Codex's own review this did not happen: Codex shares the session instead.
- **The end-of-turn check reads the repositories Foreman saw files written in**, and the one each shell call started
  in, not one a shell command entered with `cd`: what is left there is read when it is committed or pushed.
- **The review at the end of every turn reads one repository per turn**, the first; a change in a second one is
  reviewed when you ask.
- **After a turn you interrupted** (or typed into), the next one also checks what that one left, and what you changed
  yourself in between may be taken for the agent's.
- The gate runs on the agent's own machine. The independent control is still the required check in CI
  (`examples/foreman-check.yml`). Codex's own documentation calls hooks "a useful guardrail, not a complete
  enforcement boundary".
- Foreman's hooks and state are files. The adapter refuses what names them (its installation, `~/.foreman`, Codex's
  `config.toml`, `hooks.json` or `requirements.toml` rewritten to switch hooks off or drop Foreman's (also in a
  home moved with `CODEX_HOME` given as an absolute path),
  `codex features disable hooks`, its entry point run by hand), which stops the plain attempt, not a disguised one.
- When the hook cannot run at all (no `python3` on the PATH, a Python older than 3.9, a damaged installation), it
  fails as any hook error does: Codex reports it and goes on without the gate (`|| exit 1` keeps it from being read
  as a refusal of every call; Codex's `onFailure: "block"` has no condition, so it would stop every command, not only git's
  and gh's). On Windows this is what happens when `python3` is only the store's shortcut (seen): check `python3 --version`
  first. When the hook runs and cannot inspect a commit, push or pull request, the call is
  refused.
