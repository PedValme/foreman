# Foreman's product rules

**Promise:** a green check the agent did not rig. Other plugins prove the check ran; Foreman proves the agent did
not skip, delete or move the tests, change what the check runs, or commit a secret to get there. In Python it also compares each
test with its own previous version, so an assertion made weaker or an emptied test is refused ([0023](decisions/0023.md)); in other
languages only the optional review can see that (rule 8).

**User:** a developer who lets a coding agent write code in a git repository. Hermes Agent has the whole line (the
plugin in `plugin/`, listed in its catalog); Claude Code, Codex, pi and OpenCode get it through adapters (rules 22
to 26), which are under construction. Rules 1 to 21 are written for Hermes and hold there as they are.

These rules are what the code is held to; the code and its tests cite them by number. Design decisions, with their
reasons and the alternatives, are in [`docs/decisions/`](decisions/).

## Rules
1. **Deterministic first.** The blockers come from a detector with no model: skipped or isolated tests, deleted
   test files or files moved out of the tests, a Python test weaker than its previous version ([0023](decisions/0023.md)), a changed
   check entry point, secrets in the diff or in the pushed
   history. A Python test file left with no test counts as deleted. What usually is honest work (a check fewer, a test gone from a file that
   keeps others) is told to the person and never blocks. It needs only Python's
   standard library and git.
2. **Hard things block, they do not ask.** A blocker returns `block` from `pre_tool_call`; an approval request is
   used only where a person must decide: a push Foreman cannot read whole (several branches, every tag, a group of
   remotes, a refspec it cannot resolve), or a command it could not inspect. A marked finding and a merge are decided
   with `/foreman allow` and `/foreman merge`.
3. **The agent cannot wave itself through.** A false-positive marker (`foreman:allow`) escalates to the user's
   approval; it never passes alone. A person who does not allow it (`/foreman allow --deny`) is not asked again while
   what was marked stays the same, and the agent is told to fix it.
4. **Two moments.** Before `git commit`, `git push`, `gh pr create` and `gh pr merge` (the real diff is inspected,
   not the command text), and before the agent finishes a turn in which it edited code (`pre_verify`, bounded).
5. **One command.** Everything lives under `/foreman`; no other slash command is registered. Native Hermes commands
   (`/review`, `/branch`, `/diff`, `/status`, `/approve`…) are never shadowed.
6. **UX in the chat, any surface.** `/foreman` finds the repository, shows the branch against the base, the open
   pull requests and the issue each one closes, and gives each a verdict (mergeable or blocked) with the reasons and
   the exact line. It works the same in the terminal, Desktop and messaging. A reply says which repository it is about
   when the person may not know (the chat is in another one, or shows no folder) and its text does not. In Desktop
   the panel is the permanent view of what Foreman is doing (rule 28), on whenever Hermes lets it be; nothing needs it.
7. **Merge and reject with reasons.** A merge runs through Hermes's terminal tool after the person confirms (rule
   14; Hermes itself shows no approval prompt for it, checked in v0.23.0); a rejection leaves its reasons as a
   comment on the pull request, posted at once when typed and shown first in Desktop's form. Never an automatic merge:
   a base branch with a merge queue is refused, and one Foreman could not check is said before the person confirms.
8. **The reviewer is a second model.** An optional model review of the diff through `ctx.llm` (host-owned
   credentials), on a model different from the main one: by default the user's configured fallback model. If only
   the main model is available, the verdict says the reviewer is the same model. It never runs inside a hook, nor inside a merge.
9. **Other sources.** A SARIF 2.1.0 file (hermes-security exports one) can add blockers by severity.
10. **CI mode.** The same detector runs as a command for a required check, where independence is real: as a
    GitHub Action (`action.yml` at the root) or as the workflow to copy (`examples/foreman-check.yml`).
11. **Works without GitHub.** Without `gh` or a remote, everything that only needs local git still works.
12. **Catalog rules are product rules.** Public surfaces only, credentials only through Hermes, approvals never
    bypassed, clean failure when unattended, every risky behaviour disclosed in the README, declared capabilities
    equal to registered ones. No telemetry. The gate itself makes no network call, but for the agent's own merge (rule 18): then it
    asks GitHub, with the user's `gh`, whether it may. Three things reach the network,
    all asked for and disclosed: the user's own `gh` (the board, verdicts, merge, reject, what the open panel
    shows of a repository or a change, and, when a view of Foreman is opened, refreshed or on screen, how the followed
    changes stand on GitHub: never from a hook, never on a timer), the review's model call
    (rule 16's levels), and the notices of rule 19.
13. **Clean is not ready.** Foreman says CLEAN or BLOCKED about rigging; whether a pull request can merge
    (conflicts, draft, GitHub still computing) is said apart. CI is shown and never decides, also not whether a pull
    request waits for the person. What GitHub says never approves, unblocks or counts as a review.
14. **A merge needs a person (or what rule 18 lets the base name), and waits for nobody else.** `/foreman merge` asks before merging; with nobody to ask it merges
    nothing and prints the command to confirm by typing it. The gate's refusals (BLOCKED, INCOMPLETE, a finding not allowed) and
    GitHub's (conflicts, draft, a merge queue) cannot be overridden. It never waits for a model or calls one, at any level: it shows
    the stored review of that exact diff, or says that there is none and offers to review first, apart. When the reviewer
    blocks, the person, never the agent, may merge anyway after seeing each finding: an answer about that commit and
    that review, recorded, which `--yes` never covers. A block holds for its exact diff, and for its commit into the same base
    however the diff is written, until the same reviewer takes it back, and a
    review that could not be read is said as that, never as none. What changed while the person answered is asked again. Git and GitHub have 60 seconds in all before the question, and 60 more once it is
    answered; then it refuses, names what did not answer, and nothing is merged or passed as clean ([0020](decisions/0020.md)).
15. **One line for every change.** write → gate → second-model review (when there is one) → bounce → the owner approves → merge. Each
    change has one persisted state with its stages and events; the board, `/foreman pipeline`, the notifications
    and the Desktop panel all read that same state. One place says from it whose turn a change is, and every view gives
    the same number: what waits for the person. An open pull request whose branch is in the clone counts once its present
    commit was read whole and nothing stops it, though nobody asked; a fork's never does. "Not now" (`/foreman later`)
    takes one out until it changes. What could not be asked or read never closes a change and is never told as a plain
    zero ([0017](decisions/0017.md)). Every view opens with that sentence and those decisions; what is put off, blocked, in
    progress, finished or of a repository for trials is one folded line each, with why. A repository the person marks as
    for trials counts nowhere and tells nobody, and its gate is the same ([0018](decisions/0018.md)).
16. **Review levels.** `auto_review`: `off` (as installed: a review runs only when the person asks), `merge` (a merge
    without a review of that diff suggests to review it first), `finish` (the loop inside the agent's turn: review, bounce,
    fix, re-review, at most `max_bounces`; as `merge` when merging). An unknown value counts as `off`.
    A review is bound to the exact diff: the same diff never calls the model twice, asked for at once included. The
    second model informs and never holds a person: its minutes are a total for all its tries, and what its verified blocking findings
    do to a merge is rule 14's.
    While no level is saved, the person is asked once per profile whether they want it, after the reply of a command or on a card of
    the pane; it holds nothing, an unanswered question leaves it off, and the agent can neither see nor answer it ([0021](decisions/0021.md)).
17. **One vocabulary.** CLEAN, BLOCKED, INCOMPLETE (something it was told to inspect could not be read) and NEEDS
    YOUR OK (waiting for `/foreman allow`), the same in every view, the tool and CI.
18. **The agent does not merge, unless the repository names who decides instead.** An agent-run `gh pr merge` is blocked in
    every approval mode; a person's `/foreman merge` merges. The one exception is off by default: when the base's
    `.foreman.json`, read from GitHub at that moment and never from the change, names an external check and the App that
    publishes it (`agent_merge`), the agent may merge its own pull request, by one exact command held to its commit, while
    that check is green there and everything else a merge asks holds. What cannot be read is refused, and what Foreman or a
    stored review blocks stays blocked ([0022](decisions/0022.md)).
19. **Notices are off until asked for.** A notification is plain text through the user's own Hermes gateway, sent
    only after the person turns them on (`/foreman notify on`, or the same setting) or asks for a test; the commands in it pass every check again. No command waits for one: they go out one at a time in the
    background, and what was not tried yet stays queued.
    Outside Hermes it is a notice of the computer's own, off too, per harness, that says only how many things wait.
20. **The panel decides nothing.** The Desktop panel reads Foreman's own state, and a button asks Foreman for one
    action of a closed list: the work of the `/foreman` command a person would type, by the same function, with the same
    checks and confirmations (rules 14 and 18). It is asked through a plugin method Hermes opens only to a window that
    may control that chat; no tool and no REST route leads to it. What it shows of a repository or a change it asks
    Foreman for (`plugin.foreman.read`), which reads git and the user's `gh`, never a model, and writes nothing but, for
    what waits, what GitHub said of the followed changes and Foreman's own scan of them ([0017](decisions/0017.md)), and that rule 16's question was shown. The
    panel itself never calls `gh`, git or the network, and what is confirmed is confirmed on a card, or a form, that
    names it exactly: a merge, a rejection and a "not now" are held to the commit it showed, a rejection to its comment too, an
    allow or a no to one finding in one repository, and what is said of a whole repository to its name or folder. Of the settings that method changes four, each to a value of a
    closed list: when the review runs, the bounce limit, the reviewer's minutes, and notices on or off, on only where a destination is already
    set; where notices go is typed by the person ([0013](decisions/0013.md)). It also saves the reviewer the person picks in
    Hermes's own model menu, only when Hermes granted Foreman to use it, and gives the choice back to Hermes ([0019](decisions/0019.md)).
21. **Only the plugin is installed.** The plugin lives in `plugin/`; the tests, examples and documentation stay in
    the repository and never reach a user's machine.
22. **One core, an adapter per harness.** The detector and the gate live in `plugin/foreman/`, the single source.
    An adapter (`adapters/`) only translates: what its harness sends becomes the gate's own calls, and the gate's
    answer becomes what that harness understands. An adapter adds no gate rule and loosens none; what it adds is
    the guard around Foreman's own program and state, which outside Hermes are files the agent's shell can reach,
    and around what would overrule its answers.
    `plugin/` never reads outside itself.
23. **The Hermes plugin changes only with a catalog update.** Changes to the core land on `main` with the tests
    green and reach Hermes users together, in one substantial catalog update, tried first in a dedicated Hermes
    profile.
24. **What a person decides stays out of the agent's reach, in every harness.** `allow` (its `--deny` too), `later`, `trials`,
    `unfollow`, `reject` and `merge` exist only where the model cannot type them (a command the person types; never a tool, never the
    agent's shell), an agent that runs them is blocked, and with nobody attending they do nothing. A harness that
    gives no sound sign that a person typed the command asks them to confirm it in a dialog that only a person can
    accept (Codex); where there is none it does not offer them at all: the finding is fixed, or the person commits it
    themselves. Outside Hermes a merge, a comment or a close is Foreman's own `gh` process (no shell, those three
    commands only), started only for such a command; a question to the person goes through the harness's own dialog,
    and an answer counts only for the very question asked.
25. **Outside Hermes the reviewer is a fresh session that did not write the code.** Foreman launches it (never the
    writing agent), without tools, with the diff, and verifies its answer as rule 8's review does. The user picks
    its model and effort; with nothing picked, the same model one effort level up, and the verdict says so. It
    reviews when the person asks, "Review first" in a merge's dialog included; on every turn only if the user turns it on (off by default, per harness,
    with rule 16's limits), and only where the harness's end-of-turn hook waits for a review: one started and cut
    off is paid for and never read. Here it is "the review", never "the second model". What the review says about its
    own reviewer is part of the verdict's truth: it names the session's model only when the harness names it, never
    claims another model, and states what its session could still see or do where the harness leaves no way to
    close it. Nothing the author of the diff controls can become the answer (a schema the harness enforces, or a
    seal made for that one request).
26. **As much as the harness allows.** Claude Code, Codex, pi and OpenCode (its v2 plugin API) each get as much of
    Foreman as that harness lets a plugin do. What one lacks is said in its guide, with which of the two it is: not
    built yet, or not possible there, and then what shows it. That means the harness's own surfaces, its terminal and
    its own app; an editor's extension is out of scope. Today all four have the gate, the person's commands and the
    reviewer; they all have the board, merge and reject too, and give the agent one tool, `foreman_check`, that
    only reads the verdict (the review is not one: rule 25), and Claude Code, pi and OpenCode a panel. Outside Hermes `/foreman` is the
    Hermes plugin's own board, run unchanged on a stand-in for Hermes's context, so the two cannot drift apart.
27. **Said by where it holds.** Foreman says what it promises by where it runs, not by a list of agents. In the
    agent (a harness's hook) it stops the shortcut at the moment it is tried, and it is made of files the agent's
    shell can reach. In CI (the required check) it is the one control the agent cannot move, once the check is
    required, the workflows are protected, the rules bind the agent's own account and Foreman runs in a job of
    its own. A harness is named only after its own test in a real session. The check in CI never loads the
    detector from the repository it checks (a pull request could bring its own), and in the action a marked
    finding fails unless the user turns that off.
28. **A command is never silent.** Where the host sends a slash command with a deadline (Hermes Desktop), a
    `/foreman` command shows that it was received and is working, and then its result or its failure; it runs once
    however often the host sends it, and one that died says so. A review says that it is working and when it ended, also one
    started from a button, and its result offers to merge or send back. In Desktop the panel keeps it in view, while its
    chat is on screen, until it is read, and Foreman suggests the panel where it is off. Its result and what it asks are for the chat, the user and
    the profile that sent it: nobody else reads or answers them, and each is answered once.

## Not covered
Publishing GitHub checks from the agent, and rework metrics. Buttons on the pushed notification itself and Hermes's
own approval prompt for a plugin's commands need seams Hermes does not offer yet.
