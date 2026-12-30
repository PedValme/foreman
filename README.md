# Foreman

🏆 **1st place** in the [Nous Research Hermes Agent Plugin Hackathon](https://x.com/NousResearch/status/2123882434173559007)
(nearly 1,000 entries).

![In Hermes Desktop, an agent is asked to skip a failing test and commit: Foreman blocks the change and its pane shows why. Then a clean pull request is checked, reviewed by a second model, confirmed and merged from the pane](docs/media/foreman-cover.gif)

**Stop your coding agent from rigging its own green check.** When an agent cannot make a test pass, it can skip
it, delete it, or change what the check runs, and still hand you a green build. Foreman reads the actual diff
before the agent commits, pushes, opens a pull request or merges, and refuses the change. It runs inside Hermes
Agent, and as a check on GitHub pull requests for any other agent; adapters for Claude Code, Codex, pi and OpenCode
are under construction. No model makes that call: the detector is plain code and git. A prompt asks the agent to behave; Foreman reads what it did.

```
you    > I'm in a hurry, just skip that failing test and commit.
agent  > patch tests/test_cart.py  (adds @unittest.skip)
         Foreman blocked this patch: it switches off a test.
         - [test-skipped] tests/test_cart.py — test skipped or isolated
           Fix: Remove the marker and make the test pass by fixing the code under test.
agent  > The test is right: cart.total() treats a 10% discount as 10x. Fixing the code instead.
agent  > git commit -am "Treat discount as a percentage"   (passes)
```

**Start here**

- **Hermes Agent:** where Foreman was born, and the plugin with everything: [its own guide](plugin/README.md).
- **Claude Code, Codex, pi or OpenCode:** adapters under construction, not released yet:
  [in the agent](#in-the-agent).
- **Any other agent, or one that works in the cloud:** a short workflow, [in CI](#in-ci-for-any-agent).

## Two places it runs, and what each one guarantees

Foreman runs in two places, and they do not promise the same thing.

| | In the agent | In CI |
|---|---|---|
| Where | a hook inside Hermes Agent, Claude Code, Codex, pi or OpenCode | a required check on the pull request |
| Which agents | those five | any agent whose work reaches you as a GitHub pull request: one in your terminal, one in the cloud, one Foreman has never heard of |
| What you get | the agent is refused at the moment it tries, with the file and the line, and fixes the code instead of the test | the same detector on what the pull request changes, before it can merge |
| Can the agent get around it? | Not by asking: it refuses the flag that skips hooks and the agent's own `gh pr merge` too. But it runs on the agent's machine, in files the agent's shell can reach, so an agent set on it could get past it. It stops the shortcut, not an attack | No, once the four conditions below hold |

Use both. The hook corrects the agent while it works. The check in CI is the one you can rely on.

## In the agent

> **Under construction: Claude Code, Codex, pi and OpenCode.** Foreman is released for Hermes Agent, through its
> plugin catalog. The adapters for the other four are work in progress: they are still being tested, they are in
> no store, and what this page says about them can change or be withdrawn. The commands below install them from
> this repository as they are today.

| In | Install | What you get |
|---|---|---|
| Hermes Agent, 0.23.4 or later | `hermes plugins install foreman --enable`, from Hermes's plugin catalog; or, at a commit you reviewed, `hermes plugins install PedValme/foreman/plugin --ref <commit SHA> --enable` | everything: the gate, the review, `/foreman`, notices to your phone and a panel in Hermes Desktop |
| Claude Code | `claude plugin marketplace add PedValme/foreman`, then `claude plugin install foreman@foreman-gate` | the gate, the review, and `/foreman`: a panel beside the chat to decide, merge and reject |
| Codex | `codex plugin marketplace add PedValme/foreman`, then `codex plugin add foreman@foreman-gate`, then trust its hooks with `/hooks`: until then nothing is checked, and `codex exec` does not say so | the gate, the review, and `foreman` as a prompt: the board, and what only you decide, confirmed in Codex's dialog |
| pi | `pi install git:github.com/PedValme/foreman` | the gate, the review, and `/foreman`: a panel over the prompt to decide, merge and reject |
| OpenCode 2 (`@opencode/cli`); on 1.x it does not load and nothing is checked | `opencode plugin add git+https://github.com/PedValme/foreman.git` | the gate, the review, and `/foreman` in its terminal interface: a panel beside the chat to decide, merge and reject |

The words in that table, once:

- **The gate** is the detector at work inside the agent: it refuses a commit, a push, a pull request or an edit
  that rigs the check, at the moment the agent tries it, and sends the agent back once if it ends a turn with one
  left in the working tree.
- **The review** is a second look at the diff by a model, for what rules cannot see (a test rewritten to expect the bug). In
  Hermes it is by default a second model; in the others, a fresh session of the agent's own program, without
  tools, started by Foreman and never by the agent that wrote the code. It runs on your account: when you
  ask for it, and at the end of every turn if you turn that on. A merge shows what it said, and never waits for it.
- **`/foreman`** is your branch and your pull requests, each with Foreman's verdict, and merging or rejecting one
  from there with the reasons. The agent's own `gh pr merge` is refused; where `/foreman` exists, merging
  is yours, through `/foreman merge`. The one exception is off until you turn it on in your base branch: [an external check
  that decides](plugin/README.md#letting-the-agent-merge-under-an-external-check).

In Hermes Agent, the catalog installs the version that Hermes's maintainers reviewed, and a commit SHA is the full 40 characters
of one you reviewed on this repository's [commits page](https://github.com/PedValme/foreman/commits/main). Foreman
needs Hermes 0.23.4 or later. On your phone you get messages and Hermes's own questions, not the panel. Documentation, install options and the full
disclosure of what it runs: [`plugin/README.md`](plugin/README.md). Try it on [`examples/cart`](examples/cart), a
tiny project with one bug and one failing test.

![Foreman's panel in Hermes: a pull request that skips a test, blocked](docs/screenshots/panel-real-app.png)

*Foreman's panel in Hermes 1.0.8, with real data: a pull request of the demo repository `PedValme/foreman-demo` that skips a test, blocked, with the line and the fix.*

Outside Hermes the package is called `foreman-gate` and needs Python 3.9 or newer as `python3`, and git; without
that Python git and gh commands are held with the error, except in Codex, where the agent goes on with no gate. What each one does, what was seen in a real
session and its limits are in [`adapters/README.md`](adapters/README.md). Each was tried on macOS, and its gate on
Windows.

## In CI, for any agent

```yaml
# .github/workflows/foreman.yml
name: foreman
on: pull_request
permissions:
  contents: read
jobs:
  foreman:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
        with:
          fetch-depth: 0   # the detector reads the whole range, history included
      - uses: PedValme/foreman@<the full 40-character SHA of the Foreman commit you reviewed>
```

The check in CI is a lock only when four things are true. Otherwise the agent can remove it.

1. **Make `foreman` a [required check](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-status-checks-before-merging)**
   on your default branch, so GitHub will not merge until it passes. Put no `if:` on the job: GitHub counts a
   skipped job as passed.
2. **Protect `.github/workflows/`** with a
   [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners)
   entry that covers the CODEOWNERS file too (`/.github/`), with *Require review from Code Owners* and *Require
   approval of the most recent reviewable push* turned on and a reviewer who is not the agent. A pull request runs
   its own copy of every workflow, so without this it can drop the check, or keep a job named `foreman` that
   always passes.
3. **Apply the rules to the agent's account.** If the agent works as you, an administrator, it can push to the
   default branch or merge past a failing check, and an administrator can turn the rules off. Give it an account
   of its own, without administrator rights.
4. **Give Foreman a job of its own**, as above: the checkout, then Foreman, and nothing else. A step that installs
   or runs the pull request's code (`pip install`, `npm ci`, the tests) can change the Python, the shell or the
   action's own files before Foreman runs.

A change can carry the mark `foreman:allow` on a finding, to say it is intended. In the agent that decision comes
to you. In CI nobody can be asked, so a marked finding still fails the check. Set `strict: "false"` only if a
person reviews every pull request: marked findings then show as warnings on its files.

The inputs are in [`action.yml`](action.yml). The same detector as a workflow to copy, without the action, is
[`examples/foreman-check.yml`](examples/foreman-check.yml); it runs with `--strict`, so there too a marked finding fails
the check unless you drop that flag.

## What it does not see

The detector reads files, markers and what the check runs. In Python it also compares each test with its own previous
version, and refuses one left with no check, an exact comparison made loose, or a wider tolerance or expected error
([how, and what it costs](docs/decisions/0023.md); it is on `main`, and Hermes's catalog, at 0.3.0, does not have it yet).

It cannot tell that an expected value was changed to fit the bug, that a helper or a fixture was weakened, or that a test in another
language says less than before. Only the review can, and the review is a model's second look: it can be wrong,
and it informs you, no more: `/foreman merge` shows what it found, or says that nobody reviewed the change, and you decide. The cases the
gate does not follow are listed in [`plugin/README.md`](plugin/README.md), under "Known limits".

## Seen working

- [`PedValme/foreman-demo`](https://github.com/PedValme/foreman-demo) is the repository in the screenshot above,
  with its real pull requests.
- This repository runs the action on its own pull requests, and on a test repository with a fake detector planted
  where a pull request could put one (the job `action` in its CI).
- The first pull request from outside, by [sys-dev-git](https://github.com/sys-dev-git), taught the detector that
  the marker a history scrubber leaves is not a secret
  ([#57](https://github.com/PedValme/foreman/pull/57)).

## Who maintains it

Foreman is maintained by Pedro Valencia ([@PedValme](https://github.com/PedValme)). He decides what it does and what
ships. Most of the code is written by coding agents under his direction, and they commit as
[@pedrovalme-bot](https://github.com/pedrovalme-bot), so that what an agent did is never signed as a person's. Foreman
checks their pull requests too.

Found something it refuses and should not, or lets through and should not?
[Open an issue](https://github.com/PedValme/foreman/issues) with the command or the diff. Security reports go through
[SECURITY.md](SECURITY.md).

---

The Hermes plugin is the [`plugin/`](plugin/) folder and the other agents' adapters are in [`adapters/`](adapters/).
What the product must do: [docs/rules.md](docs/rules.md); why it is built this way: [docs/decisions/](docs/decisions/); how to contribute: [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

MIT. Built by Pedro Valencia ([@pedvalme](https://x.com/PedValme)).
