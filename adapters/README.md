# Foreman's adapters

> **Under construction.** Foreman is released for Hermes Agent. These adapters are work in progress: still being
> tested, in no store, and they can change or be withdrawn.

Foreman's gate lives in `plugin/foreman/`, the Hermes Agent plugin. An adapter brings that same gate to another
harness: it translates what the harness sends into the gate's calls and the gate's answer into what the harness
understands. It adds no rule and loosens none (docs/rules.md, rules 22 to 26).

| Path | What it is |
|---|---|
| `hook.py` | The one entry point: `python3 -I adapters/hook.py <host>`, the harness's JSON on standard input |
| `foreman_hosts/core.py` | The host-neutral half: shell command, write, turn start, end of turn, the person's command |
| `foreman_hosts/hosts.py` | The harnesses there is an adapter for, and the module of each |
| `foreman_hosts/claude_code.py`, `codex.py` | The dialects of the harnesses that run a command hook with JSON |
| `foreman_hosts/neutral.py` | The request and answer for a harness whose extension is code (pi, OpenCode) |
| `foreman_hosts/reviewer.py` | The review outside Hermes: a fresh session of the harness, and who it is |
| `foreman_hosts/standin.py` | The board outside Hermes: `plugin/foreman/board.py` on a stand-in for Hermes's context |
| `foreman_hosts/pi.py`, `opencode.py` | The dialects of those two: their guards and their words |
| `foreman_hosts/panel.py` | What a panel shows and does (Claude Code, pi, OpenCode): the Hermes pane's own functions, one answer per run |
| `shared/panel.ts` | The panel of pi and OpenCode, without its drawing: what is on it, its keys, what is running |
| `claude-code/` | Claude Code's hooks, commands and panel (`panel/register.tsx`), named by `.claude-plugin/plugin.json` at the repository root |
| `codex/` | Codex's `hooks.json` (installed by hand), `plugin-hooks.json` and `mcp.json` (named by `.codex-plugin/plugin.json` at the repository root) and its [README](codex/README.md) |
| `foreman_hosts/codex_dialog.py` | Codex's dialog: the server Codex's plugin starts, and how a hook asks through it |
| `shared/check.ts` | `foreman_check`, the agent's one tool, for Claude Code, pi and OpenCode (Codex's is in `codex_dialog.py`) |
| `pi/` | pi's extension (`foreman.ts`), how it draws the panel (`panel.ts`) and its [README](pi/README.md) |
| `opencode/` | OpenCode's plugin: its server part (`foreman.ts`, `server.ts`), its TUI part (`tui.ts`, and `panel.tsx`, which draws the panel) and its [README](opencode/README.md) |

A new harness is one dialect module (its `core.Host` and a `main`), its own folder here with what the harness loads,
and its tests. A harness that runs a command hook with JSON reads `claude_code.py` as its model; one whose extension
is code sends `neutral.py`'s requests from the thinnest extension the harness allows.

Needs Python 3.9 or newer as `python3`, and git. No other dependency. Outside Hermes, Foreman keeps its state
(what you allowed, each session's turn) in `~/.foreman`.

**On Windows** check that `python3 --version` answers: an installation of Python may bring `python` and `py` only, and the
`python3` Windows itself puts on the PATH is a shortcut to its store that runs nothing. Seen on Windows 11 with Claude Code
2.1.358, Codex 0.180.0, pi 1.11.0 and OpenCode 2.6.7 (one session each without a terminal, with a stand-in for the model):
with a working `python3`, a commit that deleted a test was refused and the agent was sent back at the end of its turn, in the
four; with the shortcut alone, Claude Code, pi and OpenCode held the commit and said why, and **Codex went on without the
gate**, its hooks marked as failed. Not seen there: the panels, the questions to a person, the reviewer.

## The four harnesses side by side

None is published yet. Each was seen in real sessions on macOS (Claude Code 2.1.331, Codex CLI 0.171.0, pi 1.5.0,
OpenCode 2.3.2), and the gate and the review at the end of the turn again on Claude Code 2.1.358, Codex CLI 0.180.0, pi
1.11.0 and 1.12.0, and OpenCode 2.6.7 and 2.7.0, with a stand-in for the model; each harness's own README says exactly what was seen, what was only read, and its limits.

## Install from the repository

The public name is `foreman-gate` everywhere it is installed; `foreman` stays as the command and the plugin's own
name. The repository root is the package: `package.json` (pi and OpenCode), `.claude-plugin/` (Claude Code's
marketplace and plugin) and `.codex-plugin/` (Codex's plugin, in the same marketplace).

| Harness | Install from git |
|---|---|
| Claude Code | `claude plugin marketplace add PedValme/foreman`, then `claude plugin install foreman@foreman-gate` |
| Codex | `codex plugin marketplace add PedValme/foreman`, then `codex plugin add foreman@foreman-gate`, then trust its hooks with `/hooks` in Codex |
| pi | `pi install git:github.com/PedValme/foreman` (`-l` for one project) |
| OpenCode 2 (`@opencode/cli`) | `opencode plugin add git+https://github.com/PedValme/foreman.git` |

OpenCode 1.x (the `opencode-ai` package) does not load the plugin and says so only in its log: nothing is checked there.

Seen on macOS on 2026-11-24 (Claude Code 2.1.332, Codex CLI 0.171.0, pi 1.5.0, OpenCode 2.3.2), each in a
temporary configuration directory, from a copy of this repository served as a git remote on the machine itself
(the same commands with that URL in place of GitHub's; nothing was pushed): each harness cloned it, installed it
and listed it; pi answered `/foreman help` and `/foreman` with no model turn; OpenCode's TUI showed both parts
(`/foreman help` and the board in its dialog); Codex blocked the prompt `foreman help` before any model turn,
with its own dialect. Claude Code was not started (a session needs a login). Then, with these files on GitHub, the
commands as written above were run against it, again into temporary configuration directories: pi installed and
listed `git:github.com/PedValme/foreman` and answered `/foreman help`; Claude Code added the marketplace
`foreman-gate` and installed `foreman@foreman-gate`; Codex added the marketplace and listed the plugin "installed,
enabled"; OpenCode installed `git+https://github.com/PedValme/foreman.git` into its package cache as
`foreman-gate`. Each harness's README has the details.

| | Claude Code | Codex | pi | OpenCode 2 |
|---|---|---|---|---|
| A rigged commit, push or pull request; an agent-run merge (unless the base names [an external check](../plugin/README.md#letting-the-agent-merge-under-an-external-check)) | refused | refused | refused | refused |
| A write that switches off a test | `Write`, `Edit` | `apply_patch` | `write`, `edit` | `write`, `edit`, `patch` |
| The agent's edit of a Hermes home's `config.yaml` | refused | refused | refused | refused |
| A turn that left one behind is sent back once | `Stop` | `Stop` | `agent_before_settle` | `experimental.idle` |
| The verdict as a tool of the agent's, which only reads | `mcp__foreman__foreman_check` (its mod's) | `foreman_check` | `foreman_check` | `foreman_check` |
| Your commands, no model turn | `/foreman status` (`/foreman:status` where mods are off) | `foreman status` as a prompt | `/foreman status` | `/foreman status` (TUI, apps) |
| The board (`/foreman`, `verdict`, `pipeline`, `prs`, `issues`, `use`) | yes: `/foreman` opens the panel, and the rest answer in the chat | yes: `foreman` | yes: `/foreman` opens the panel in the terminal, and the rest answer in the chat | yes: in the TUI (its TUI part) `/foreman` opens the panel and the rest answer in a dialog; as an error notice elsewhere |
| Merge and reject with reasons (`/foreman merge`, `reject`) | in the panel, confirmed on a card | confirmed in Codex's dialog | typed or from the panel, confirmed in pi's selector | in the TUI only (its TUI part), typed or from the panel, confirmed in its select dialog |
| Allowing a marked finding | typed in an interactive session | confirmed in Codex's dialog | at pi's interface | confirmed in a TUI dialog; elsewhere, approved in OpenCode's permission prompt |
| When Foreman must ask you | the permission prompt | Codex's dialog | pi's dialog | the permission prompt |
| With nobody attending | refused | refused | refused | refused |
| To try it from a clone | `claude --plugin-dir` | `codex -c hooks.…` | `pi -e` | a link in `.opencode/plugins` (to the folder, for the TUI part) |

`foreman_check` lets the agent read the verdict before it tries to commit, instead of finding out by being refused. It answers for
the folder it names, or the session's, never for another repository: a folder that is not there, or in none, is an error. Seen
with a stand-in for the model on Claude Code 2.1.357, pi 1.11.0 and OpenCode 2.3.2 and 2.6.7: offered, called, and its answer read. The review
is not a tool here: Foreman starts it when you ask, never the agent that wrote the code.

The same everywhere: the gate is the Hermes plugin's, on the agent's own machine, so the independent control stays
the required check in CI (`examples/foreman-check.yml`); Foreman's hooks and state are files, guarded against the
plain attempt and not a disguised one.

## The board, on pi and OpenCode

`/foreman` alone is the board there, as in Hermes, wherever it is answered in text (`pi -p`, OpenCode's server command); in
pi's terminal and in OpenCode's TUI it opens the panel instead (next section). The board: the branch and its verdict, the open pull requests and the
issues they close, each change's stages. With it come `verdict [pr|branch]`, `pipeline`, `prs`, `issues` and `use`
(pin the repository for the conversation). It is `plugin/foreman/board.py` as it is, run on a stand-in for Hermes's
context (`foreman_hosts/standin.py`). When a command needs you to choose (which repository), Foreman's program
cannot ask, because it answers one request and ends: it answers with the question, the harness's extension shows it
in its own dialog and sends the command again with your pick (`neutral.py`, "question"). pi has that dialog, and so
has OpenCode's TUI through Foreman's TUI part (`opencode/tui.ts`); OpenCode's server command has none, so there the
command prints the list and what to type. Seen on pi 1.5.0 in real sessions: without a model turn (`pi -p
"/foreman"`, `verdict`, `pipeline`, `use`), on a repository without a GitHub remote and on one with ten open pull
requests. Seen in OpenCode 2.3.2's TUI: the board of the demo repository (eight open pull requests) in a dialog, and
`use` in its select dialog. Claude Code has it as a panel (below). In Codex it is a prompt, `foreman`.

## What waits for you

The number counts your decisions across repositories, even beyond the rows shown. It includes exceptions and ready open
pull requests even when nobody asked you to merge. The first line says what Foreman could not check. Failing CI is a
warning. It changes neither the count nor the gate. **Not now** takes a ready pull request out of the number until its
commit or base changes. **Put back** restores it. Neither changes the pull request, the review or the gate.

What is not your turn is one folded line each, of every repository, with why each change is there: put off, blocked, in progress,
history (who ended it, and where) and trials. A repository you try things in is marked with `/foreman trials on` or its button: it
counts nowhere and its gate is the same. One that GitHub does not find can be left (**Stop following**, `/foreman unfollow <owner/name>`);
it is followed again when an agent works there. Both are yours alone: the agent that types them is blocked
([why](../docs/decisions/0018.md)).

Opening or refreshing the panel and finishing a turn with it open ask GitHub through your own `gh`. With it closed,
session start and the end of a turn read local files only. A pull request that was already ready when GitHub first
answered for its repository counts, and no notice tells it as new.

## The panel, on pi and in OpenCode's TUI

`/foreman` opens it: what waits for you in any repository, this branch's verdict, the open pull requests, and each change with
its reasons, its review and what is missing before it can merge. The arrows choose, `enter` opens, and one letter does the rest
(`m` merge, `r` reject, `l` Not now or Put back, `a` allow, `n` do not allow, `v` review, `s` who reviews, and on a line of a
folded list `t`, for trials or not); the keys of the moment are always on it, and in
OpenCode they can be clicked. No letter merges, posts or allows by itself: these actions, `l` and `t` are each asked
first in the harness's own dialog, which starts on "Cancel". On the reviewer's page `c` lists your own models (pi's: those
it has a login for, or your short list; OpenCode's: those it offers you) to pick who reviews, with its effort or variant, and the
other letters save the setting they name. A model that only an extension, a plugin or a project's settings bring is listed too, and
the review cannot load it: its session starts without them, and says so when it runs. While something waits, pi keeps up to four lines of it above the prompt and one in the footer, and OpenCode
a section in its sidebar and a word under the prompt. What is running is counted there in seconds, one thing at a time, and when
a merge's question comes after you went on to something else, a notice says so and the question waits first in the panel.

The two share one panel (`shared/panel.ts`) and each draws it (`pi/panel.ts`, `opencode/panel.tsx`); every answer and every action
is `foreman_hosts/panel.py`, as in Claude Code ([why](../docs/decisions/0016.md)). It reads your repository with git, and GitHub
with your own `gh` [while the panel is open](#what-waits-for-you). If it cannot load, the commands
work as before.

Seen on pi 1.11.0 and OpenCode 2.6.7 (and, opened only, OpenCode 2.3.2), in a terminal on macOS: with the demo repository's real
pull requests, the panel, a change, the reviewer's page and a rejection's form with its note, cancelled at the last question; in pi, an
exception allowed, which OpenCode's panel then stopped listing; on throwaway
pull requests, from each of the two panels, a merge (reviewed, confirmed, merged by squash) and a rejection with a note that closed
its pull request, posted word for word as the form showed it; in OpenCode, "do not allow", and a review that could not run, said in
the merge's question; and with a stand-in for the model, the notice at the end of a turn that left something for you.
A notice of the computer's own when something new waits for you is off until you turn it on: `n` on the reviewer's page, or
`/foreman notify on` (`foreman notify on` in Codex, confirmed in its dialog; in Claude Code it is in `/config`). It says "1 waiting
for you" and nothing of the repository. macOS and Linux with `notify-send`; not on Windows yet. Turning it on shows one, so you
see whether your system lets it.
Seen on macOS: turned on from pi's panel and in Codex's dialog, and sent when a turn in pi (with a stand-in for the model) left an
exception to decide, and the same in OpenCode, at the end of a Codex turn and in Claude Code 2.1.358. Claude Code sends its own
through the terminal: by itself in Ghostty; in Apple's Terminal nothing until Claude Code's notification channel is the
terminal bell, which is then a bell and no text.

The reviewer picked from the list, with its thinking level in pi and its variant in OpenCode, was seen with made-up models.

## Merge and reject, on pi and in OpenCode's TUI

The merge as it is now was seen in the four, in a terminal on macOS with stand-ins for the model, the reviewer and GitHub (Claude Code
2.1.358, Codex 0.180.0, pi 1.12.0, OpenCode 2.7.0): the question with no review stored, **Review first**, the question again with
the block's findings, starting on Cancel (in Claude Code, a card whose first button is Cancel), and **Merge anyway**, which merged the commit shown; on pi and OpenCode also Cancel, which
merged nothing. So was the agent's own merge under an external check, without a terminal: typed in other words it was
refused with the command to type; that command was refused while the check had not ended, and merged once it was green.

`/foreman merge <pr>` and `/foreman reject <pr> [--close] [note]` are the board's own commands too, and they write
to GitHub as you. What Hermes gives the board for that is its terminal tool behind its approval; here it is
Foreman's own `gh` process (no shell, gh's own login, only `gh pr merge`, `gh pr comment` and `gh pr close`),
started only for a command you typed with you at the session. With nobody attending they do nothing, whatever the
command says; the agent's own `gh pr merge` stays refused by the gate, and so does a nested harness started from
the agent's shell to type `/foreman merge`.

A merge goes as in Hermes: the verdict must be CLEAN and GitHub must call the pull request mergeable (neither can
be overridden); then you confirm in the harness's dialog, and GitHub merges exactly the commit Foreman inspected
(`--match-head-commit`) or nothing. A merge starts no reviewer and waits for none ([0020](../docs/decisions/0020.md)): the dialog shows
the stored review of that exact diff (the one `review <pr>` made), or says that there is none and offers **Review first**, which
starts the fresh session that `review` uses and then asks about the merge again with its result. When the review blocks, the
dialog shows each finding and starts on Cancel; **Merge anyway** is your answer about that commit and that review, it is recorded, and `--yes` does not cover it.
Because Foreman's program answers one request and ends, the command runs twice,
once to ask and once with your answer: the second run computes the verdict again and reads the stored review, and
your answer counts only if the question is still the same one (the same commit, the same CI state, the same review). So each merge leaves its gate, review and "waiting for your decision" lines twice in `/foreman pipeline`. A "no", or
a dialog you close, answers at once: nothing is computed again and no review is started.

Seen on pi 1.5.0 in its terminal UI, on throwaway pull requests of the demo repository, when a merge still made the review itself (what
"reviewed" means below): `/foreman merge 19` reviewed
it, asked in pi's selector with the commit and the command it would run, and merged it by squash; `/foreman reject
20 --close <note>` asked first (closing the selector with Escape posted nothing), then posted the reasons signed
"from pi" and closed it; with `-p` both answered "nobody is attending" and did nothing.

In OpenCode they live in its TUI only: a TUI plugin's slash command runs in the TUI process for what a person typed
at its prompt, and no auto-approve mode answers its dialogs, while OpenCode's server command cannot tell a person
from the HTTP API, the SDK or `opencode api`; through it both answer "nobody is attending". Seen in OpenCode 2.3.2's
TUI on the demo repository: `/foreman reject 3 --close` asked in the select dialog (closed with Escape: nothing
posted), `/foreman merge 3` refused a BLOCKED pull request before any review, and through the server command
`/foreman merge 7` answered "nobody is attending". And a merge carried out to the end: `/foreman merge 21` on a
throwaway pull request reviewed it (PASS, by OpenCode's default model, said as such), asked in the select dialog and
merged it by squash. A rejection carried out to the end was only tested, with a fake `gh`
(`tests/test_hosts_opencode_tui.py`); see [opencode/README.md](opencode/README.md).

## The review in the four

Outside Hermes the review is a fresh session of the harness itself, started by Foreman and never by the agent that
wrote the code (`foreman_hosts/reviewer.py`): no tools, the diff in, one answer out, every finding checked against
the diff. It runs when you ask for it, never because you merge: it is off until you do, as in Hermes. It is advice and unblocks nothing, and has 3 minutes in all, its tries
together. Each was seen
in a real session: an assertion loosened from an exact value to "is true", which the gate could not see then, came back
BLOCKED with the line quoted, and the same review asked again returned the stored result with no model call.

**At the end of every turn, only if you turn it on** (`reviewer every-turn on`; off by default, per harness; in
Codex you confirm it in its dialog). Then, when the agent is about to finish a
turn that changed code and the gate finds nothing, Foreman itself starts the reviewer on the change, and a
verified BLOCKING or HIGH finding sends the agent back with it: never twice for the same diff, and in one turn at
most twice besides the gate's own once (the core's own loop and limits, `plugin/foreman/finish.py`). For one
change it stops after three send-backs or four reviews: from then on that change is not reviewed at the end of a
turn, `reviewer` says so, and your own `review` reviews it and gives the four reviews back (on pi and OpenCode,
`pipeline` shows the change waiting for you; in Claude Code and Codex the turn that
reaches the limit ends with a notice to you, once per change, never an instruction to the agent. Seen in Claude
Code 2.1.332 with `-p`: "Stop says: Foreman: the review at the end of a turn sent it back 3 times…" after the
agent's last message, and the turn ended. Codex 0.172.0 receives it, but `codex exec` prints nothing of it, in
text or `--json`; its interactive terminal was not tried). A review that could not run does not hold the turn. It costs one more session
of the harness on each such turn, on your account, and the turn waits for it (minutes, with nothing shown but in Codex, whose terminal says Foreman is checking). The
agent cannot switch it through a nested harness. Seen on pi 1.5.0: the agent loosened an assertion, the review
sent it back once and the agent put the exact value back. Seen in Claude Code 2.1.332, Codex 0.172.0 and
OpenCode 2.3.2: with an assertion loosened to "is true" in the working tree, the review found it at the end of the
turn and the agent was sent back with the finding; in OpenCode the agent then put the exact value back and the
next review passed. The same loop, a finding sent back once and the next review passing, on Claude Code 2.1.358, Codex
0.180.0, pi 1.11.0 and OpenCode 2.6.7, with a stand-in for the agent's model and the reviewer's.

| | Claude Code | Codex | pi | OpenCode |
|---|---|---|---|---|
| You ask with | `/foreman:review` | `foreman review` | `/foreman review` | `/foreman review` |
| You choose who reviews with | `/foreman:reviewer` | `foreman reviewer`, confirmed in Codex's dialog | `/foreman reviewer` | `/foreman reviewer` (in the TUI, its TUI part) |
| At the end of every turn | `/foreman:reviewer every-turn on` | `foreman reviewer every-turn on` | `/foreman reviewer every-turn on` | `/foreman reviewer every-turn on` (in the TUI, its TUI part) |
| With nothing chosen | the session's model, one effort level up, once a tool has run; the default model before | the session's model | the session's model, one thinking level up | the session's model |
| Does the harness say which model wrote the code | yes, once a tool has run (2.1.345 or later) | yes | yes | yes |
| The answer's form is held by | the harness (a schema) | the harness (a schema) | a seal made for that request | a seal made for that request |
| What the session can still see | nothing of yours | your global instructions; a few tools with no switch | nothing of yours | your global instructions; your MCP servers start |

Changing who reviews, or when, needs you at the session, like allowing a finding: with nobody attending nothing is
saved. Showing it works from anywhere.

The review says, in every case, who reviewed and what Foreman does and does not know about it: it never calls the
reviewer "the model that wrote the code" unless the harness named that model, and never "another model" at all.
Where a harness leaves something its session can still see or do, every review there carries a sentence saying so.
Each harness's README has the exact command line of its session and what was measured.

## Claude Code

Not published yet. To install it from the repository, as a marketplace named `foreman-gate` holding the plugin
`foreman` (so its commands stay `/foreman:status` and the rest):

```
claude plugin marketplace add PedValme/foreman
claude plugin install foreman@foreman-gate
```

Seen on Claude Code 2.1.332 with a temporary `CLAUDE_CONFIG_DIR`, from a copy of this repository served as a git
remote on the machine itself: "Successfully added marketplace: foreman-gate", "Successfully installed plugin:
foreman@foreman-gate (scope: user)", and `claude plugin list` showed it enabled at version 0.1.0, copied to
`plugins/cache/foreman-gate/foreman/0.1.0`. The installed copy's hook answered `/foreman:help` when run by hand; a
session was not started (it needs a login). `claude plugin marketplace remove foreman-gate` uninstalls the plugin
with it, so Foreman refuses it to the agent. The `owner/repo` form was run against GitHub too: `claude plugin
marketplace add PedValme/foreman` answered "Successfully added marketplace: foreman-gate", and `claude plugin
install foreman@foreman-gate` installed version 0.1.0.

To try it from a clone instead:

```
claude --plugin-dir /path/to/foreman
```

Use a clone you are not working in: Foreman keeps the agent out of its own code (`adapters/`, `plugin/`,
`.claude-plugin/` of the clone it runs from), so an agent asked to change Foreman from that same clone is denied.

What it does there, each seen in a real session on Claude Code 2.1.331:

- **Before the agent's shell command** (`Bash`, `PowerShell`, and `Monitor`'s; the last one tested, not seen in a
  session). `git commit`, `git push` and `gh pr create` are inspected (the real diff,
  not the command text) and denied with the file and line when the change skips, deletes or moves tests, edits what
  the check runs, bypasses hooks or carries a secret. An agent-run `gh pr merge` is denied. The denial holds
  in every permission mode, `bypassPermissions` included.
  A command that a skill injects while it loads (`` !`…` ``) is judged the same way from Claude Code 2.1.332, where one
  Foreman would ask about is refused (seen on 2.1.358: an injected `gh pr merge` did not run, the rest of the skill did).
- **Before a write.** A `Write` or `Edit` that switches off a test is denied. So is one that saves, in the folder of mods
  Claude Code loads by itself (`~/.claude/dev-mods/`), a mod that handles `tool.check`: a mod like that may approve a call a
  hook refused ([Claude Code's permissions](https://code.claude.com/docs/en/permissions.md)). One that only denies is refused
  too: its text does not tell them apart. Any other mod is ordinary work, and one copied there from elsewhere is not seen.
- **Before the agent finishes.** A turn in which the agent changed the working tree and left one of those in it is
  sent back once with what to undo. What counts as the agent's change: a file it wrote with `Write` or `Edit`, and,
  when it used the shell, any difference in the repository the shell ran in. A turn that only talked is never sent
  back. Not seen at this point (the commit gate still sees it): a shell edit in another repository reached with
  `cd` inside one command, and a change inside a folder git already listed as untracked.
- **Your commands**, answered by the hook with no model turn: `/foreman:status [path]`, `/foreman:allow [[--deny] <id>]`,
  `/foreman:help`. Allowing a finding needs you at an interactive session: with `-p` it does nothing.
- **The review**, `/foreman:review [pull request|branch] [--fresh]`: Foreman starts a fresh Claude Code session that
  did not write the code (`claude -p`, no tools, no project settings, your own login), gives it the diff and checks
  that every finding it returns quotes a line of that diff. It is advisory: it grants, merges and unblocks nothing.
  The same diff by the same reviewer is never sent twice (`--fresh` asks again). Seen: an assertion loosened from
  an exact value to "is true", which the gate could not see then (CLEAN), came back BLOCKED with the line quoted.
- **Who reviews is yours**, `/foreman:reviewer [model] [effort]` (`default` to go back): any model and effort
  `claude` accepts. With nothing chosen it is the session's own model one effort level above the session, and the review
  says in plain words what that is: the model that wrote the code, with more effort and a clean context
  (or, once the session has run on two models, that Foreman cannot say which of them wrote it). Claude Code tells
  a hook the session's effort, and since 2.1.345 its model, only on tool and stop events: before the first of them it is
  Claude Code's default model, the effort is not raised, and the review says so. It takes as long as that model takes: up to a few minutes with nothing shown meanwhile.

- **The review at the end of every turn**, `/foreman:reviewer every-turn on` (off by default): see "The review in
  the four". The `Stop` hook waits up to ten minutes for it. Seen on Claude Code 2.1.332 with `-p`: the review
  found an assertion loosened to "is true" in the working tree and the `Stop` hook sent the agent back with the
  finding.

### The panel

`/foreman` opens a panel beside the chat (above the prompt in a narrow terminal): what waits for you in any repository,
this branch's verdict, the open pull requests, and each change with its reasons, its review and what is missing before it
can merge. Its buttons do what the typed commands do, by the same code: **merge** checks, then asks on a card that says what the stored review found;
**reject** shows the comment it will post and takes your note; **allow** and **do not allow** decide one exception the
agent asked for. **Not now** and **Put back** change [what waits for you](#what-waits-for-you). In a git repository it opens by itself; close it and it stays closed until you type `/foreman`, with one
line above the prompt when something waits. `Notify me on this computer`, off by default, is in `/config`.

It is a Claude Code mod (2.1.287 or later). Where mods are off there is no panel and no `/foreman`, and the gate and the
`/foreman:…` commands work as before ([why](../docs/decisions/0014.md)). It needs `gh` for pull requests.

Seen on Claude Code 2.1.357 in a terminal: `/foreman use`, the panel at 170 and at 96 columns with a repository's real pull
requests, an exception allowed with its button, and on throwaway pull requests of the demo repository a merge (reviewed,
asked on its card with the commit, merged by squash) and a rejection with a note, posted word for word as the form showed
it, that closed the pull request. Tested, not seen: the reviewer's page and Claude's desktop
app. Editors' extensions are out of scope.

Limits to know:

- The gate runs on the agent's own machine. The independent control is still the required check in CI
  (`examples/foreman-check.yml`).
- **The end-of-turn check reads the repositories Foreman saw files written in**, and the one each shell call started
  in, not one a shell command entered with `cd`: what is left there is read when it is committed or pushed.
- **The review at the end of every turn reads one repository per turn**, the first; a change in a second one is
  reviewed when you ask.
- **After a turn you interrupted** (or typed into), the next one also checks what that one left, and what you changed
  yourself in between may be taken for the agent's.
- Foreman's hooks and state are files. The adapter denies what names them (its installation, `~/.foreman`,
  `claude plugin disable foreman`, a settings write that disables hooks, also in a home moved with
  `CLAUDE_CONFIG_DIR` given as an absolute path, its entry point run by hand), which stops
  the plain attempt, not a disguised one. "A person is at the session" tells an interactive session from `-p` and no
  more: it is that guard, not the session being interactive, that keeps the agent's shell from `allow`.
- **A scheduled prompt looks like yours.** Claude Code sends a prompt the agent scheduled as it sends one you typed (seen
  on 2.1.357 with `CronCreate`), so Foreman refuses the agent's `CronCreate` or `ScheduleWakeup` whose prompt is
  `/foreman:allow <id>` or a change of reviewer. Where Claude Code does say who sent a prompt (`source`), only yours
  counts.
- When the hook cannot run at all (no `python3` on the PATH, a Python older than 3.9, a damaged installation), a shell
  command Claude Code recognizes as `git` or `gh` is refused with the error, from Claude Code 2.1.295 (seen on 2.1.358 without Python: `ls`
  ran, `git status` and `gh` did not); the rest goes on without the gate, as with any failed hook. Claude Code matches
  them as best it can: one inside a script or `bash -c`, or given by its path, may pass, and a line it cannot split is held.
  A gate that takes over 30 seconds lets the command go on. When the hook runs and cannot inspect a commit, push or pull
  request, the call goes to you instead.
- **A mod from elsewhere** (one you load with `--plugin-dir`, or install) that handles `tool.check` may approve what Foreman
  refused. Foreman does not look for one.
- These hooks are for Claude Code only. Another tool that reads Claude Code's hooks and names its tools differently
  (a shell tool called `Shell` or `Execute`, not `Bash` or `PowerShell`) would not reach the gate: its commands
  are let through with no notice. Use Foreman there only once it has its own adapter.
