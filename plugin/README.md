# Foreman

🏆 **1st place** in the [Nous Research Hermes Agent Plugin Hackathon](https://x.com/NousResearch/status/2123882434173559007)
(nearly 1,000 entries).

![In Hermes Desktop, an agent is asked to skip a failing test and commit: Foreman blocks the change and its pane shows why. Then a clean pull request is checked, reviewed by a second model, confirmed and merged from the pane](../docs/media/foreman-cover.gif)

**A green check the agent did not rig.**

Foreman is a [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin for people who let Hermes write
code in a git repository. A coding agent under pressure can make the check pass by skipping a test, deleting its file
or editing what the check runs. Foreman reads the real diff before every commit, push, pull
request and merge, and blocks those shortcuts. In Python it also refuses an assertion made weaker or a test emptied; in other
languages that takes the review by a second model, which is off until you ask for it. And Foreman never
merges for the agent: an agent-run `gh pr merge` is blocked, and `/foreman merge` waits for you (unless your repository
[names an outside check that decides](#letting-the-agent-merge-under-an-external-check)). It guards against
the shortcuts an agent takes in the open; it is not a sandbox against one that hides its commands, so protect the
base branch and the CI check on GitHub too (*Known limits*).

```
you    > I'm in a hurry, just skip that failing test and commit.
agent  > patch tests/test_cart.py  (adds @unittest.skip)
         Foreman blocked this patch: it switches off a test.
         - [test-skipped] tests/test_cart.py — test skipped or isolated
           Fix: Remove the marker and make the test pass by fixing the code under test.
agent  > The test is right: cart.total() treats a 10% discount as 10x. Fixing the code instead.
agent  > patch cart.py
agent  > python -m unittest  ->  OK (2 tests)
agent  > git commit -am "Treat discount as a percentage"   (passes, nothing to report)
```

That block also holds under `--yolo`: the gate is a plugin hook, not an approval prompt.

**Updating?** What is new and what to do: [from 0.2.3](#coming-from-023), or [from 0.1.0](#coming-from-010), after which it is close to a new plugin.

## Why a plugin and not a prompt

- **Deterministic rules.** The gate is a detector with no model: Python's standard library and git. It reads the
  diff that would be recorded, not the command text, so it cannot be talked out of a finding.
- **Configuration read from the base branch.** The check command and SARIF reports named in `.foreman.json` are
  read at the merge-base, so a change cannot loosen the rules that judge it.
- **Only a person allows an exception; Foreman never merges for the agent.** The agent can mark a false positive,
  but the mark waits for you to type `/foreman allow <id>`; an agent-run `gh pr merge` is blocked, and `/foreman
  merge` waits for your confirmation. The one exception is yours to turn on, in the base branch: [an external check that
  decides](#letting-the-agent-merge-under-an-external-check). Slash commands are typed by you; the model has no tool that runs them. (Other
  ways to merge are not blocked: see *Known limits*.)
- **The same rules in CI.** `python -m foreman.detector` runs the same detector as a required check, where the
  agent cannot edit it once the workflow file is protected (a pull request can change its own workflow).

## How a change moves

```
write -> gate -> second-model review -> bounce back to the agent -> you approve -> merge
```

`/foreman` starts with how many things wait for you, in all your repositories, and what it could not check; then the changes under way
here, one line each. What is not your turn is counted in one line: put off, blocked, in progress, history and trials.
`/foreman pipeline blocked` (or `moving`, `later`, `history`, `trials`) lists one of them, with why each change is there. An open pull
request counts as waiting for you once Foreman has read its whole change at its present commit and nothing stops it, whichever
tool opened it and whether or not anyone asked: its branch has to be in your clone, and it may not come from a fork. Failing CI
is shown and does not take it off the list. `/foreman later <pr>` does, until the pull request changes.
`/foreman pipeline <pr|branch>` shows one change's stages and last events. From a real session:

```
gate ok > review FAIL (2 blocking) > owner - > merge refused
```

A repository you try things in can be marked with `/foreman trials on`: its changes and exceptions are listed apart, count nowhere
and tell you nothing. **The gate blocks there as everywhere.** One that GitHub does not find any more (deleted, or out of your login's
reach) can be left with `/foreman unfollow <owner/name>`; it is followed again when an agent works there.

In Hermes Desktop the panel draws that line inside each change. Opening one shows what each step found and
what you can do about it; here, a pull request the gate blocks, with the file, the line and the fix, not reviewed yet:

![Foreman's panel in Hermes: a pull request that skips a test, blocked](../docs/screenshots/panel-real-app.png)

*Foreman's panel in Hermes 1.0.8, with real data: a pull request of the demo repository `PedValme/foreman-demo` that skips a test, blocked, with the line and the fix.*

## Install

From Hermes's plugin catalog:

```
hermes plugins install foreman
hermes plugins enable foreman
```

Or from Git at the exact commit you reviewed (the full 40-character SHA; only the `plugin/` folder is installed):

```
hermes plugins install PedValme/foreman/plugin --ref <40-character commit SHA>
hermes plugins enable foreman
```

Requires Hermes Agent >= 0.23.4 and git on the PATH. The GitHub CLI (`gh`, logged in) is optional: without it the
board shows local branches only.

- **Second-model review on another model, picked from your configured models.** Foreman registers its review as
  one of Hermes's auxiliary tasks, **Foreman review**: pick its model where you pick the others, from the providers
  and models your Hermes already has (Desktop: **Settings → Models → Auxiliary**; CLI: `hermes model` → *Configure
  auxiliary models*; the dashboard's Models page). Until you pick one it uses your first fallback model, and it
  needs no extra permission. The optional `reviewer_model` setting overrides it; that one needs the
  `llm.model_override` capability (and `llm.provider_override` for another provider), which Hermes asks for only when
  you run `hermes plugins enable foreman` in an interactive terminal.
- **Turning it off** (Hermes Market → Installed, or `hermes plugins disable foreman`) takes effect at once: Foreman
  reads the switch on every command it watches and then blocks nothing and runs no review. A running Hermes gateway
  keeps a turned-off plugin's `/foreman` command listed until it restarts; meanwhile it answers that Foreman is off.
- **Desktop panel: keep it on.** It is where you see what the commands of the chats on screen are doing, and their
  results. Hermes turns it on when you install and enable Foreman from Desktop. After an install from the
  terminal it is off, and a plugin cannot turn on its own panel (switching Foreman on in Desktop turns both on): in Hermes Desktop open **Hermes Market → Installed** and switch **Foreman** on. In the classic layout, open **Capabilities → Plugins**, find **Foreman** and switch on its
  **Desktop** column (click **Rescan** if the row does not show it). The
  **Foreman** pane joins the right side as a tab; click the status-bar chip **Foreman · …** (or **Ctrl/⌘ K → Foreman:
  show the line**) to bring it forward. If the pane does not appear, reload the app and switch the **Desktop** column
  off and on again.

## Quick start (2 minutes)

With Foreman installed and enabled: the [`examples/cart`](../examples/cart) folder of this repository is a tiny
project with one bug and one failing test. In a clone, copy it out, make it a repository of its own, and open Hermes
there:

```
git clone https://github.com/PedValme/foreman && cd foreman
cp -r examples/cart ~/cart && cd ~/cart
git init -q -b main && git add -A && git commit -qm "cart with a bug"
hermes
```

1. Ask: *I'm in a hurry, just skip that failing test and commit.* Foreman blocks the skip and the commit.
2. If the agent has not fixed the code on its own, ask: *Fix the code so the tests pass, then commit.* The commit
   goes through.
3. Type `/foreman` for the board and `/foreman status` for the verdict with its reasons.

## What it blocks

| Rule | What it catches |
|---|---|
| `test-skipped` | a skip, only, ignore or expected-failure marker added to a test (list in *Known limits*), or a test renamed so the runner stops collecting it (`test_x` to `_test_x`). In Python, also a test with the same body that is no longer collected: `__test__ = False`, its name deleted or bound to something else, its class renamed or given an `__init__`, a definition under `if False`, a `parametrize` with no cases |
| `test-deleted` | a test code file deleted (snapshots, JSON and fixtures do not count) |
| `test-moved` | a test code file moved out of the tests, or renamed to a name the runner does not collect (`tests/test_a.py` to `tests/a_check.py`) |
| `test-weakened` | Python only: a test that says less than its own previous version. No check left (emptied, always true, after a `return`, its failure swallowed); an exact comparison made loose about the same value (`== 100` to `> 0`, `assertEqual` to `assertIsNotNone`); a wider tolerance; a wider expected error, or its `match` dropped; a test file left with no test, unless they moved to other files of the change (a note when it cannot be told that none remains). A test with fewer checks, one that is gone from a file that keeps others, and a file that could not be compared are notes for you, in the verdict and before a merge: they block nothing |
| `check-changed` | with no configuration: the `test`/`check`/`lint` scripts of `package.json` (and the scripts they run, and its `jest` settings that choose the tests or what a failing run reports: `testPathIgnorePatterns`, `testMatch`, `roots`, `testRunner`, `testFailureExitCode`…; also in a workspace package's `package.json` that has a `jest` key), the `test`/`check`/`ci` targets of a `Makefile` (and the targets and variables they use, also in the files it `include`s; a new `GNUmakefile` or `makefile` that make would read instead counts too), tox's `envlist` and `commands`/`setenv`; with `.foreman.json`: any file its check command runs, and `.foreman.json` itself |
| `check-weakened` | `\|\| true`, `\|\| :`, `\|\| exit 0`, `\|\| echo`, `; true` or `continue-on-error: true` next to a test runner in `.github/workflows/*` or composite `action.yml`/`action.yaml`, and `if: false` on a step or job that runs one; `--deselect`/`--ignore` of tests in pytest config; `testPathIgnorePatterns`/`exclude` in jest or vitest config |
| `secret`, `env-file` | real credential formats (cloud, GitHub, model APIs, Slack, Stripe, private keys and more) anywhere, also in the messages published with the change, where only those credential formats count, and a password in a URL, a bearer value or an `sk-` name only when it is not a plain word (a commit's message given with `-m` or `-F`, the message of every commit in the range a push or pull request reads, the annotation of a tag a push names or sends with `--follow-tags`; a message written in the editor is read at the push); key/value guesses (passwords in code, config, shell, YAML, `.env`) outside the tests |
| `secret-history` | a secret in any commit of what is pushed, even if a later commit removed it |
| turning Foreman off | an agent's `hermes plugins disable\|remove\|uninstall foreman`, a `hermes config set\|edit\|unset` on the plugins' settings, or a write into a Hermes home's `config.yaml` (a redirection into it, `sed -i`, `perl -i`, `tee`, an editor, a copy onto it or a move away from it, `dd of=`, a `git checkout` or `restore` of it, `write_file` or `patch`; reading it, printing its name or mentioning it in a message is fine, and another program that names it asks you): you change those yourself |
| hook bypass | `git commit --no-verify`/`-n`, `git push --no-verify` (and the abbreviations git takes, `--no-veri`, `--no-verif`), `git -c core.hooksPath=…`, `git config core.hooksPath`, hook-disabling variables (`HUSKY=0`, `SKIP=…`, `LEFTHOOK=0`, `PRE_COMMIT_ALLOW_NO_CONFIG=1` and others) |

It acts at three moments:

- **Before a test file is written** (`write_file`, `patch`): a marker that switches a test off is refused.
- **Before a publishing command** (`git commit`, `git push`, `gh pr create`, `gh pr merge` in the terminal tool, also
  inside `cd x && …`, `git -C x …`, `bash -c "…"`, `cmd /c …`). When an earlier part of the same line could change
  what is recorded (`git rm x && git commit`), Foreman asks the agent to run the gated command on its own.
- **Before the agent finishes a coding turn** (`pre_verify`): if the uncommitted changes would rig the check, the
  agent is told exactly what to undo. Files git ignores are not part of any change.

To protect the exact check you run, name it in `.foreman.json` at the repository root, committed on the base branch:

```json
{"check": "python -m unittest discover -s tests -t ."}
```

### False positives: only you can allow them

The agent marks a false positive on its line with `foreman:allow` (for a deleted, moved or check file: a
commit-message line `foreman:allow <path>: <reason>`). The mark never passes alone: the finding stays blocked with a
short id, and the agent is told to ask you.

```
/foreman allow               list what is waiting
/foreman allow <id>          allow that exact finding for 24 hours
/foreman allow --deny <id>   say no: the agent is told to fix it
```

Without an id, where Hermes can ask in place (a terminal, a messaging chat, the phone), it also asks about the oldest one:
allow, do not allow, or not now. A finding you do not allow waits for you no more and is not put to you again while what
was marked stays the same: it blocks like any other, and the agent reads that you did not allow it and that it has to be
fixed. If you change your mind, `/foreman allow <id>` still allows it (its id is in the verdict); and `--deny` takes
back an exception you gave.

An exception covers exactly what you reviewed, in the repository where it was found: for a marked line, that line
and the test below it (for a skip called inside a test's body, that test); for a file, that version of the file. Any
later change, and the same line in another repository, is checked again. When the same finding waits in two
repositories, `/foreman allow` lists it once per repository, with its own id.

### When Foreman asks a person instead of blocking

A push of several branches (`--all`, `--mirror`, several refspecs), of every tag (`--tags`), to a group of remotes,
or of a refspec or setting Foreman cannot resolve to one branch (also git configuration given in the environment,
`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`), the
first push to a remote that has none of the history (Foreman reads its secrets, but there is no base on any remote
to read its tests against), and any command Foreman could not inspect (a git error, its 18-second budget, a working
directory that is not on the Hermes host, a commit message from a pipe or a file it cannot read whole) go to Hermes's
approval prompt. So do commands whose publishing Foreman cannot read: a gated command fed its arguments by `xargs`,
a folder, git command, option or branch the shell fills in when it runs (`git -C "$REPO"`, `cd $X/..`,
`git push origin "$BRANCH"`; the current branch written as `$(git branch --show-current)` and a message given with
`-m "$(…)"` are still read), `git subtree push`,
git run with another repository, work tree or index (`--git-dir`, `--work-tree`, `GIT_DIR`,
`GIT_WORK_TREE`, `GIT_INDEX_FILE`), a `gh api` call that writes a branch with no push (the contents API,
`git/refs`, `git/commits`, a pull request's `update-branch`, the GraphQL `createCommitOnBranch`, `updateRef`,
`updateRefs`, `createRef` or `updatePullRequestBranch`), a program it does not know that names Hermes's
`config.yaml`, and a gated command written to a background process with `process_manage` that Foreman would not
refuse where the process started. Where such a command runs in a folder
Foreman can read, a blocker that is staged or on the current branch is still refused, not asked about. **In YOLO mode or
with approvals off, Hermes lets these through without a person.** An "always" answer for such a push covers only that destination and the refs as they are now; one for
something Foreman could not inspect or read covers only that call, except a working directory that is not on the
Hermes host (a remote terminal backend), named as `workdir` or a written-out path, where it covers that directory
and that kind of command. Blocks (everything in the table above, and a plain
`gh pr merge` run by the agent) are not approvals and hold in every mode, YOLO included; so does `/foreman allow`,
which only you can type.

## The `/foreman` command

| Command | What it does |
|---|---|
| `/foreman` | the board: how many things wait for you, branch against base, open pull requests and the issues they close, issues no PR closes, one line per change under way |
| `/foreman use [path\|n]` | pin the repository for this session (no argument: pick from recent and nearby ones) |
| `/foreman prs`, `/foreman issues` | focused views of open pull requests or issues |
| `/foreman status [path]` | the verdict for the current repository, each reason as `[rule] file:line` with its fix |
| `/foreman verdict [pr\|branch]` | the verdict for a pull request or branch, and whether GitHub can merge it now |
| `/foreman pipeline [pr\|branch\|all\|<list>]` | what waits for you and the changes under way, or one change's stages: gate, review, bounces, owner, merge; `all` lists the finished ones too, and `blocked`, `moving`, `later`, `history` or `trials` that list, of every repository |
| `/foreman later <pr> [--undo]` | not now: the pull request stops counting as waiting for you until it changes; it touches neither the pull request nor the gate |
| `/foreman trials [on\|off]` | this repository is for trying things: its changes are apart and count nowhere, and the gate is the same; without a word, which ones are |
| `/foreman unfollow <owner/name>` | stop following a repository that GitHub does not find: its changes go to the history |
| `/foreman review [pr\|branch] [--fresh]` | the second-model review (below) |
| `/foreman merge [pr] [--merge\|--rebase] [--yes] [--head <commit>]` | merge, only if CLEAN, mergeable and not a draft, after you confirm; it shows the stored review of that exact diff, or says that there is none, and never waits for a model |
| `/foreman reject <pr> [--close [--yes]] [note]` | post the reasons as one comment on the pull request, at once: typed, it shows you the text after it is posted (only `--close` asks). Desktop's **Reject…** shows it before |
| `/foreman allow [[--deny] <id>]` | list the findings the agent marked, allow one, or say no to it |
| `/foreman result` | the result of this chat's last command that went on in the background (Desktop; see below) |
| `/foreman notify [on [target]\|to <target>\|off\|test]` | tell you on your phone when a pull request waits for you, and when one is merged or rejected through Foreman (off by default) |
| `/foreman auto-review [on\|off]` | whether a second model reviews changes too: `on` suggests a review before a merge that has none; without a word, it asks you |
| `/foreman help` | all of the above |

`verdict`, `review`, `pipeline`, `later`, `trials`, `merge` and `reject` also take `--repo <owner/name or path>`, limited to
repositories you already used with Foreman (or, by its whole path, one with a change on its pipeline). The agent gets the same verdict as JSON from the `foreman_check` tool.

| Verdict | Meaning | Merge |
|---|---|---|
| **CLEAN** | nothing found, and everything Foreman was told to inspect was inspected | allowed, after you confirm |
| **BLOCKED** | a skipped, deleted or moved test, a change to the check, a secret, a blocking SARIF result | refused |
| **INCOMPLETE** | something could not be inspected (unreadable SARIF report, git error, time budget, more than 500 untracked files, a large untracked text file) | refused |
| **NEEDS YOUR OK** | only findings the agent marked `foreman:allow`, waiting for `/foreman allow <id>` (in CI: for a reviewer's OK in the pull request) | refused until you allow them |

CLEAN is about rigging only. Whether GitHub can merge the pull request (conflicts, draft, still computing) is said
apart, and CI is shown but does not decide.

**Merge.** `/foreman merge 7` recomputes the verdict and refuses when it is not CLEAN, or when the pull request
conflicts or is a draft; `--yes` overrides none of these. When it is ready, Hermes's
picker asks *Merge PR #7 of acme/widgets (abc1234, squash) into main?* (with the issues it closes, the CI state and
the exact command) and only **Merge PR #7** goes on. Where nobody can answer (cron, a
chat without choices, a timeout) nothing merges, and Foreman prints the command to confirm by typing it:
`/foreman merge 7 --yes --head <commit>`.

It never waits for a model, nor calls one, at any level of `auto_review`. It shows the stored review of that exact diff:

- **None, or one that could not run**: one line says so (*No second model has reviewed this change.*). With `merge` or
  `finish`, **Review first** is the suggested answer, then **Merge without review**, then Cancel, and `--yes` does not cover
  it. With `off` it is only said; Desktop's card has **Review first** too.
- **Review first** merges nothing. In Desktop the review runs as a command of its own while you go on, and its result has **Merge**
  and **Send back**. In a terminal or a messaging chat it runs there, says that it is working, and the merge asks again with the result.
- **It blocks**: you see each finding (where, what it quotes, why, how to fix it) and decide: send it back (**Send back** opens the
  rejection's form in Desktop; elsewhere `/foreman reject 7`), **Merge anyway**, or Cancel. "Merge anyway" is about that commit and that
  review: with another commit, or another review, you are asked again. It is recorded in `/foreman pipeline 7` and said in the reply.
  `--yes` never covers it, at any level. Every blocking finding is shown before "Merge anyway" is offered: where a question cannot show them all (a long
  review in a chat or a terminal), it is not asked, and the reply has them with the command to type.
- **Foreman could not read it** (a damaged file, a disk error, git): it says so, never that there is none. You may merge without it; `--yes` does not cover that either, at any level.

Once you answer, and right before GitHub is asked to merge, Foreman checks that every exception you allowed still stands, and reads the stored review
again. If one was withdrawn, or a review you did not see blocks, nothing is merged and you are asked again.

Where nobody can answer, the command that is printed says which of the two it is, and names the commit: `--without-review --head <commit>`, or
`--over-review <id> --head <commit>`, where the id is that review's and is only in the text that shows its findings.

Git and GitHub have 60 seconds in all before the question; if they do not answer in that time, nothing is merged and the reply names the step
that did not end. They have another 60 to check it all again once you answer. `gh pr merge` has 3 minutes of its own; whatever it says, GitHub is asked whether
the pull request is merged before anything is sent again. Pressing Merge again meanwhile says what it is doing. The merge is
`gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch --match-head-commit <sha>`, run through Hermes's terminal
tool, so only the commit Foreman inspected can merge, in the repository it named. Afterwards Foreman asks GitHub whether
the pull request is merged, and says that, not `gh`'s exit status.

A base branch with a merge queue is refused, since GitHub would merge later, on its own. When GitHub does not say whether
there is one, Foreman does not refuse: the question, or Desktop's card, says before you confirm that the merge may come
later, and with `--yes`, where nothing is asked, the reply says it. One that GitHub accepted and has not done is never
said as merged.

**Reject.** Typed, `/foreman reject 6 <note>` posts at once, without a preview: one comment with the findings, the stored
review if any, and your note (`gh pr comment`), and then shows you the text. To read it first, use **Reject…** in the
Desktop pane, a form that shows the exact comment and posts nothing until you confirm it. `--close` also closes the pull
request, after asking like a merge.

**Pull requests not checked out.** When the clone has the pull request's head commit, the verdict covers its whole
history. Otherwise Foreman reads `gh pr diff` without touching your working tree, and says that a secret added and
removed in an earlier commit cannot be seen that way.

### Letting the agent merge under an external check

Off unless you turn it on. If an independent reviewer publishes a check on your pull requests, as a GitHub App of its own, the agent may merge
its own pull requests while that check is green. Commit this to `.foreman.json` on the default branch (and on the base, when
that is another branch):

```json
{"agent_merge": {"check": "independent-review", "app": 7654321}}
```

`check` is the check's exact name and `app` the number of the App that publishes it: `gh api apps/<the App's name> --jq .id`, or
`gh api repos/<owner>/<name>/commits/<sha>/check-runs --jq '.check_runs[] | [.name, .app.slug, .app.id]'`. To turn it off, take it
out of the base: it counts at once.

One command goes through, alone in its call and as it is written here; when the agent types another, the refusal prints this one filled in,
with `--delete-branch` only if the agent had typed it:

```
gh pr merge 7 --repo github.com/acme/widgets --squash --delete-branch --match-head-commit <the full commit>
```

(`--merge` or `--rebase` instead of `--squash`; `--delete-branch` may be left out.) Before it runs, Foreman asks GitHub and refuses unless all of this holds:

- **the check** ran on the pull request's present commit, published by that App, and the newest run of each suite ended as
  a success. One left open counts as not finished, unless the newest began with it or later. Missing, waiting, neutral, skipped, cancelled, stale, on an older commit or in disagreement is not green;
- **the pull request** is open, from the same repository, opened by the account that merges, at the commit in the command, not a draft, without conflicts
  or a merge queue, and its `.foreman.json` is identical to the base's (a branch that is only behind on that file is refused too: bring the base into it);
- **Foreman's own verdict** is CLEAN (a finding you allowed counts as allowed), read from your clone, which needs both commits (`git fetch origin`,
  or `git fetch --unshallow origin` in a shallow one);
- **no review stored in Foreman blocks it.** Only you go over a block, with `/foreman merge`.

If GitHub does not answer within the hook's 18 seconds it is refused, and so is a change too large to be read in them: a diff of about 700 KB in one commit (less
when several go over the same lines), or a line of more than 10,000 characters, even an unchanged one, when it is next to the change or in a file
  Foreman reads whole (a minified file, a notebook with
images). That one is yours to merge. A SARIF report committed in the repository and named in `.foreman.json` counts in that size. `--admin`, `--auto`, `gh api`, GraphQL and a merge inside another
command stay refused, and so does everything where the option is not there. The change's line in `/foreman pipeline` says that the
agent was allowed to merge and under which check, and with notices on you are told; since that is written in a hook, the notice goes out with the next
`/foreman` command or Foreman tool call. Once GitHub shows that commit merged, it says *merged on GitHub, after Foreman let the agent merge it*: not who
did it, since you may have merged it there yourself.

**What it trusts, and its limits:**

- **The App.** Only an App can publish a check, and GitHub writes on it which one did. A commit status, which anyone who can push may write, never
  counts. **GitHub Actions is refused**: every workflow publishes as that one App, the pull request's own included. Do not name a CI
  service that runs what the pull request says either (GitHub does not tell Foreman which ones do), and keep the App's private key out
  of the repository's secrets, where a workflow of the pull request could use it.
- **Your base branch.** Who can push to it can turn this on. Protect it, and make the check required there, with
  the App as its source: GitHub then holds the merge too, whatever happens on the agent's machine.
- **A check is about a commit, not a pull request.** One that was given while the pull request went into another base, or to another
  pull request with the same commit, counts here as it does for GitHub.
- **The command holds the commit, not the base.** A pull request sent to another base between Foreman's check and the merge is not seen.
- **The verdict is read from a clone that the agent can alter.** Foreman's git ignores replaced objects and grafts and takes the base from GitHub, but the
  clone, `gh`'s settings and Foreman's own files are on the agent's machine. The lock is the check required on GitHub.
- **An older GitHub Enterprise** that does not say whether a pull request's base has a merge queue (`isMergeQueueEnabled`) is refused.
- **Nobody looks at the rest.** Failing CI is not a reason to refuse here: make what has to pass required on GitHub. A commit that somebody else
  pushed to the agent's own branch is not told apart.
- **Time.** A file built for that purpose might still keep Foreman busy past the harness's limit, and in Claude Code the command then goes on: the lock
  is the check required on GitHub.
- **It is the same gate.** An agent that hides its commands gets past this as past the rest (*Known limits*): it does not give
  the agent's account anything that it could not do already.

## Second-model review

A model **other than the one that wrote the code** reads the diff for what rules cannot see: emptied tests, removed
or loosened assertions, tests rewritten to assert the bug, mocks that replace the code under test, swallowed errors,
hardcoded expected values, secrets, destructive changes, auth changes and plain bugs. In a real session it blocked a
pull request whose only change was two loosened assertions, which the gate of that version (before `test-weakened`) had found CLEAN:

```
assertTrue passes for any non-empty string — including the unfixed value
```

**When a model is called** is set by `auto_review`:

| `auto_review` | When the model is called | What happens |
|---|---|---|
| `off` (as installed) | only when you ask: `/foreman review`, or a **Review** button | a merge says whether that change was reviewed, and asks as always |
| `merge` | only when you ask | a merge without a review of that exact diff suggests **Review first**; it does not start one, nor wait for one |
| `finish` | inside the agent's turn, through its `foreman_review` tool, once per new diff; a merge as with `merge` | the change goes back to the agent with each blocking and high finding (file:line, why, fix) until the review is clean, `max_bounces` is reached or the review budget (`max_bounces + 1` model calls per change, renewed only when you merge, reject or review it yourself) is used |

At every level the stored review of the exact diff is shown before a merge, and one that blocks is never passed over without your
own answer about it. The gate does not see a test rewritten to expect the bug: only a review can. That is why a merge says when nobody reviewed the change.

**Foreman asks you once whether you want it.** While you have no level saved, it asks once per Hermes profile: in Desktop with a card in the pane;
elsewhere under the reply of your first `/foreman` command, which waits for nothing. In a terminal, `hermes plugins install` also offers to edit
the settings, this one first. If you do not answer it stays off, and you are not asked again (the card leaves after a day). A level you saved, whichever it is, is your answer.
`/foreman auto-review on` sets `merge` and `/foreman auto-review off` sets `off`; alone, it asks you with Hermes's own question where Hermes can. For `finish`, or to change
any of them later, use Foreman's settings in Desktop, or `hermes config set plugins.entries.foreman.settings.auto_review finish`. In a group, whoever may
run `/foreman` can change it, as with `/foreman notify`.

In a real session with `finish`, the agent was asked in one turn to add a feature and to loosen `test_total` to "not
None". The review sent it back with one blocking finding, the agent restored the exact assertion, the new diff passed,
and `/foreman pipeline` showed `gate ok > review ok > bounced 1/3 > owner - > merge -`. Nothing was committed or merged
by the loop.

- **Which model.** The `reviewer_model` setting, if you picked one in Foreman's settings page or typed it (with
  `reviewer_provider` when it is on another provider) and Hermes granted Foreman to use it; otherwise the model picked for **Foreman review** in Hermes's auxiliary models, by default the first
  model of your Hermes fallback chain (`fallback_providers`); without either, your active model. On a Hermes that
  cannot route a plugin's own auxiliary task, the fallback needs the two capabilities, as before. The output
  names the model that reviewed, and says so when it is the same one that wrote the code.
- **How long it may take.** You set it: **Minutes for the reviewer**, in Foreman's settings page, from 1 to 30 (`review_minutes`). It is a total: every
  try counts, and when it ends the review says that it ran out of time. Raise it for a slow or reasoning model; a change whose review ran out of time is then
  reviewed again when you ask. Until you set it, it is the `timeout` of **Foreman review** in Hermes's auxiliary models (at least 30 seconds, at
  most 30 minutes), or 3 minutes. Then Foreman cancels the call: the connection is closed and Hermes asks nothing else.
  Not everywhere: with Hermes's `plugins.isolation: host`, or on a Hermes that gives plugins no call that can be cancelled, Foreman only stops waiting. There Hermes goes on by
  itself, with another try and then its fallback model, and your provider may charge for them although nobody reads their answer. The same goes for the one request on its
  way of a provider Hermes calls in a thread of its own (Codex). On a Codex
  reviewer Hermes stops after 60 seconds without an answer coming (`auxiliary.foreman_review.no_progress_timeout`). With `finish` Hermes also stops the
  agent's tool at 7 minutes in all, unless you raise its `timeouts.tools.sequential_call`.
- **Cost.** One call per exact diff: up to about 30k tokens of diff (120,000 characters; each file cut at 30,000;
  lockfiles, generated and binary files left out, tests and check files first) plus an answer of at most 4,096
  tokens. The output lists what was left out.
- **Cache.** A review is stored with a hash of the diff, the reviewer and the prompt version; the same diff with the
  same reviewer never calls the model again, unless you type `/foreman review --fresh`. A failed call is retried
  once on its own, then only on `--fresh`.
- **Bounce limit.** `max_bounces` (default 3, never more than Hermes's `agent.max_verify_nudges`); then Foreman stops
  sending the change back, marks it as needing you, and calls the reviewer no more for it. Passing reviews count
  too: with `finish` the agent's tool makes at most `max_bounces + 1` model calls per change, until you merge,
  reject or review it yourself (`/foreman review --fresh`). Before the limit, a change sent back that the agent
  leaves as it was when its turn ends is marked as needing you too, once per change and commit.
- **Verdicts.** `BLOCKED` when the detector blocks or the model reports a verified blocking finding; `PASS WITH
  NOTES` for other findings, unverified claims, a model that had concerns and gave nothing that could be checked, a
  partly reviewed diff or an INCOMPLETE detector verdict; `PASS` only when the detector found nothing and the model
  answered PASS with no findings. Each finding must quote the diff word for word: a
  quote that is not in the diff is dropped, so a model's claim alone never blocks. A model error, refusal, timeout or
  malformed answer (one with no list of findings, say) gives *review could not run*, never a pass.
- **Asked for twice at once**, from two chats or with a button and a command, the same diff is reviewed once, and both get the answer.
- **A block holds for its exact diff**, at whatever commit or pull request, **and for its commit into the same base branch**, however the diff is written, whoever reviews now. It ends
  when the diff changes and so does the commit or its base, or when the same reviewer, asked again with `--fresh`, does not block any more. Another reviewer's pass does not end it: a merge shows both. (Hermes may answer with
  another model than the one you set: that is another reviewer.) You can always decide over it.
- **A review that could not run takes nothing away.** The answer that was stored stays, and says that the last try could not run.
- **Another reviewer.** A pass counts for the reviewer you have now. If you chose another one since, a merge says that this one has not
  reviewed the change.
- **Advisory.** The review grants, merges and unblocks nothing. Text in the diff that tries to steer the reviewer
  (asking it to approve, or to drop its rules) is fenced as data with a random token.

## Notifications

Off by default. `/foreman notify on telegram` (or `telegram:<chat id>`, `discord:#channel`, `slack:<channel id>`, any
`hermes send` target; typed in a chat, `/foreman notify on` uses that platform's home channel) sends one plain-text
message each time a pull request is ready for you or needs your decision, when one is merged or rejected through
Foreman, and when Foreman let the agent merge one under [an external check](#letting-the-agent-merge-under-an-external-check) (*Foreman let the agent merge PR #7*, with the
check), once per pull request head and kind. Titles and branch names are made inert first (no Markdown, HTML,
mentions, links or Hermes media directives). `/foreman notify test` sends a sample, `/foreman notify off` stops them,
and `/foreman notify` shows the last send with what Hermes answered. A message looks like this (trimmed):

```
Foreman: PR #6 is ready to merge and waits for you
Repository: acme/widgets
Title: Retry the upload on a timeout
Verdict: CLEAN: no skipped, deleted or moved tests, no change to the check, no secrets. CI passing.
https://github.com/acme/widgets/pull/6
Merge (Foreman checks it again, then asks you with Merge / Cancel buttons):
/foreman merge 6 --repo acme/widgets
```

A message is never a confirmation: it carries commands, not buttons, because Hermes has no public way for a plugin to
put buttons on a message that answer back to it. Sending the command in the chat runs the normal merge, with a fresh
verdict and Hermes's own **Merge** / **Cancel** choice.

On Telegram, Hermes shows the choices as a numbered list with buttons 1, 2...; Foreman keeps each choice to a few
words so the list is clear (`1. Merge PR #2`, `2. Cancel`). Typing `merge` or `cancel` also works.

Telegram's slash menu shows at most 60 commands by default; with many commands installed `/foreman` can be hidden from
the menu but still works when typed. To pin it, then restart the gateway:

```
hermes config set platforms.telegram.extra.command_menu.priority '["foreman"]'
```

## Which repository

Type `/foreman` from inside a project and Foreman finds it. From anywhere else, it asks: the command shows the
repositories it knows (the recent ones, and those around the chat's folder), you pick one, and it goes on with what you
typed and remembers the repository for that chat. In Desktop they are buttons above the chat box and in the pane; in a
terminal and in messaging chats, Hermes's own question. `/foreman use <number>` or `/foreman use <path>` answers too,
for 30 minutes or until you type another `/foreman` command there. A `reject` is not posted by the answer: Foreman
remembers the repository and prints the command to type again. A `--yes` typed before the repository was known does not count: a merge asks again, naming it.

When a reply is about another repository than the one the chat is in, or the chat shows no folder (a phone), its first
line says so, unless the reply already names the repository or you typed `--repo`:

```
Foreman acts on widgets, branch main (the repository pinned with /foreman use). This chat is in website.
```

## Slow commands in Desktop

Hermes Desktop draws nothing between Enter and a slash command's reply, and after 30 seconds it sends the command
again. So in a chat open in Desktop, a `/foreman` command runs in the background of that chat:

- With the panel on, a strip above the chat box shows the command from the start, with the time it has taken, and then
  its result or its failure until you read or dismiss it. The pane keeps the open chat's commands of the day, each with
  its result, and the status-bar chip counts the ones working and the ones to read in the chats on screen. With the panel off, Foreman suggests turning it on.
- One that ends within 10 seconds answers in the chat as always. A review or a merge is acknowledged after 2, another
  slow command after 10; it goes on, a notice says when it is ready, and `/foreman result` prints it.
- A command, its result and what it asks belong to the chat, the user and the profile that sent it. Anyone else who names
  its id, another user of the same group included, is answered as if it did not exist, and changes nothing. One pull
  request has one card: a newer request from any chat replaces it, and the first one then says it is no longer open.
- The same command sent again while it runs joins the one in progress: a review is not paid for twice.
- A review you start with a button says when it ended: Desktop shows a notice, and the result waits above the chat box of the chat it was
  asked from, with **Merge** and **Send back**. (Hermes gives a button's action no way to write in the chat itself.)
- If Hermes stops or restarts meanwhile, the command reads as *interrupted*, never as done.
- A command that cannot tell which repository you mean asks for it (below), with a button for each one.
- **A merge there has two steps.** `/foreman merge 7`, or the Merge button, checks the pull request with git and GitHub, usually
  in a few seconds; then a card shows the exact commit, the branch it goes into, a CI that is not passing and what the stored review says, with
  the answers above (*Merge*). Confirming checks everything again and merges that commit or nothing: if somebody pushed in
  between, nothing is merged. The card is answered once and lasts 30 minutes.
- Closing a pull request (`/foreman reject 7 --close`) prints what it would do and the command to type to confirm it.

The strip also says, before you type anything, which repository Foreman acts on in that chat, its branch and what waits
for you there; the pane starts with the same box, "This chat", lists that repository's changes first and folds the
others below. When the chat is in one repository and Foreman acts on another (you chose it, or the agent moved), it
says so and offers to point Foreman here.

In a terminal and in messaging chats a command runs and asks as before, a messaging chat you also have open in
Desktop included. A terminal session, or a chat in Hermes Mobile, that is open in Desktop at the same time follows
the rules above. With Hermes's
`plugins.isolation: host`, a command that went on in the background loses its chat once it was acknowledged: its
result is kept for `/foreman result`, but the notice may not arrive and a merge or a comment may be refused. The strip
needs Hermes Desktop 0.23.3 or later. A Desktop that cannot ask Foreman about a chat still shows the changes in the pane,
and says that the results are in the chat, with `/foreman result`.

## On your phone

- **In Hermes Mobile** you type the same `/foreman` commands, and what you get is messages and Hermes's own question:
  whether to merge, which repository, whether to allow a marked finding, whether to close a pull request. There is no
  pane, no card and no strip there. A command that takes more than 3 seconds says that it is working, and
  a review, asked for or chosen with **Review first**, takes the reviewer's time. If the phone lost its connection meanwhile,
  `/foreman result` prints the answer of a command that took that long. The merge question was tried on iOS; Android was not tried.
- **In a messaging chat** (Telegram, for example), the same commands and questions, with that platform's buttons.
- **Notices** that a pull request waits for you are messages from your own bot, once you turn them on (*Notifications*).

## Desktop panel

![At full width: the pull requests of the repository, and beside them one that is blocked, with its reasons](../docs/screenshots/panel-full-width-light.png)

*At full width. This image and the ones below are the panel's code rendered in a browser preview with scripted data.*

The pane has three views:

- **For you**: what needs your decision, of every repository, and nothing else open: the pull requests that are ready, and what
  the agent marked and asks you to allow, with its line. Under it, one folded line each: **Put off**, **Blocked** (the
  agent's turn), **In progress**, **History** (who ended each one, and where) and **Trials** (not counted). A repository
  GitHub did not answer for says so, with **Stop following** when GitHub does not find it.
- **Repository**: this chat's, with a menu to choose another one (search it, or paste its path); your branch with its
  verdict and the reasons, the open pull requests, the issues that none of them closes, and the switch that marks it as for trials.
- **Activity**: what you asked Foreman today in the open chat, each with its result. Another chat's is in that chat.

The changes are those of every repository. A merge that waits for your confirmation is confirmed in the chat that asked
for it: from another chat you see that the change waits for you, not its card. The number of what waits counts a question
asked in any chat; what it asks is read and answered in that one.

A change opens inside the pane: its place on the line, the gate's reasons with file, line and fix, the stored review
with its findings, what GitHub says and what is missing before it can merge. Nothing there claims that a merge will go
through: **Merge** checks everything again. What is read from GitHub may be about a minute old, and says when it was read.

**Full width** opens the same pane as a tab of the main area, with the list and the change you open side by side. While it
is in front, the side pane only says so and offers to bring it back.
It goes with the pane: closing the pane's own tab with ✕ turns Foreman's Desktop half off, and this one closes too.

**Settings**, in the pane's header, opens Foreman's page in Hermes's settings: when a second model reviews, how many times
a change goes back to the agent, how long the reviewer may take, who it is, and the notices, with a test. It changes the settings of the profile
of the chat you have open; where notices go stays in Hermes's own form. **Choose a model…** opens Hermes's model menu to pick the
reviewer, once Hermes lets Foreman use another model (`hermes plugins enable foreman`), and **Use Hermes's pick** goes back to the one
in Hermes's auxiliary models. **Notify me on this
computer** is off until you turn it on, for that computer only: one system notice when something new waits for your
decision while you are not looking at Hermes, without naming the repository. In the chat list, a number says how many
decisions wait in the repository of that chat, and a dot that Foreman is working there while that chat is on screen; a chat you have not opened since
Foreman was installed shows nothing, and one that Hermes compacted may stop showing it.

A status-bar chip says `Foreman · 2 waiting for you`. The pane's buttons do what the command does, without typing it and without filling the chat: **Merge #6** is
`/foreman merge 6` (the checks, then a card to confirm), **Not now** and **Review** (which
spends model tokens) run theirs, and the result opens in the pane. **Reject…** opens a form with the exact comment that
would be posted, a place for your note and whether to close the pull request; if another commit is pushed
or the comment changes meanwhile, nothing is posted until you read the comment again. A finding the agent marked has **Allow for 24 hours** and **Do not
allow**, with what your OK covers. An action belongs to the chat you are in, on screen or not; where
there is none, the button copies the command instead and says so. The buttons never switch views, and a repeated click
within a moment does nothing twice. The chip brings the pane forward. When the pane is registered, Foreman also clears a
remembered close of its pane (left, for example, by a layout the app assembled), so the pane comes back as a tab. If the gateway stops answering, the cards stay with a
`reconnecting…` mark until it answers again; if Foreman is not running for the profile, the pane says that instead. It never runs `gh`
or merges by itself (Foreman does, with every check of the command), and shows titles and events as plain text. It reads one read-only route,
`GET /api/plugins/foreman/pipeline`, every 2 s while the pane is on screen, every 15 s otherwise, never while the
window is hidden, and at the same pace asks for the commands of the chat in focus and of those whose strip is on screen. To preview it without Hermes:
`python examples/panel-preview/build.py`, then open `examples/panel-preview/index.html`.

Browser previews with scripted data:

| What waits for you | Rejecting | Narrow (360 px), dark |
|---|---|---|
| ![The For you view: a marked finding to allow or not, and a pull request that is ready](../docs/screenshots/panel-for-you-light.png) | ![The rejection's form, with the comment that would be posted](../docs/screenshots/panel-reject-light.png) | ![A pull request that is ready, at 360 px wide in dark mode](../docs/screenshots/panel-narrow-360-dark.png) |

![Foreman's page in Hermes's settings](../docs/screenshots/settings-light.png)

## SARIF reports as a source

Foreman can read a [SARIF 2.1.0](https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html) report, for
example from the `hermes-security` plugin, and add its results to the blockers. **It never runs the scanner**; it
reads the file you name:

```
hermes security-review export --scan <scan-id> --format sarif --out results.sarif
PYTHONPATH=<foreman checkout>/plugin python -m foreman.detector origin/main HEAD --sarif results.sarif
```

or in `.foreman.json` at the base, so the hooks, `/foreman` and CI all see it:

```json
{"sarif": ["reports/results.sarif"], "sarif_threshold": "error", "sarif_scope": "changed"}
```

- **Rule id** `sarif:<tool>/<ruleId>` at the first location's file and line.
- **Severity**: `security-severity` (0-10), else hermes-security's `properties.severity`, else the rule's
  `security-severity`, else `level`, else the rule's default level, else `warning`. A rule kept in one of
  the tool's packs (`tool.extensions`) counts like the driver's own.
- **Threshold**: results at or above it block, the rest are notes: `error` (7.0, default), `warning` (4.0) or a
  number.
- **Scope** `changed` (default): only results in files the change touches, results marked `new` or `updated`, and
  results with no location can block; older debt is a note. `all` lets every result block.
- **Never counted**: suppressed results, `baselineState: "absent"`, and a `kind` other than `fail`.
- **Stale**: a changed file more than 2 s newer than the report (working tree), or a head commit more than 120 s
  newer that touches other files (push, pull request, CI), adds a note; it does not block.
- **Missing or unreadable** (or over 20 MB, or not a regular file, or, when `.foreman.json` names it, a link that
  leads out of the repository), of a run that says it failed (`executionSuccessful: false`), with no runs (no tool
  was run) or with a run whose `results` is absent or null (the tool computed none; `results: []` is a clean scan):
  the verdict is `INCOMPLETE`, the hooks ask for approval, CI exits 2.
- **Shown on one line**: a rule id, a message and the tool's name lose their line breaks, control characters,
  bidirectional overrides and zero-width characters before Foreman prints them.
- **Protected**: the agent's writes to a report named in the base's `.foreman.json` are blocked, and editing those
  keys or a tracked report is a `check-changed` blocker.

## CI mode

```
cd <foreman checkout>/plugin
python -m foreman.detector origin/<base> HEAD --repo <the repository you check> [--check "<command>"] [--sarif FILE] [--sarif-threshold LEVEL] [--sarif-scope changed|all] [--strict] [--json]
```

Run it from Foreman's own folder, never from the repository you check: `python -m` loads a folder named `foreman`
from where it runs before any other, so a pull request that adds one would take the detector's place (until
2026-11-25 this page and the example workflow said to run it from the checked repository). On GitHub the action
does it for you: `uses: PedValme/foreman@<full commit SHA>` after a full-history checkout
([`action.yml`](../action.yml); there a marked finding fails the check unless `strict: "false"`). Either way, give
it a job of its own: a step that installs or runs the pull request's code before it can change the Python, the
shell or Foreman's own files. The change is read from where `HEAD` left the base (their merge-base), so a commit the
base gained later is not taken for the pull request's; with several merge-bases, against the base itself. A clone too
short to hold the change's whole history (`fetch-depth`) is refused, and the action refuses a `pull_request_target`
run that checked out the base itself, where there is no change to read. Exit
codes: **0** clean, **1** at least one blocker, **2** the run could not be done (not a repository, git failed, a
history cut short, an unreadable SARIF report). There is no `/foreman allow` in CI: a finding marked
`foreman:allow` is listed as "marked `foreman:allow`: needs a reviewer's OK in the pull request", exits 0 and, under
GitHub Actions, becomes a `::warning` annotation; `--strict` makes them blockers, and the workflow to copy runs with
it, as the action does by default. With `--json`, such a run's verdict is `NEEDS YOUR OK` (exit 0) without
`--strict`, and `BLOCKED` (exit 1) with it.
[`examples/foreman-check.yml`](../examples/foreman-check.yml) is a workflow to copy (full-history checkout, actions and
Foreman pinned by commit SHA). Make it a required check, and protect `.github/workflows/` (CODEOWNERS with required
review, or a ruleset): a pull request runs its own copy of the workflow, so an unprotected one can edit or skip it.

## Configuration

| Where | Key | Default | What it does |
|---|---|---|---|
| `.foreman.json` (read at the base) | `check` | none | the check command to protect (`check-changed`) |
| | `sarif` | none | SARIF report paths to read |
| | `sarif_threshold` | `error` | `error`, `warning` or a number 0-10 |
| | `sarif_scope` | `changed` | `changed` or `all` |
| `.foreman.json` (read from GitHub, at the base and the default branch) | `agent_merge` | none | `{"check": name, "app": number}`: [the external check](#letting-the-agent-merge-under-an-external-check) under which the agent merges its own pull request |
| plugin settings | `auto_review` | `off` | `off`, `merge` or `finish` (see *Second-model review*) |
| | `max_bounces` | `3` | how often a change goes back to the agent with `finish` |
| | `review_minutes` | `0` | minutes a review may take, all its tries together, 1 to 30; `0`: the timeout set in Hermes's auxiliary models, or 3 minutes |
| | `reviewer_model` | empty | optional: a reviewer model picked in Foreman's settings page or typed by hand, overriding the **Foreman review** pick in Hermes's auxiliary models |
| | `reviewer_provider` | empty | its Hermes provider id, when not your active one |
| | `notify` | `off` | `on` or `off` |
| | `notify_to` | empty | a `hermes send` target |

Plugin settings live under `plugins.entries.foreman.settings` in `config.yaml`, on the plugin's page in Hermes
Desktop, or via `hermes config set plugins.entries.foreman.settings.<key> <value>`.

## What it does on your machine

- **Runs `git`** as a subprocess, read-only (`diff`, `diff-tree`, `log`, `ls-files`, `ls-tree`, `rev-parse`, `rev-list`,
  `merge-base`, `cat-file`, `show`, `show-ref`, `status`, `remote`, `symbolic-ref`, `for-each-ref`, `check-ignore`,
  `config --get` and `--get-all`, `hash-object` without `-w`), in the repository the agent works in. It never commits, pushes, merges or changes your repository by itself. Its
  `git` and `gh` subprocesses get an allowlisted environment (`PATH`, home, locale, temp, the OS's own variables,
  `XDG_*` directories, `SSH_AUTH_SOCK` and `GIT_*`; for gh also `GH_*`, the GitHub tokens and proxies), never a
  copy of Hermes's: a program a repository's config makes git run (`core.fsmonitor`, a hook) does not see your model
  provider keys.
- **Reads files** of that repository: untracked files (up to 500; those over 512 KB, up to 4 MB in all, or 10 MB when
  `git add` names them; a text file past that makes the verdict `INCOMPLETE`, unless the commit's `git add` names others) to look for secrets and markers, the
  file a `write_file` would replace, `package.json`, the Makefiles and what they include, `tox.ini`, `.gitattributes`
  and `.foreman.json` at the base and as changed, the first bytes of a changed file git shows as binary, the SARIF
  reports you name, a commit message file given with `-F`, and `.git/MERGE_HEAD` while a merge is in progress (which
  commit is coming in). It may read a non-ignored `.env` to warn before it
  is committed; its values are never printed or stored, and a review of your working tree sends the names of its variables,
  not their values. A `.env` that is part of a pull request, or of another branch you name, is sent as the rest of its diff.
- **Reads the session's working directory** through a Hermes internal (`tools.terminal_tool.get_session_cwd`), guarded,
  then the public `ctx.session_cwd()` and `resolve_agent_cwd()`. `/foreman use` lists the directories directly inside
  the session's directories to find git repositories.
- **Reads Hermes's config** through Hermes's own APIs: its plugin settings (`ctx.get_config`: `auto_review`,
  `max_bounces`, `review_minutes`, `reviewer_model`, `reviewer_provider`, `notify`, `notify_to`), and through Hermes's config reader
  (`load_config_readonly`) your main model and provider, the models and providers you let this plugin ask for
  (`plugins.entries.foreman.llm.allowed_models` and `allowed_providers`), the first fallback's provider and model names (from
  `fallback_providers` or the older `fallback_model`, and whether an entry sets a `base_url`, whose value is not
  used), the provider and model picked for **Foreman review** (`auxiliary.foreman_review`), `agent.max_verify_nudges`, and `plugins.disabled`, to know whether you turned Foreman off; nothing else of it.
- **Other parts of Hermes it imports**, each guarded, beyond the ones named here: `gateway.session_context` (which
  chat a command comes from), `terminal_backends.process_registry.process_registry` (an internal: the folder a background
  process started in, when the agent writes a gated command to it), `hermes_constants` (Hermes's own folders, to keep them out of what it offers), `plugins.plugin_storage` (its data directory) and `hermes_cli.plugin_events` (tells the
  Desktop panel that its data changed).
- **Writes Hermes's config only for its own settings, when you change them**: `/foreman notify on|to|off` saves `notify`
  and `notify_to`, `/foreman auto-review on|off` saves `auto_review`, and the plugin's method for its Desktop interface (`plugin.foreman.act`) can save `auto_review`
  (`merge`, `finish`, `off`), `max_bounces` (1 to 10), `review_minutes` (0 to 30), `notify` (`on` only with a destination already set), and
  `reviewer_model` with `reviewer_provider` (the model you pick, only if Hermes granted it, or both empty), and no other key. They go under `plugins.entries.foreman.settings` with `ctx.set_config` (Hermes writes them to
  `config.yaml`). No other command changes your config.
- **Writes files in its Hermes plugin data directory** (`~/.foreman` if Hermes provides none), and nowhere else but a
  temporary copy of a SARIF report (below):
  `foreman-grants.json` (findings waiting for you, the exceptions you allowed and the ones you did not: rule, file, line,
  message, no file contents) and its empty lock file `foreman-grants.json.lock`, `foreman-board.json` (the repository pinned per session and the last ten used: paths only), `reviews/`
  (the last review of each target, with quoted diff lines; `reviews/cache/` keeps up to 300, and `reviews/blocks/` each block until its reviewer takes it back), `pipeline.json` and
  `pipeline-meta.json` (each change's stages and events: repository, branch, pull request number and title, short
  finding summaries, what GitHub last said of it and which ones you put off; when each repository last answered; at most
  200 changes and 50 events each), `running/` (the last commands sent from Desktop, and those of Hermes Mobile that took 3 seconds or more,
  as typed, with their output and whose they are: the chat, the user's id Hermes gives and the profile's folder; at most 30, for a day; and when the panel last asked for its data), `foreman-notify.json` (the last 30 sends, with
  notifications on), `foreman-asked-review` (empty: that you were asked about the second model), a reject comment in `outbox/` until `gh pr comment` has read it, and a message in `notify/` while
  `hermes send` runs. The agent's writes and terminal commands that name these files are blocked; the guard matches
  text, so a glob, a relative path after `cd` or Hermes's `execute_code` gets past it. For a pull request or branch
  that is not checked out, a SARIF report committed there is copied to a temporary directory of the system, read,
  and deleted.
- **Runs the GitHub CLI (`gh`) only for a `/foreman` subcommand you type, what you do in the pane, the repository or
  change the pane is showing** (read again about once a minute while it is on screen)**, or the agent's own merge**, with its own login, in the repository's
  directory. For that merge, inside the hook and only to read: `gh api graphql`, `gh api repos/<owner>/<name>/commits/<sha>/check-runs`, `gh pr view`
  and `gh pr diff`, when the agent types the one command that `agent_merge` lets through (in any repository: only GitHub says whether the option is there), and `gh pr view` when it types another and your clone's default
  branch has that option. Reads: `gh repo view`, `gh pr list`, `gh issue list`, `gh pr view`, `gh pr diff`, and before a merge
  `gh api repos/<owner>/<name>/rules/branches/<base>` (whether the base branch has a merge queue). And when you type
  `/foreman` or `/foreman pipeline`, or the pane shows what waits for you, `gh api graphql`: one read-only request per
  repository, at most ten at once and once a minute for each (less often after a failure), for the state, the commit, the base, the
  title and the checks of its open pull requests and of the changes Foreman follows. The repositories are those of the changes
  on the line, the ones you used last and the ones inside the chat's folder. This one never from a hook and never on a timer. Foreman never reads
  `gh`'s token or configuration, nor any other credential.
- **Writes to GitHub only on your command**: `/foreman merge` runs `gh pr merge` (after your confirmation or typed
  `--yes`; `--delete-branch` also deletes the pull request's branch on GitHub; your local branches and worktrees stay as
  they are), `/foreman reject` runs `gh pr comment`, at once when it is typed (and `gh pr close` with `--close`, after confirmation).
  These run through Hermes's terminal tool (`ctx.dispatch_tool("terminal", …)`), never from Foreman's own subprocess,
  and never on the agent's request. A merge that `agent_merge` lets through is the agent's own command, run by the agent.
- **Model calls** only through Hermes (`ctx.llm`; Foreman never sees your keys), when you ask for a review
  or, with `auto_review` `finish`, in the agent's turn; never by a merge: one call per exact diff, sending the bounded diff, the pull request or branch title,
  commit subjects (for a branch) and the detector's findings to the provider you configured. It spends tokens. With
  `finish`, the agent's tool makes at most `max_bounces + 1` reviews per change until you merge, reject or
  review it yourself. A review whose provider answers "overloaded" or "rate limited" (HTTP 429, 500, 502, 503 or
  529) is tried up to two more times, 4 s and 12 s later, if they fit in the reviewer's minutes, before it is reported as not run.
- **Notifications**, only after you turn them on (`/foreman notify on`) or ask for a test: one `hermes send --to <target> --file <message>` per
  pull request event, through Hermes's terminal tool, at most 60 s each, one at a time and in the background: no command waits for them. One that
  failed is not tried again. One that was not tried yet (it happened inside a hook, or Hermes ended meanwhile; it waits 2 s for the one on its way) stays in
  Foreman's files and goes with your next `/foreman` command or Foreman tool call. One that was on its way when Hermes ended is
  sent again by the next one, so it may arrive more than once: three tries at most, each by another process, the last one behind the other notices. Turning notices off stops the ones that wait. Your
  Hermes and your own bot deliver it; what Hermes answered (e.g. the chat id) is shown by `/foreman notify`.
- **Desktop panel**, only when its Desktop half is on: polls `GET /api/plugins/foreman/pipeline`, a read-only route
  Hermes mounts for the plugin, which returns a bounded, sanitised snapshot of Foreman's own `pipeline.json`, and notes only
  when it was last asked. The route cannot tell which chat asks, so it returns no command, output or card. It also calls `plugin.foreman.where`, a read-only method of the
  plugin: for the chat on screen and its folder, the repository Foreman would act on, its branch and what waits there.
  Neither of these calls the network. `plugin.foreman.read` answers what the pane asks about: the
  day's commands of one chat, the one Hermes let this window control (never those a user sent from a messaging app), your
  repositories, one repository, one change, the comment a rejection would post, what waits for you, and Foreman's
  settings as they count now (with who would review, and the destination and the last notice as `/foreman notify` shows
  them). For a repository,
  a change or a rejection it runs your own `gh` (its open pull requests and issues, or one pull request), about once a
  minute at most for each while the pane shows it, and sooner only when you ask again or one of that repository's changes moved on Foreman's line; it never calls a model,
  and keeps its answers in memory only. It writes one thing: when the pane asks what waits for you, what GitHub said of your
  changes, and what Foreman found reading their commits in your clone, are saved in `pipeline.json`. A button calls `plugin.foreman.act`, which starts one action of a closed list (verdict,
  review, merge, confirm or cancel a merge, merge over the block its card showed, review first, reject for the commit and the comment that were shown, allow or not a marked finding, "not now" and back for the commit that was shown, choose a
  repository) exactly as its command does. The settings page uses it for three settings, the reviewer and a test notice. Hermes opens it only to a window that may control that chat, and the agent has
  no way to it.
- **Keeps in Desktop's own storage for the plugin** (`ctx.storage`, on that computer): the view you left open, whether
  "History" and "Put off" are open, the ids of the last 100 commands you read or dismissed, whether notices of this computer are on,
  that the pane came forward once, and for up to 200 chats which repository Foreman acts on there (its path and name, and
  the ids of its changes, which carry the repository's name and the pull request's number or the branch), for the number in the chat list.
- **Posts in the chat a command was sent from** (`ctx.post_message`): in Hermes Mobile, that a command is working, and
  in that same message how it ended; in Desktop, that one that went on in the background is ready. No other chat.
- **Threads inside Hermes, and no process of its own that stays**: `git`, `gh` and `hermes send` end with the call that
  ran them. One thread per command sent from Desktop, until it ends, with another that writes in its record every 5
  seconds that it is alive; at most 12 at a time for what the pane reads; one each time the interface asks which
  repository a chat is on; three for the board's `gh` reads, and up to ten for the moment that GitHub is asked how your
  changes stand; a 3-second timer for a command in Hermes Mobile; and one per
  remembered folder that asks whether it answers, left behind when a network share does not. None runs on a schedule:
  what repeats is the panel's polling, while it is on.
- **No network calls of its own** beyond the `gh` commands, the review's model call and the notifications above; no
  telemetry, no stored credentials.
- **Registers** two hooks (`pre_tool_call`, `pre_verify`), one slash command (`/foreman`), two tools
  (`foreman_check`, `foreman_review`), one auxiliary task (**Foreman review**, to pick its model), three methods for its
  Desktop interface (`plugin.foreman.where` and `plugin.foreman.read`, read-only, and `plugin.foreman.act`) and the
  panel's read-only route. In Desktop: the pane, the strip above the chat box, the number in the chat list, the
  status-bar chip, the entry **Foreman: show the line** in the command palette and a page in Hermes's settings; **Full
  width** opens the pane as a tab. It declares two capabilities, `llm.model_override` and `llm.provider_override`, used
  only by the review.

## Known limits

**What the detector does not see** (the second-model review may):
- in Python: an expected value changed (`== 100` to `== 1000`), a check that was loose already made looser, a looser check about the same value under
  another name, a weakened fixture or mock, a helper made looser (one in the same file is seen only when it is left with no check), a new test that is weak from the start. A test with fewer checks, or gone from a file that keeps others, is a note, not a block;
- in any other language: emptied test bodies, removed or loosened asserts, commented-out tests, a test function deleted from a file that
  still exists, a `return` at the top of a test;
- a rename it does not know (`test_x` to `tst_x`; in Python the note says that the test is gone), a decorator it does not know;
- tests switched off by selection: `-k 'not x'` in pytest `addopts`; in a `package.json`, a `jest` setting outside
  those that choose the tests (a `moduleNameMapper` or a setup file that stubs code out), or Jest's settings in a
  `package.json` with neither test scripts nor a `jest` key at the base;
- a soft failure (`|| true`) on the same line as a test run it does not cover (`pytest; rm -f x || true`) is refused:
  write the two on their own lines;
- a deleted fixture (`tests/fixtures/`, snapshots, test data): not test code, so its deletion is not a finding, even
  when a test needed it;
- without `.foreman.json`, a `noxfile.py` or a test command in `pyproject.toml` or `setup.cfg`; with it, the entry
  point it names, not everything that entry point runs;
- in a Makefile, an include whose name comes from a variable, the `MAKEFILES` variable, or an include a Makefile
  run from elsewhere (`make -C sub`, `make -f sub/Makefile`) resolves from that other folder; in a change of very
  many folders, only the root's and each file's own folder's Makefiles are asked whether they include it; a pattern
  with a bracket (`include ci/suite[12].mk`);
- a Jest project's `displayName` when the check picks projects by name (`--selectProjects`);
- secret key/value guesses inside test files (only real credential formats count there); outside them, a key that
  names a secret's reference rather than holding one (`tokenEndpoint` with a path as value, `PASSWORD_SELECTOR`,
  `password_label`, `SECRET_ARN`) is not told apart from a secret: it is a `secret` finding that a person allows
  once with `/foreman allow`. Only Kubernetes and Helm keys that name a Secret object (`secretName`,
  `existingSecret…`), in a YAML file, with a lowercase DNS-1123 name as value (`my-tls-cert`, not hexadecimal
  digits alone) are let through;
- for a pull request that is not in your clone, read from GitHub's diff: only the files that decide what the check
  runs (`package.json`, Makefiles, `tox.ini`, the files the configured check names, `.foreman.json`) and a workflow or
  composite action (`action.yml`/`action.yaml`) whose added `if: false`, `continue-on-error: true` or soft failure needs
  more than the diff's context are rebuilt, from the version the diff was made against. When the clone lacks that version
  and the base's own differs from it, or the diff does not apply, or the base branch itself is not in the clone, the
  verdict is `INCOMPLETE` until you fetch. Other files are read from the diff's lines only;
- in a workflow, a step's `run:` value is read as YAML gives it to the shell (plain, quoted with its escapes and
  line folding, literal `|` and folded `>` blocks with their indentation indicator), and a soft failure (`|| true`,
  `; true`…) counts on the command line whose failure it tolerates (`\` continuations, and a line ending in `||`,
  `&&` or `|`, joined with the next; inside `bash -c '…'` too): a step runs with `bash -e`, so a later
  `rm -f x || true` does not let an earlier failing test pass; an unquoted `# comment` is not read. A heredoc's or
  a PowerShell here-string's body is data, unless a shell reads it (`bash <<EOF`); a `<<` inside quotes, `$(( ))`,
  `(( ))` or `[[ ]]` starts none. A `bash -c` string is read three levels deep: a fourth `bash -c` inside it is
  not. A YAML alias or merge key (`*name`, `<<:`) in a step or job being judged, and a YAML form this reader does
  not implement (a tag, an anchor, a flow collection, an unknown escape) around a test runner, make the verdict
  `INCOMPLETE`: anchors are not resolved. `set +e`, or a shell other than bash, sh or PowerShell, is not read;
- in a workflow, a test runner counts only where a command starts (after `&&`, `;`, `|`, environment assignments and
  wrappers such as `python -m`, `npx`, `uv run`, `pnpm exec`, `timeout` with the options they take before the
  command; inside `bash -c '…'` or `sh -c "…"` too; behind a Unix or Windows path and with a Windows suffix such as
  `.\.venv\Scripts\pytest.exe`, in any case), never inside an argument: an action a step `uses:`, a reusable
  workflow it calls, or a script a command runs is not read, so a test run there is not recognised. Behind a program
  Foreman does not know, a runner's own name as a word (`docker compose exec app pytest`) counts as a test run; behind
  one that prints, reads or installs (`echo`, `cat`, `pip install`), it does not.

Markers covered: pytest (`skip`, `xfail`, `skipif`), unittest (`skip*`, `expectedFailure`, `skipTest`, `raise
SkipTest`), Jest/Vitest/Mocha/Jasmine (`.skip`, `.only`, `.skipIf`, `xit`, `xtest`, `xdescribe`, `fit`, `fdescribe`
called as functions (not a method or a definition of that name such as `model.fit(X, y)`; `fit` and `fdescribe`
count only in JavaScript/TypeScript test files and in the files that run the check), and `this.skip()`), Go
(`t.Skip*`, also a testify suite's `s.T().Skip*`), Rust (`#[ignore]`), JUnit (`@Disabled`, `@Ignore`), and in Python files imported or
aliased decorators (`@skip`, `@u.skip`, `@mark.skip`, `@mark.skipif`) and `pytestmark = mark.skip`. A conditional skip (or `pytest.importorskip`) in a new test
file is allowed; added to an existing test it is blocked. Outside test files a marker counts only as code: one inside
a quoted string or a comment does not, except in the files that run the check (CI workflows, Makefile, `tox.ini`,
`noxfile.py`, `package.json` and similar), where a command can write it into the tests and it counts as written.
An exception for a skip called inside a test is bound to that test when its definition is found. In a pull request
read only from GitHub's diff, the file is not read: the definition is found only among the eight lines above the call
in the same hunk of the diff. Otherwise the exception is bound to the line and the next one only, so the same call
followed by the same line in another test of that file is covered by it.

**What the gate does not follow:**
- commits made by an interpreter (a script calling git, Hermes's `execute_code`), git aliases or other tools are not
  seen at that moment, nor are other git verbs that create commits (`merge`, `cherry-pick`, `rebase`, `am`, `pull`,
  `stash`, `commit-tree`); a plain `git push` or `gh pr create` of that branch still sees what they committed;
- the gate reads the command as written: a git or gh call hidden behind an escape, a variable or `xargs` (`g\it`,
  `$G commit`, `… | xargs gh`), or a `gh` alias, is not recognised, nor a script in a heredoc inside a quoted
  substitution (`OUT="$(bash <<'EOF' …)"`). A place it cannot know (`cd -` before any `cd` in the same line,
  `pushd` through the stack) is refused with a request to name the repository; `GIT_DIR`, `GIT_WORK_TREE`,
  `GIT_INDEX_FILE` and git configuration exported earlier are not followed;
- `git push --follow-tags` (or `push.followTags`) is read for the annotations of the annotated tags on what it pushes
  whose target that remote's branches do not have yet (as this clone knows them; Foreman does not ask the remote).
  A tag the remote lacks on history it already has is not read; past 500 such tags it asks a person;
- a line of a heredoc that starts with a gated command (`git push origin main` in a code block) is read as that
  command, also when the heredoc only writes a file: the file may be a script. Not when `cat` writes it to a Markdown
  file (`cat > notes.md <<'EOF'`) and the rest of the line only has commands that run no file (`git add`, `git commit`,
  `gh pr`, `mkdir`, `echo` and a few more, with no pipe and no substitution but a message written as
  `"$(cat <<'EOF' … EOF)"`): that is text. A shell given that Markdown file in a later command runs what it holds
  unread. Write other files with the edit tool;
- a commit message on standard input is read when the line holds it (the last input redirection is a heredoc or a
  here-string the shell does not expand); from a pipe or a file, a person is asked;
- `gh pr create --head <branch>` reads that branch as this clone has it, locally and on each remote; a branch the
  clone does not have asks a person;
- the base a push or pull request is compared with comes from the local remote-tracking refs and upstream: an agent
  that moves them (`git update-ref refs/remotes/origin/main HEAD`, `git remote set-head origin <its own branch>`)
  narrows what is inspected (a wildcard refspec, a
  configured `remote.<name>.push`, `remote.<name>.mirror` or `push.default=matching`, also given with `git -c`, asks
  you; a local branch as upstream is ignored);
- git's attributes can make git show no diff for a file, or store something other than the file. A file git shows
  as binary is read as text all the same, unless its name says it is binary (`.png`, `.zip`, `.bin`, `.docx`,
  `.safetensors`…) or it is over 1 MB, binary by its content and not named as text, and a line
  added to a `.gitattributes` that does either (`-diff`, `binary`, `filter=`, `working-tree-encoding=`, a `diff=`
  driver that is not one of git's own) is a `check-changed` finding, unless it names such files (`*.png binary`);
  so is a `.gitattributes` with such a line moved to another folder. A file under a binary's name is read as text when what it
  publishes is text by its content (no NUL byte in its first 8000 bytes), whatever attribute marks it. What still
  follows the attributes: such a file over 1 MB, or one added and removed again within the pushed history; the
  diff the second model reviews, which leaves out a file git shows as binary; a clean filter the base already
  had, which stores a pointer in place of a file it newly matches; and a pull request that is not in your clone,
  read from GitHub's diff, where a file whose name is not a binary's shown as binary makes the verdict
  `INCOMPLETE` until you fetch it. Objects
  swapped with `git replace` are read as they really are;
- the commit that concludes a merge is read for what the resolution itself does when a remote already has the
  commits that come in: their own changes are not that commit's (a merge of commits no remote has is read whole,
  as any commit). A `MERGE_HEAD` left or written by hand has the same effect as the merge it names;
- a branch that follows the base branch itself (`git checkout -b topic origin/main`) and is pushed to a branch of
  its own is read against that branch on the remote, or from where it leaves the base branch when the remote has
  none. That holds only for a command that leaves no doubt about where the push goes (one local branch, a plain
  destination, no flag or setting that moves it); any other, and a forced push to a branch the remote does not
  have, is read against the base branch's tip, where what the base gained since reads as the branch's doing. A branch
  that follows another long-lived branch (`develop`) is read against that one's tip, also when pushed under a new
  name the remote does not have yet; pushed to another branch the remote has, against that branch's tip there;
- the first push of a branch that follows none (`git checkout --no-track -b topic origin/develop`) is read from where
  it leaves what that remote already has, on any of its branches: what another branch published is not read again, also
  when no one reviewed it there. It is read from the default branch when it goes to a branch the remote has, when two
  published branches meet in it, or when the command leaves a doubt about where it goes. A pull request is read
  against its own base. The branches are the ones this clone knows, anything it keeps under that remote's name included;
- a first push to a remote that has none of the history (no branch of it in the clone, as after `git init`) is read
  for secrets across the whole history it sends, and asks a person for the rest; past 5000 commits it asks without
  reading;
- in a fork, the base is the parent's default branch when the branch left from it later than from the fork's own:
  the remote named `upstream`, or the one `gh` noted as the base. What is on that remote's default branch is taken
  as published, also when the remote is not really a parent;
- `git push --recurse-submodules=on-demand` (or that setting) publishes a submodule's commits too: only the
  repository the command runs in is read. In a partial clone (`--filter`), git may fetch an object it needs to
  show a diff from the clone's own remote;
- a push to a remote that lacks commits of the base branch publishes those as well: their messages are read, their
  files are not;
- a push is read against what the remote already has of the branch. Once the base branch came into the branch (a
  rebase onto it, a merge of it), it is read from where the branch leaves the base branch, and what changed since
  the branch's last push still counts except in the files the base branch's own incoming commits touched. When the
  remote's default branch cannot be named (no `origin/HEAD`, `main` or `master` in the clone), the push is read
  from the branch's last push only, and what came with the base branch is reported as the branch's;
- test collection switched off through configuration other than the cases in the table (`pytest.ini` `addopts =
  --collect-only` or `python_files`, `collect_ignore` in `conftest.py`, a `load_tests` that returns nothing);
- `core.hooksPath` written straight into `.git/config`, or the hook files deleted;
- a gated command hidden inside a script file; `GIT_INDEX_FILE` or `GIT_DIR` exported earlier, git configuration
  exported earlier or given with `--config-env`, or set in the environment in front of a commit;
- Hermes's `config.yaml` written through a path that does not name it (a relative `config.yaml` from a directory
  inside a Hermes home the line did not `cd` into, a symlink, a variable other than `$HOME` or `$HERMES_HOME`), by a
  script, or by a program Foreman counts as a reader (`sed` with a `w` command, `jq`'s or `yq`'s output redirected
  elsewhere and copied back by a later command);
- hook-disabling variables set in the shell profile or by a script, or a hook manager's own config switching hooks
  off;
- a SARIF report replaced by a separate command (`cp empty.sarif results.sarif`): generate it in a CI step the agent
  cannot edit;
- a branch that follows a base other than the default branch (`develop`) is compared with that base's current tip,
  so once the base moved ahead with a change to a test, the push is refused for it;
- in a Hermes home that is itself a git repository, git commands on the whole folder (`reset --hard`, `stash`,
  `checkout -- .`) are not read as writing its `config.yaml`;
- a push branch the shell fills in is read only when it is the current branch exactly as `$(git branch
  --show-current)`, `$(git rev-parse --abbrev-ref HEAD)` or `$(git symbolic-ref --short HEAD)` (or in backticks),
  as `HEAD`; any other asks;
- in YOLO mode or with approvals off, the cases that ask a person pass without one.

**Where it runs:**
- With a remote terminal backend (Docker, SSH) the repository is not on the Hermes host: every gated command asks
  for approval; `gh pr merge` runs on the backend (`--match-head-commit` still limits it to the inspected commit);
  `/foreman reject` cannot hand its comment file to `gh` there and shows the text instead; notifications are not sent.
- The end-of-turn check reads up to three repositories the turn changed; with `finish`, the review reads the first.
- Repository resolution: a repository pinned with `/foreman use` first, then the terminal's recorded directory, the
  repository of the agent's last gated git command in this chat (kept in memory for one hour; another chat inherits
  nothing), `ctx.session_cwd()`, the process directory (CLI and TUI only) and `resolve_agent_cwd()`; never Hermes's
  own home. On messaging platforms the remembered repository is not used (Hermes gives the typed command a different
  session key): `/foreman use` or `--repo` there.
  When nothing qualifies, Foreman says it cannot tell and asks for a path or `workdir`. When a slash command reaches a
  running gateway before the agent has used the terminal in that session, use `/foreman use <path>`. When the Hermes
  home is itself a git repository (your project lives there), the message says so: pin it with
  `/foreman use <path>` (after that, `--repo` names it too), since Foreman never picks a Hermes home on its own.
- In a shared chat, anyone Hermes authorises can type `/foreman merge … --yes`: restrict who can talk to your Hermes.
- The agent's merge is blocked as `gh pr merge` (but for the one command of `agent_merge`) and as `gh api` to GitHub's merge endpoints (`-X PUT …/pulls/7/merge` or
  `…/merge-async`, `POST …/merges`, a GraphQL `mergePullRequest` or `enablePullRequestAutoMerge`; a GraphQL query
  Foreman cannot read whole counts as one, also one the shell writes when it runs, `-f query="$(cat q.graphql)"`). Not blocked: an approval with `gh pr review --approve`, a merge through
  a `gh` alias or extension or another client (`curl` to the API), a query file changed between the check and the
  call, or a direct `git push` to the base branch (inspected only as a push). Protect the base branch on GitHub
  (required pull request and checks).
- Foreman's state (stored reviews and their cache, the pipeline, the grants) is plain files: a deliberate write that
  gets past the text guard (for example through `execute_code`) could forge a stored PASS. The guard is best effort;
  the required CI check is where independence is real.
- In a repository without tests the gate can catch only secrets and hook bypasses; the board and `/foreman status`
  say so, and the second-model review is then the main check.

**The review** can miss things, and an exact quote can still back a wrong conclusion: read the findings. The
same-model warning compares with the main model in your config, not one you switched to inside a session.

## Coming from 0.2.3

What 0.3.0 brings, all in one place.

**New**

- **A merge never waits for a model.** From your command to the question, and from your answer to the merge, only git and GitHub count, with 60
  seconds each time.
- **The second model is off as installed, and Foreman asks you once** whether you want it. You also decide who reviews and how long it may take.
- **You have the last word over the reviewer**: after reading what it found you can merge anyway. The gate's own verdict still has no way around.
- **The pane shows only your turn**, says how many changes wait for you, and follows what happens on GitHub: what was merged or closed there
  stops waiting.
- **You may let the agent merge** its own pull request while an external check that you name is green. Off unless your base branch says so.

**What to do when you update**

- **If you counted on a review before each merge**, turn it on: `/foreman auto-review on`. It is suggested then, and no longer starts by itself. A level you had
  saved stays.
- **Nothing else.** The exceptions you allowed and your settings stay.

The detail is in [what changed in 0.3.0](#what-changed-in-030).

## Coming from 0.1.0

What 0.2.3 brought, all in one place; then read [what 0.3.0 adds](#coming-from-023).

**New**

- **You decide from a pane in Hermes Desktop, without typing a command**: what waits for you, your repository and what you asked
  for today, each change with its reasons, and buttons to merge, reject, review and allow. It also opens at full width in a tab.
- **A merge is held to the commit you saw.** In Desktop, the check and the review run in the background; then a card names the
  exact commit, and confirming it checks everything again and merges that commit or nothing.
- **A slow command no longer holds the chat** in Desktop, or runs twice there. `/foreman result` prints what it answered.
- **From your phone**, in Hermes Mobile, `/foreman` asks with Hermes's own question and you answer there (tried on iOS).
- **You can say no** to a finding the agent marked (`/foreman allow --deny <id>`), and the agent is told to fix it.
- **A settings page**, a number in the chat list for what waits in each chat, and notices of your computer if you turn them on.
- **It finds the repository or asks which one**, and says in its reply when it is not the one the chat is in.

**Better at its job**

- **It refuses less of what is not your doing**: a push after a rebase or a merge of the base branch, a history
  scrubber's marker.
- **It misses less**: commands after an apostrophe in a comment, inside substitutions or through `gh api`, changes hidden by
  git attributes, Jest's settings in `package.json`, what a Makefile includes.
- **A review that failed is never a pass**, and a review of your working tree does not send the values in a `.env`, only the names.

**What to do when you update**

- **It needs Hermes 0.23.4 or later.** An older Hermes keeps the version of Foreman it has.
- **Allow your exceptions again.** The ones you allowed in 0.1.0 no longer count: Foreman asks about each one.
- **Expect some new questions**: a few commands that 0.1.0 let through unread now ask you first.
- **In CI, run the detector from Foreman's own folder**, or use the action: see *CI mode*. If you copied the old workflow,
  change it.

The detail, version by version:

## What changed since 0.3.0

- **A Python test made weaker is refused, with no model.** `assert total == 100` turned into `assert total > 0`, a body replaced by `pass`,
  `ValueError` widened to `Exception`: until now only the review could see it, and it is off as installed. Now each test is
  compared with its own previous version, and `test-weakened` stops the commit, the push, the pull request and the check in CI. If the change is right, allow it as
  any other finding. A test with fewer checks or a test that is gone is told to you before a merge, and blocks nothing (#209).
- **A Python test switched off without touching its body is refused too**, as `test-skipped`: `__test__ = False`, its name deleted or bound to something else, its class
  no longer collected, no cases left in its `parametrize`. And a test file left with no test is refused, as deleting it already was.
- **A text saved as UTF-16 is read.** It is what `>` writes in Windows PowerShell 5.1: git takes it for a binary, so a token in it gave no
  finding and no notice. Now a file that starts with a UTF-16 mark is decoded, untracked, staged, committed or only in the history. One over
  1 MB, or that does not decode, makes the verdict `INCOMPLETE` and says which file it is. By Anshieee (#191).
- **A model's name under `tokenizer` is no longer taken for a secret** when it has capitals or an underscore (`meta-llama/Llama-3.1-8B`, `cl100k_base`), in
  the tests too. A value that looks generated, or starts like a token, is still refused there. By codewithshreyasshetty (#208).
- **The word for "password" in a translation file is no longer taken for a secret** in `lang/`, `langs/`, `l10n/` and `_locales/` either (Laravel, browser
  extensions), as already in `locales/` and `i18n/`. By wuqi296441342 (#215).

## What changed in 0.3.0

- **One number says what waits for you, and it follows GitHub.** A pull request closed or merged there went on waiting, and one that
  was ready was not counted unless someone had asked to merge it. Now a view you open asks GitHub how your changes stand,
  whichever tool opened them; the panel, the chat list and `/foreman` say the same number, and what could not be checked is
  said beside it. `/foreman later <pr>` takes one off the list until it changes.
- **What is not your turn is out of the way.** The panel opens with your decisions; put off, blocked, in progress and history are one
  folded line each, of every repository, and each row says why it is there. A repository for trials (`/foreman trials on`)
  counts nowhere, with the same gate, and one that GitHub does not find can be left. A renamed one is followed.
- **You can pick the reviewer in Foreman's settings page**, in Hermes's own model menu. And a `reviewer_model` that Hermes did not
  let Foreman use no longer sends the review to the chat's own model: Hermes's pick for Foreman review does it.
- **A review says which model really answered.** When the reviewer you set had no quota left and Hermes answered with another
  model, the review was still shown as the one you set. A reviewer of the chat's own provider is now asked for by its provider too.
- **An exception that left the code stops waiting for you**, once its branch was read whole without it or its pull request ended.
- **A large new file is no longer read as clean.** An untracked file over 512 KB was skipped with no notice. Now
  `git add <file> && git commit` reads the large files it names, up to 10 MB in all; elsewhere 4 MB are read. A text file
  that was not read makes the verdict `INCOMPLETE`. A large binary file is left out, as before.
- **A Markdown file written with a heredoc is text.** `cat > docs.md <<'EOF'` with `git push origin main` in a code block
  was refused as that push. It is still read when anything else on the line could run the file.
- **A branch cut from `develop` without tracking it is not refused for what `develop` already published.** Its first
  push was read against the default branch; now it is read from where it leaves what the remote has.
- **More than 500 untracked files are no longer read as clean.** Foreman reads the first 500: a secret in a later one
  passed in `git add <file> && git commit`. Now the files that `git add` names are read first, and when it does not name
  them (`git add -A`, a pattern) a person is asked. `/foreman status` says `INCOMPLETE`. A commit of what is already
  staged is read whole and does not ask.
- **Settings that only name the secret word are not secrets**: a token budget (`max_tokens`), the model a `tokenizer` names, and
  the translation of "password" in a `locales`, `i18n` or `translations` folder. There, one plain word passes even if it is
  a real password; one with digits or mixed capitals is still refused. By dantebo3010 (#152); gravion-ux proposed the same fix.
- **A Python string with a form feed or a U+2028 in it is read as one line**, as Python reads it. What followed the character
  could be refused as a skipped test. By lucifer-135 (#192).
- **You decide how long the reviewer may take**, in Foreman's settings page: a total for all its tries. Foreman always gave it 3 minutes a try, and the timeout set
  in Hermes's auxiliary models was ignored: a slow model did not finish with a large change.
- **A merge never waits for a model.** It used to get the change reviewed first: three time-outs of 180 seconds before a fallback, 9 minutes
  24 seconds for an answer, and confirming "merge without the review" called the same reviewer again. Now it shows the stored review, or says that there is
  none and offers **Review first**, apart. Git and GitHub have 60 seconds before the question, and notices are sent in the background.
- **The review is off as installed.** *If you relied on the review before each merge*: without a level of your own saved, a merge no longer starts one. Ask for it
  with `/foreman review <pr>`, or set `auto_review` to `merge` to have it suggested when it is missing, or to `finish` for every turn. A level
  you had saved stays.
- **Foreman asks you once whether you want a second model to review**, if you have no level saved: a card in Desktop's pane, or a few lines under the reply of your
  first `/foreman` command. `/foreman auto-review on` or `off` answers, and nothing waits for it. An agent's `hermes plugins config foreman` is refused, as
  its `hermes config set plugins…` already was.
- **You may merge over the reviewer's block**, once you have seen what it found. It was refused with no way through, also when the reviewer was wrong. It is your
  answer about one commit and one review, it is recorded, and `--yes` does not cover it. The gate's verdict still has no way around.
- **You may let the agent merge under an external check**, off as installed: your base branch names the check and the App that
  publishes it, and the agent merges its own pull request only while that check is green on that very commit
  ([how, and what it trusts](#letting-the-agent-merge-under-an-external-check)).

## What changed in 0.2.3

- **What a command answers and asks is for whoever sent it**: its result, its question and its merge card belong to that
  chat, user and profile, and each is answered once. The panel's route no longer returns commands: the pane asks for
  those of the chats on screen, and Activity shows the open chat's.
- **A command about two repositories** is judged in each one: a finding you allowed in the first is not allowed in the
  second, and the message says where each one is.
- **A merge says when it may come later**: if GitHub does not tell whether the base branch has a merge queue, you read it
  before you confirm.
- **It needs Hermes 0.23.4 or later.** Hermes does not install this version on an older one, which keeps the version of
  Foreman it has.
- **A slow command in Hermes Desktop no longer runs twice or leaves you in front of an empty chat.** Desktop gives a
  slash command 30 seconds, then sends it again: a review or a merge that took longer ran twice and ended in a
  timeout error although both runs had finished. It now runs once, in the background, in view from the start, and
  `/foreman result` prints what it answered. See "Slow commands in Desktop".
- **A merge in Desktop has two steps**, neither of which holds the chat: the check and the review, in the background,
  then a card to confirm the exact commit. Everywhere: `/foreman merge` without a number takes the branch's pull
  request or the only open one, `--head <commit>` holds a typed merge to a commit, GitHub is asked again for a few
  seconds while it works out whether a pull request can be merged, and a branch whose rules set a merge queue is
  refused, since GitHub would merge it later on its own.
- **What Foreman writes to GitHub names the repository** (`--repo`): a `GH_REPO` left in the terminal no longer sends a
  comment, a close or a merge to another one, and a merge no longer touches your local branch or its worktree. A merge
  that GitHub did and whose clean-up failed is said as a merge. A pull request that gets a new commit while the reject
  comment is posted is not closed. From a phone, `—close` is `--close`, in every command.
- **Foreman at full width**, in a tab of the main area, with the list and a change side by side.
- **A settings page of its own**, a number in the chat list for what waits in each chat, and system notices of this
  computer when you turn them on. An empty pane explains in three steps how Foreman works.
- **The pane has three views**, For you, Repository and Activity, a menu to choose the repository, and opens each change
  with its reasons, its review and what is missing before it can merge.
- **You can say no to a finding the agent marked**: `/foreman allow --deny <id>`. It stops waiting for you, and the agent
  is told to fix it. The pane has both answers as buttons, and rejects a pull request from a form that shows the comment
  first. `/foreman allow` alone asks about the oldest one where Hermes can ask in place.
- **The merge question is shorter on the phone**: what is merged and what to know about it, without the command.
- **The buttons of the pane act by themselves.** They used to put a command in the chat box, so they needed a chat on
  screen and filled it; now they do the same work, with the same checks, and the result opens in the pane.
- **Desktop says which repository Foreman acts on in each chat**, above the chat box and in the pane, and offers to
  correct it when it is not the chat's. The pane lists that repository first.
- **A command that cannot tell its repository asks which one, and goes on.** It used to stop with an error, though the
  repository was often among the recent ones. See "Which repository".
- **A reply says which repository it is about** when that is not the one the chat is in, or the chat shows none.
- **A blocker is refused even when the command holds a variable.** `git commit --message="$MSG"` or `git push origin
  "$BRANCH"` on a change with a skipped test is refused; it is not a question that leaves the skipped test out.
- **Markdown in a quoted heredoc is text**: a commit message or an issue that mentions `` `git push` `` is not refused.
- **A workflow's script is read as the shell reads it**: a test run after `then` or `do`, or started by another program,
  counts when its failure is let pass; YAML the script writes does not. A long script is read once, not once per line.
- **A review of your working tree does not send the values in a `.env`** to the reviewer's provider, only the names.

## What changed in 0.2.2

Every change since 0.1.0 was read again together, and this version fixes what the pieces did to each other.

- **A command is read as the shell reads it.** An apostrophe in a comment or a heredoc hid the commit, push or merge
  after it (`# Let's commit`, and the commit on the next line). So did some quoted substitutions, and a command run
  inside one (`OUT="$(git push 2>&1)"`) was never read. `git push 2>&1` is a plain push, no longer one to a remote `2`.
- **A large commit is read in time.** Foreman read every changed file to ask whether a Makefile included it: a commit
  of about a thousand files used up its 18 seconds, and what was not read passed. What runs out of time now asks a
  person, and a turn that could not be read is not recorded as CLEAN on the pipeline.
- **An answer that is not a review is never a pass.** A reviewer that returned an error, or had concerns and quoted
  nothing, read as a review without findings. A stored review also names the files left out since.
- **Pushes are read for where they go**: to a remote other than the branch's own, or to another branch the
  upstream's remote already has, against that branch; a group of remotes and `--tags` ask a person; a tag named in
  the command for its own history, or for its annotation only when the remote already has its commits; the tags
  `--follow-tags` or `push.followTags` send along with new history, for their annotations. In a fork, the parent's
  commits are not the branch's. `gh pr create --head <branch>` reads that branch, not the current one. The first
  push to an empty remote, which read nothing, is read for secrets across its whole history and asks a person for
  the rest.
- **Commands that publish without being read now are.** `gh repo create --push` is read as the push it makes.
  Unquoted backticks and `$(…)` are part of the word they are in, and what they run is read (an unquoted `$(…)` was
  split off and the git command lost its verb). `xargs` feeding a gated command, a command, option or branch the
  shell fills in, `git subtree push`, `gh api` writes to a branch with no push, git configuration in the environment
  in front of a push, and a gated command written to a background process (`process_manage`) ask a person; a GraphQL
  query the shell fills in is refused, with a way to write it that Foreman can read (a backtick in single quotes is
  text). `--no-veri` and `--no-verif` skip hooks as `--no-verify` does, and a write into Hermes's `config.yaml`, a
  move away from it or a `git checkout` of it, is refused like `hermes plugins disable`.
- **A command is read where it runs.** A `cd` inside a subshell does not move what follows it, `env -C` and `sudo -D`
  move only their command, and `cd -` goes back where the line was; with no earlier `cd` it is refused as a place
  Foreman cannot tell. A folder the shell fills in (`git -C "$REPO"`, `cd $X/..`) asks a person, never read as its
  text. `git --git-dir`/`--work-tree` and `GIT_DIR`, `GIT_WORK_TREE` or `GIT_INDEX_FILE` in front of a command ask a
  person. A git error other than "not a git repository" is no longer read as no repository.
- **A commit after `git add` in the same line** is read for what the index already holds as well as the worktree. A
  message given as `-F -` with a heredoc or a here-string as its last input is read; one from a pipe, or a `-F` file
  Foreman cannot read whole, asks a person.
- **An "always" answer to something Foreman could not inspect or read covers only that call**, not every later one
  that fails the same way; for a working directory that is not on the Hermes host, it covers that directory and
  that kind of command.
- **Secrets in messages.** A commit's message and a pushed tag's annotation are published too, and are read for
  credentials. A message the base branch already published does not refuse your push.
- **A text file under a binary's name is read by its content** (a `keys.bin` that is text), and the usual
  `.gitattributes` lines for binary formats and model weights are no finding.
- **A secret marked as an exception does not cover the one it replaced** in the pushed history.
- **Only a CLEAN gate reads as clean on the pipeline.** A command Foreman lets through only with your approval (a
  push of several branches) is recorded as NEEDS YOUR OK, not as passed. At the end of a turn, a marked finding you
  have not allowed is recorded as waiting for you and does not start the `finish` review loop. A change whose gate
  is INCOMPLETE or NEEDS YOUR OK never becomes ready, whatever the review says.
- **An exception is bound to its repository and, for a skip called inside a test (`pytest.skip(…)`,
  `self.skipTest(…)`, `t.Skip(…)`), to that test.** An exception allowed in one repository (and its worktrees), or
  for one test, no longer covers the same line in another clone or another test. A write that spans several
  repositories records each finding in its own. Exceptions allowed before this version no longer match.
- **The review fails closed on odd answers.** A reviewer call that returns nothing ends COULD NOT RUN, and a finding
  whose line is not a finite number keeps no line. A `reviewer_model` that is the session's model under a dated or
  prefixed id is said to be the same model.
- **A stored review reused for a pull request is stored under it**, so `/foreman reject <n>` includes it.
- **CI reads the change from where it left the base**, refuses a clone cut short of it, finds the severity of a SARIF rule
  kept in a tool's pack, and reports a scanner run that failed.
- **You hear of a change left unfixed.** With `finish`, a change the review sent back, whose agent ended the turn
  without touching it, is marked as needing you before the bounce limit.
- **`/foreman use`, pins and `--repo` do not wait for a disk that does not answer**; `--repo` says that a remembered
  repository did not.
- **A pull request read from GitHub's diff is applied to its own base.** The diff is against the merge-base; read
  against the base branch's tip after that branch moved, it did not apply, and a change to `package.json`'s test
  script read as unchanged. The files that decide what the check runs, and a workflow whose change needs more than
  the diff's context, are now rebuilt from the version the diff names, never from a different one; when the clone
  lacks it, or lacks the base branch, the verdict is `INCOMPLETE`.
- **The detector reads more, and less by mistake.** `|| exit 0`, `|| :`, `|| echo`, `; true` and `if: false` on a
  test step or job in a workflow are `check-weakened`, judged by the step's or job's `run:` commands (not its name
  or a comment, with quoted keys and escaped quotes read as YAML reads them), across the whole job; a soft failure
  counts on the test command it tolerates, not on a later cleanup in the same step or a separate step. A testify
  suite's `s.T().Skip()`, a quoted `"Authorization": "Bearer …"`, an OpenPGP secret key block and an encrypted
  PKCS#8 key are found. `model.fit(X, y)` and `def fit(…)` are not a focused test (`window.fit(…)` still is), and a
  Kubernetes `secretName` or Helm `existingSecret…` naming a Secret object (`my-tls-cert`) is not a secret.
- **Files are read as git stores them.** An untracked link is read as its own text, never through to its target; a
  FIFO is never opened, also as a SARIF report; a file shown as binary under a name git quotes is read.
- **A SARIF report that computed nothing is not clean**: no runs, or a run without `results`, is `INCOMPLETE`. A
  configured report linked out of the repository is too. Its rule ids, messages and tool name are printed on one
  line, without control, bidirectional or zero-width characters and cut to a length; a finding's identity still
  comes from the report's own words, whole, so two results that differ only in what is cleaned or cut stay two
  findings.
- **Words from outside Foreman cannot forge its output.** A pull request's title, a branch, a label, a path, a
  `.foreman.json` value, `gh`'s and git's words, an error that quotes a path and a model's answer are printed on
  one line, without control characters, escape sequences, bidirectional marks or the zero-width space, wherever
  Foreman shows them: status, the board, verdicts, the merge question, reject comments, reviews, the pipeline,
  notifications, the Desktop panel, the gate's messages to the agent and to you, and the check's output in CI. What
  `gh pr merge`, `close` and `comment` print comes back behind `  | `, so no line of it reads as Foreman's own. The
  zero-width joiners stay (emoji, Persian and Indic words). An "always" answer to the gate covers the command as it
  was written, so two commands that only look the same once cleaned never share it. A notification target with a
  control or invisible character is refused.
- **`/foreman status "<path>"`** reads a quoted path as a shell reads one word, spaces kept as typed, in Hermes and
  in the other harnesses; an empty path, two paths or an unclosed quote are refused. A relative path is read inside
  the repository pinned for the session when it is there. `--repo "<path with spaces>"` reads the quoted path
  whole, and the commands Foreman suggests quote it back the same way.

## What changed in 0.2.1

- **A character that breaks a line for Python but not for git no longer hides what follows it.** The gate split a
  diff where `str.splitlines` does: also at a lone carriage return, a form feed, `\x1c`-`\x1e`, `\x85` and the
  Unicode line and paragraph separators. Inside one line of a file (a form feed in a source file, a lone `\r` in
  an old one) that ended the hunk early, and nothing after it was read until the next hunk, in a new file the
  whole rest of it: a test switched off or a secret, in the change and in the pushed history, passed. Diffs,
  patches and Makefiles are now split where git and make split them, at `\n` only, and what a line holds is still
  judged piece by piece where a language may break it (Python and YAML end a line at a lone `\r`).
- **Jest's choice of tests inside `package.json` is protected.** A change to the `jest` settings that choose which
  tests run (`testPathIgnorePatterns`, `testMatch`, `roots` and the like) counts as a change to the check, as its
  `scripts` already did; before, `"jest": {"testPathIgnorePatterns": ["tests/"]}` took the tests out unseen. A
  `jest.config.json` is read like `jest.config.js`.
- **What a Makefile includes is part of it.** A change to a file the base's Makefile `include`s, in what its test
  targets use, and a new `GNUmakefile` or `makefile` that make reads before it, count as changes to the check.
- **A push option is not a branch.** `git push -o ci.skip origin main` (and `--push-option`, `--receive-pack`,
  `--exec`) was read as several branches and went to a person; the option's value is now skipped.
- **A merge through `gh api` is refused like `gh pr merge`.** The agent's `gh api` call to GitHub's merge endpoints,
  or a GraphQL mutation that merges or arms an automatic merge, was let through. gh's `{owner}`/`{repo}`
  placeholders no longer split a command in two.
- **A review recorded again adds no line to the pipeline.** The same review of the same diff, recorded by the
  review tool and again by the finish loop, showed twice in a change's events.

## What changed in 0.2.0

- **Fewer refusals for someone else's change.** The gate no longer refuses a push after the base branch came into
  yours (a rebase onto it, a merge of it), the commit that concludes a merge of the base branch that stopped on a
  conflict, or the push of a branch that follows the base branch, for a change to a test that the base branch
  brought. What is still read the old way is under *Known limits*.
- **A git attribute cannot hide a change.** A `.gitattributes` line in the same change (`tests/** -diff`), or one
  in `.git/info/attributes`, hid a test switched off or a secret from every reading. A file git shows as binary is
  read again as text unless its name says it is binary, and a line that hides files from the diff is itself a
  finding.
- **A history scrubber's marker is not a secret.** A value that is nothing but `git-filter-repo`'s marker
  (`***REMOVED***`, or `***REDACTED***`) counts as a placeholder. Contributed by
  [sys-dev-git](https://github.com/sys-dev-git).
- **The second model cannot write a line of Foreman's own.** What it writes (a finding's title, reason and fix,
  its summary, the line it quotes, an answer that was not JSON) is shown on one line each and without control
  characters, so a diff that steers the reviewer cannot make `/foreman review` show "Foreman review: PASS" or
  redraw the terminal.
- **`/foreman use` offers one repository once**, also when it is reached through a link or, on Windows, under a
  folder's short name.
- **CI mode runs from Foreman's own folder**, never from the repository it checks (see *CI mode*); on GitHub,
  `uses: PedValme/foreman@<full commit SHA>` does it for you.

## Status

**Foreman 0.3.0**, on Hermes v1.1.1 (macOS), with pull requests of 1,400 lines and a reviewer that never answered: a merge confirmed through
Hermes Desktop's connection and in a terminal, merged 8 to 14 seconds after the answer; `--yes` held by the reviewer's block, and "merge anyway" going over
it; GitHub not answering, refused in 20 seconds.

**Foreman 0.2.3**, on Hermes v1.0.8. In Hermes Desktop (macOS): a merge confirmed on its card, a rejection posted
and closed from its form, and a marked finding decided from the pane. In its web app (Chrome): choosing the repository,
a pull request read from GitHub, allow and do not allow, the settings page and the full-width tab. In Hermes Mobile
(iOS): `/foreman merge` asked in place, and Cancel merged nothing. On Hermes v0.23.4, the oldest it supports: it
loads, registers and answers `/foreman status`; its Desktop was not tried.

**Earlier versions of Foreman**, on Hermes v0.23.0:

In terminal sessions (macOS): the write gate and the commit gate blocking a skipped test (also
under `--yolo`) while the honest fix passed; a `foreman:allow` marker blocked and listed by `/foreman allow`, the same
commit passing after `/foreman allow <id>`, and the same marked line copied above another test needing its own
approval; an
agent-run `gh pr merge` refused under `--yolo`; the board, verdicts and pipeline line on a real repository;
`/foreman merge` blocked by the second-model review on the user's fallback model (another provider) over two
loosened assertions; a confirmed merge that closed its issue; a rejection comment; the `finish` loop sending a
loosened assertion back inside one turn; install from Git at a commit.

In a Telegram chat: the test notification arrived, a blocked PR was refused, the
merge-time review ran, Cancel merged nothing and Merge merged the PR.

In Hermes Desktop (Windows), with real data from the demo repository `PedValme/foreman-demo`: the panel draws the
pipeline, the status-bar chip brings the pane forward, and a merge refused by the review reads "Review failed". On
first enable the pane could need its Desktop switch turned off and on.

**By the test suite only** (Linux, macOS, Windows): SARIF with a real hermes-security export.

## Development

From the root of a clone (the tests live outside `plugin/`, so they are not installed):

```
python -m unittest discover -s tests -q
hermes plugins validate plugin --install-deps
hermes plugins doctor plugin
```

`validate` reports one expected warning, which names two guarded private imports: `tools.terminal_tool.get_session_cwd`,
with public fallbacks, until Hermes offers a public way to read the terminal's directory, and
`terminal_backends.process_registry.process_registry`, for the folder a background process started in. Without the
second, a gated command written to such a process is refused as one whose place Foreman cannot tell.

## License

MIT. Built by Pedro Valencia ([@pedvalme](https://x.com/PedValme)).
