/**
 * Foreman's panel in Claude Code: what waits for the person, their repository, each change with its reasons, and the
 * buttons that merge, reject and allow. As thin as Claude Code allows: every answer and every action is
 * `python3 -I adapters/hook.py claude-code` with one request (`adapters/foreman_hosts/panel.py`), the code the typed
 * command runs. The gate is not here: it stays in `hooks.json`, which works with mods switched off.
 *
 * Who decides: `attended` is sent only for a press in the panel or a command Claude Code says was typed
 * (`origin.kind`), never for one the agent scheduled or another plugin ran (docs/rules.md, rule 24).
 */
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, RenderChildren } from 'claude-code'

import { CHECK, CHECK_MS, checkAnswer } from '../../shared/check'
import type { Allow, Change, Job, Question, Reason, Rejection, Repository, Said, Screen, Station } from '../types'
import type { Inbox as Waiting, Listed, Row } from './inbox'

const PANE = 'foreman'
const HOME: Screen = { at: 'home' }
const VIEW_MS = 90_000 // a verdict has 60 seconds, and gh its own time
const ACT_MS = 600_000 // the most Claude Code gives a program: a review (seven minutes) and gh
const SHOWN = 6
const LISTED = 20 // of a list the person unfolded
const TOLD = 3 // repositories GitHub did not answer for

/** What is not the person's turn, one folded line each. */
const FOLDS = [
  { id: 'later', title: 'Put off', note: '' },
  { id: 'blocked', title: 'Blocked', note: ' · the agent’s turn' },
  { id: 'moving', title: 'In progress', note: '' },
  { id: 'history', title: 'History', note: '' },
  { id: 'trials', title: 'Trials', note: ' · not counted' },
] as const

const screen = atom({ plugin: 'foreman', key: 'screen' } as const, HOME, { shape: 'screen-1' })
const waiting = atom({ plugin: 'foreman', key: 'waiting' } as const, null, { shape: 'waiting-1' })
const repository = atom({ plugin: 'foreman', key: 'repository' } as const, null, { shape: 'repository-1' })
const change = atom({ plugin: 'foreman', key: 'change' } as const, null, { shape: 'change-1' })
const rejection = atom({ plugin: 'foreman', key: 'rejection' } as const, null, { shape: 'rejection-1' })
const jobs = atom({ plugin: 'foreman', key: 'jobs' } as const, [], { shape: 'jobs-1' })
const said = atom({ plugin: 'foreman', key: 'said' } as const, null, { shape: 'said-1' })
// why a view could not be read, by view: apart from `said`, so that a refresh never hides what an action answered
const trouble = atom({ plugin: 'foreman', key: 'trouble' } as const, {}, { shape: 'trouble-1' })
const note = atom({ plugin: 'foreman', key: 'note' } as const, '')
const isClosing = atom({ plugin: 'foreman', key: 'isClosing' } as const, false)
const isOpen = atom({ plugin: 'foreman', key: 'isOpen' } as const, false)
const tick = atom({ plugin: 'foreman', key: 'tick' } as const, 0)
const unfolded = atom({ plugin: 'foreman', key: 'unfolded' } as const, '')
const reviewer = atom({ plugin: 'foreman', key: 'reviewer' } as const, '')

type Answer = { reply?: string; refused?: string; problem?: string | null; question?: Question; error?: string }

/** Foreman's answer to one request. Never rejects: a program that could not run is an `error` to show. */
async function ask($: EngineInterface, request: Record<string, unknown>, timeoutMs: number): Promise<Answer> {
  try {
    const hook = `${$.plugin.root}/adapters/hook.py`
    const stdin = JSON.stringify({ cwd: await $.session.cwd(), session: await $.session.id(), ...request })
    const env = await $.process.hookEnv()
    const ran = await $.process.run(['python3', '-I', hook, 'claude-code'], { stdin, env, timeoutMs })
    if (ran.exitCode !== 0) {
      return { error: ran.stderr.trim().split('\n').pop() || `python3 ended with code ${ran.exitCode}` }
    }
    const answer: unknown = JSON.parse(ran.stdout)
    return answer !== null && typeof answer === 'object' ? (answer as Answer) : { error: 'no answer' }
  } catch (e) {
    return { error: e instanceof Error ? e.message : 'could not run' }
  }
}

const problemOf = (a: Answer) => a.refused ?? (a.error === undefined ? undefined : `Foreman could not run: ${a.error}`)

async function tell($: EngineInterface, text: string, isBad = false) {
  await update($, said, (): Said => ({ text, isBad }))
}

const latest: Record<string, number> = {} // the last look at each view: an older one that lands later is dropped

async function look($: EngineInterface, request: { what: string } & Record<string, unknown>): Promise<Answer | undefined> {
  const turn = (latest[request.what] = (latest[request.what] ?? 0) + 1)
  const answer = await ask($, { event: 'view', ...request }, VIEW_MS)
  if (latest[request.what] !== turn) {
    return undefined
  }
  // an answer to something else has none of the lists a screen draws
  const isMine = (answer as { what?: unknown }).what === request.what
  const problem = problemOf(answer) ?? (isMine ? undefined : 'Foreman gave no answer.')
  await update($, trouble, all => ({ ...all, [request.what]: problem ?? '' }))
  return problem === undefined ? answer : undefined
}

/** Whether the person is still on the screen an answer was asked for: a late one must not replace another change's. */
async function isStill($: EngineInterface, asked: Screen): Promise<boolean> {
  return JSON.stringify(await read($, screen)) === JSON.stringify(asked)
}

function count(w: Waiting | null): number {
  return w === null ? 0 : w.total ?? w.inbox?.total ?? (w.changes?.length ?? 0) + (w.allows?.length ?? 0)
}

const news = (w: Waiting) => w.news ?? w.inbox?.news ?? count(w)

/** Closed panels only read local files. Answers how many wait when there is news since the last answer. `fresh`: the
 * person asked, so an earlier failure of GitHub's does not make it wait longer. */
async function lookWaiting($: EngineInterface, open = false, fresh = false) {
  const answer = await look($, { what: 'waiting', ...(open ? { look: true, ...(fresh ? { fresh } : {}) } : {}) })
  if (answer === undefined) {
    if ((await read($, trouble)).waiting) {
      $.ui.status('Inbox unavailable') // and not for one that was only dropped
    }
    return
  }
  const now = answer as unknown as Waiting
  const n = count(now)
  let increased = false
  await update($, waiting, (before: Waiting | null) => {
    increased = before !== null && !before.problem && !before.inbox?.problem && news(now) > news(before)
    return now
  })
  const failed = now.problem || now.inbox?.problem
  $.ui.status(failed ? 'Inbox unavailable' : n ? `${n} waiting for you` : now.inbox?.certain === false ? 'Inbox incomplete' : undefined)
  return increased && !failed ? n : undefined
}

/** The repository: the branch's verdict, and what `gh` says of its pull requests. Only while the panel is open. */
async function lookRepository($: EngineInterface, fresh = false) {
  const answer = await look($, { what: 'repository', fresh })
  if (answer !== undefined) {
    await update($, repository, () => answer as unknown as Repository)
  }
}

async function refresh($: EngineInterface, fresh = false) {
  if (!(await read($, isOpen))) return lookWaiting($)
  return (await Promise.all([lookWaiting($, true, fresh), lookRepository($, fresh)]))[0]
}

async function openChange($: EngineInterface, to: { number?: number; branch?: string; repo: string }) {
  await update($, change, () => null)
  const asked: Screen = { at: 'change', ...to }
  await update($, screen, () => asked)
  const answer = await look($, { what: 'change', ...to })
  if (answer !== undefined && (await isStill($, asked))) {
    await update($, change, () => answer as unknown as Change)
  }
}

async function openReject($: EngineInterface, number: number, repo: string) {
  await update($, rejection, () => null)
  await update($, note, () => '')
  await update($, isClosing, () => false)
  const asked: Screen = { at: 'reject', number, repo }
  await update($, screen, () => asked)
  const answer = await look($, { what: 'rejection', number, repo })
  if (answer !== undefined && (await isStill($, asked))) {
    await update($, rejection, () => answer as unknown as Rejection)
  }
}

/** Runs one thing the person asked for, in view from its start to its result (docs/rules.md, rule 28). One at a time: a
 * second press before the buttons are drawn away does nothing, and answers undefined. */
async function work($: EngineInterface, label: string, request: Record<string, unknown>): Promise<Answer | undefined> {
  const since = await $.clock.now()
  const job: Job = { id: since, label, since }
  let isMine = false
  await update($, tick, () => since)
  await update($, jobs, list => {
    isMine = list.length === 0
    return isMine ? [job] : list
  })
  if (!isMine) {
    return undefined
  }
  await update($, said, () => null)
  const answer = await ask($, { attended: true, ...request }, ACT_MS)
  await update($, jobs, list => list.filter(j => j.id !== job.id))
  return answer
}

/** The result, in the panel until it is read. A refusal is an answer too, so the toast claims nothing of its own. */
async function finish($: EngineInterface, label: string, answer: Answer, from: Screen, unknown = '') {
  const problem = problemOf(answer)
  await tell($, problem === undefined ? (answer.reply ?? '') : `${problem}${unknown}`, problem !== undefined)
  if (await isStill($, from)) {
    await update($, screen, () => HOME) // not from another screen, where the person may be writing a note
  }
  $.ui.toast(problem === undefined ? `${label}: Foreman answered, see its panel` : `${label}: could not run`)
  await refresh($, true)
}

/** A `/foreman` command from a button. A merge answers with its question, which becomes the card to confirm. */
async function run($: EngineInterface, label: string, args: string, answer?: { id: string; value: string }) {
  const from = await read($, screen)
  const got = await work($, label, { event: 'command', args, ...(answer === undefined ? {} : { answer }) })
  if (got === undefined) {
    return
  }
  const question = got.question
  if (question !== undefined) {
    await update($, screen, (): Screen => ({ at: 'ask', args, question }))
    await showPane($)
    return
  }
  // stopped at the time limit, or lost: gh may have merged before that
  const unknown = args.startsWith('merge') ? ' It is not known whether it merged: open the change to see.' : ''
  await finish($, label, got, from, unknown)
}

async function act($: EngineInterface, label: string, request: Record<string, unknown>) {
  const from = await read($, screen)
  const got = await work($, label, { event: 'act', ...request })
  if (got !== undefined) {
    await finish($, label, got, from, request.action === 'reject' ? ' It is not known whether it was posted: look at the pull request.' : '')
  }
}

/** `repo` as a command takes it: a path in quotes, so one with spaces stays one word. */
const on = (repo: string) => (repo === '' ? '' : ` --repo "${repo.replace(/(["\\])/g, '\\$1')}"`)

async function showPane($: EngineInterface) {
  const { isPlaced } = await $.ui.open({ id: PANE, title: 'Foreman' })
  await update($, isOpen, () => isPlaced)
}

async function openReviewer($: EngineInterface) {
  await update($, screen, (): Screen => ({ at: 'reviewer' }))
  const answer = await ask($, { event: 'command', args: 'reviewer', attended: true }, VIEW_MS)
  await update($, reviewer, () => problemOf(answer) ?? answer.reply ?? '')
}

async function setReviewer($: EngineInterface, args: string) {
  const answer = await work($, 'Reviewer', { event: 'command', args: `reviewer ${args}` })
  if (answer !== undefined) {
    await update($, reviewer, () => problemOf(answer) ?? answer.reply ?? '')
  }
}

const age = (s: number | null) =>
  s === null ? '' : s < 60 ? ' · just now' : s < 3600 ? ` · ${Math.floor(s / 60)} min ago` : s < 86400 ? ` · ${Math.floor(s / 3600)} h ago` : ` · ${Math.floor(s / 86400)} d ago`

const MARK: Record<string, [string, string]> = {
  pass: ['✓', 'success'],
  notes: ['✓', 'success'],
  approved: ['✓', 'success'],
  done: ['✓', 'success'],
  fail: ['✗', 'error'],
  error: ['✗', 'error'],
  rejected: ['✗', 'error'],
  refused: ['✗', 'error'],
}

/** Where the text of a reason or a finding is: `file:line`, or the file, or nothing. */
const place = (file: string | null, line: number | null) => (file === null ? '' : line === null ? file : `${file}:${line}`)

export const register: Register = (hook, options) => {
  let isPersonHere = false
  hook('session.start', async ($, e, next) => {
    isPersonHere = e.isInteractive
    // the seconds of what is running: nothing is written, so nothing is drawn again, while nothing runs
    $.clock.every(1000, async () => {
      if ((await read($, jobs)).length > 0) {
        const now = await $.clock.now()
        await update($, tick, () => now)
      }
    })
    await $.command.register({
      name: 'foreman',
      description: 'Foreman: the panel, and what waits for you',
      argumentHint: '[status|verdict|review|merge|reject|allow|later|trials|pipeline|use|help]',
      immediate: true,
    })
    try {
      await $.tool.register({ name: CHECK.name, title: CHECK.title, description: CHECK.description, inputSchema: CHECK.input, isDeferred: false, isReadOnly: true, isConcurrencySafe: true })
    } catch {} // a Claude Code that takes no tool from a mod: the panel starts all the same
    const started = await next(e)
    if (e.isInteractive) {
      const local = lookWaiting($) // what is known here is said at once, and GitHub is asked after
      if ((await $.session.repo()) !== null && (await $.store.get('closed')) !== true) {
        void showPane($).then(() => local).then(() => refresh($)).catch(() => {}) // no pane: the line above the prompt has it
      }
    }
    return started
  })

  // the agent's one tool of Foreman: the verdict, read before it tries to commit
  hook('tool.run', { tool: `mcp__foreman__${CHECK.name}` }, async ($, e) => {
    const answer = await ask($, { event: 'check', path: (e as { path?: unknown }).path }, CHECK_MS)
    const said = answer.error === undefined ? checkAnswer(answer) : new Error(`Foreman could not run: ${answer.error}`)
    return said instanceof Error ? { deny: said.message } : { result: said }
  })

  hook('command.run', { command: 'foreman' }, async ($, e) => {
    const args = e.args.trim()
    if (args === '') {
      await $.store.set('closed', false)
      await update($, screen, () => HOME)
      await showPane($)
      void refresh($, true)
      return { text: 'Foreman is open in its panel.', isTextDisplayOnly: true }
    }
    // Only what Claude Code says the person typed may decide: a scheduled or relayed command finds nobody attending.
    const attended = e.origin.kind === 'composer'
    // what may take minutes or writes is in the panel from its start, and never beside another
    const isLong = /^(review|merge|reject)\b/.test(args)
    const answer = isLong
      ? await work($, `/foreman ${args}`, { event: 'command', args, attended })
      : await ask($, { event: 'command', args, attended }, ACT_MS)
    if (answer === undefined) {
      return { text: 'Foreman is still working on the last thing you asked: see its panel.', isTextDisplayOnly: true }
    }
    const question = answer.question
    if (question !== undefined) {
      await update($, screen, (): Screen => ({ at: 'ask', args, question }))
      await showPane($)
      return { text: `${question.question}\n\nAnswer in Foreman's panel.`, isTextDisplayOnly: true }
    }
    void refresh($, true)
    return { text: problemOf(answer) ?? answer.reply ?? '', isTextDisplayOnly: true }
  })

  hook('ui.close', async ($, e, next) => {
    const closed = await next(e)
    if (e.id === PANE) {
      await update($, isOpen, () => false)
      if (e.origin.kind === 'person') {
        await $.store.set('closed', true) // it stays closed in later sessions too, until `/foreman`
      }
    }
    return closed
  })

  hook('turn.complete', async ($, e, next) => {
    const done = await next(e)
    if (e.agentId !== undefined || !isPersonHere) {
      return done // a subagent's turn, or a session with nobody to show it to
    }
    void (async () => {
      const now = await refresh($)
      if (now !== undefined && options.notify === true) {
        await $.ui.notify(`${now} waiting for you`, { title: 'Foreman' })
      }
    })()
    return done
  })

  hook('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const w: Waiting | null = await read($, waiting)
    if (e.props.hasSurvey || w === null || count(w) === 0 || (await read($, isOpen))) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)
    const first = w.changes?.find(c => c.number !== null)
    return (
      <Box flexDirection="column">
        <Text wrap="truncate-end">
          <Text bold color="suggestion">
            Foreman
          </Text>{' '}
          {w.sentence ?? w.inbox?.sentence ?? `${count(w)} waiting for you`}
          {first === undefined ? '' : ` · #${first.number} ${first.title}`}
        </Text>
        <Box gap={2}>
          <Button key="open" label="open the panel" variant="primary" onPress={async () => { await showPane($); await refresh($) }} />
        </Box>
      </Box>
    )
  })

  hook('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Input, Text } = $.ui.resolve(e)
    const at = await read($, screen)
    const running = await read($, jobs)
    const last = await read($, said)
    const now = await read($, tick)
    const isBusy = running.length > 0
    const rule = '─'.repeat(Math.max(1, Math.min(e.props.bodyColumns, 60)))

    const heading = (title: string, isHome = false) => (
      <Box justifyContent="space-between">
        <Text bold color="suggestion" wrap="truncate-end">
          {title}
        </Text>
        {isHome ? (
          <Box gap={2}>
            <Button key="refresh" label="refresh" onPress={async () => { await refresh($, true) }} />
            <Button key="reviewer" label="reviewer" onPress={() => openReviewer($)} />
          </Box>
        ) : (
          <Button key="back" label="back" onPress={() => update($, screen, () => HOME)} />
        )}
      </Box>
    )
    const section = (title: string, n?: number) => (
      <Box flexDirection="column" marginTop={1}>
        <Text bold dimColor>
          {title}
          {n === undefined ? '' : `  ${n}`}
        </Text>
        {e.surface === 'terminal' && <Text dimColor>{rule}</Text>}
      </Box>
    )
    const more = (n: number) => (n > SHOWN ? <Text dimColor>and {n - SHOWN} more: `/foreman` in the chat lists them all</Text> : null)
    const failed = await read($, trouble)
    const unread = (what: string, reading: string) => (
      <Text dimColor={!failed[what]} color={failed[what] ? 'error' : undefined}>
        {failed[what] || reading}
      </Text>
    )
    const stations = (list: Station[] | undefined, isStale = false) =>
      list === undefined ? null : isStale ? (
        <Text dimColor>New commits since Foreman last looked at it.</Text>
      ) : (
        <Box gap={2} flexWrap="wrap">
          {list.map(s => {
            const [mark, color] = MARK[s.status ?? ''] ?? ['○', undefined]
            return (
              <Text color={color} dimColor={color === undefined}>
                {mark} {s.name === 'owner' ? 'you' : s.name}
              </Text>
            )
          })}
        </Box>
      )
    const reasons = (list: Reason[]) =>
      list.slice(0, SHOWN).map(r => (
        <Box flexDirection="column">
          <Text>
            <Text color="error">✗ </Text>
            <Text bold>{r.label}</Text> {place(r.file, r.line)}
          </Text>
          <Text dimColor>{r.fix ?? r.message}</Text>
        </Box>
      ))
    // what is running and the last result, under the heading: a long list below never hides them.
    // On another screen the last result is one line: whole, it would read as part of that form
    const news = (
      <Box flexDirection="column">
        {running.map(j => (
          <Text color="suggestion">
            ◐ {j.label} {Math.max(0, Math.round((now - j.since) / 1000))}s
          </Text>
        ))}
        {last !== null && last.text !== '' && at.at !== 'home' && (
          <Text dimColor wrap="truncate-end">
            {last.text.trim().split('\n').pop()}
          </Text>
        )}
        {last !== null && last.text !== '' && at.at === 'home' && (
          <Box flexDirection="column" marginTop={1}>
            <Text color={last.isBad ? 'error' : undefined}>{last.text}</Text>
            <Button key="read" label="ok" onPress={() => update($, said, () => null)} />
          </Box>
        )}
      </Box>
    )
    const page = (...parts: RenderChildren[]) => (
      <Box flexDirection="column" overflowY="scroll">
        {parts.slice(0, 1)}
        {news}
        {parts.slice(1)}
      </Box>
    )

    if (at.at === 'ask') {
      const lines = at.question.question.split('\n')
      return page(
        heading('Confirm'),
        <Box flexDirection="column" marginTop={1}>
          {lines.map(l => (
            <Text>{l}</Text>
          ))}
        </Box>,
        <Box gap={2} marginTop={1} flexWrap="wrap">
          {!isBusy &&
            at.question.options.map((o, i) => (
              <Button
                key={`pick-${i}`}
                label={o.label}
                variant={o.value === 'cancel' || o.value === 'anyway' ? 'secondary' : 'primary'}
                onPress={() => run($, o.label, at.args, { id: at.question.id, value: o.value })}
              />
            ))}
        </Box>,
        <Text dimColor>Foreman checks everything again. If the commit moved, nothing is merged.</Text>,
      )
    }

    if (at.at === 'reviewer') {
      const shown = await read($, reviewer)
      return page(
        heading('Who reviews'),
        <Box marginTop={1}>
          <Text>{shown === '' ? 'Reading…' : shown}</Text>
        </Box>,
        <Box marginTop={1}>
          <Input key="model" label="model [effort] " submitLabel="save" onSubmit={text => setReviewer($, text)} />
        </Box>,
        <Box gap={2} flexWrap="wrap">
          <Button key="turn-on" label="review every turn" onPress={() => setReviewer($, 'every-turn on')} />
          <Button key="turn-off" label="only when I ask" onPress={() => setReviewer($, 'every-turn off')} />
          <Button key="default" label="default reviewer" onPress={() => setReviewer($, 'default')} />
        </Box>,
      )
    }

    if (at.at === 'reject') {
      const r = await read($, rejection)
      const text = await read($, note)
      const closes = await read($, isClosing)
      if (r === null || r.problem !== null) {
        return page(heading(`Reject #${at.number}`), r?.problem ? <Text color="error">{r.problem}</Text> : unread('rejection', 'Reading the change…'))
      }
      const canPost = !isBusy && (!r.needs_note || text.trim() !== '')
      return page(
        heading(`Reject #${r.number}`),
        <Text dimColor>Posted on GitHub as your comment:</Text>,
        <Box flexDirection="column" borderStyle="round" borderColor="promptBorder" paddingX={1}>
          {r.before.split('\n').map(l => (
            <Text>{l === '' ? ' ' : l}</Text>
          ))}
          {text === '' ? (
            <Text dimColor>+ your note</Text>
          ) : (
            [...r.note_heading.split('\n'), ...text.split('\n')].map(l => <Text>{l === '' ? ' ' : l}</Text>)
          )}
          {r.after.split('\n').map(l => (
            <Text>{l === '' ? ' ' : l}</Text>
          ))}
        </Box>,
        <Input
          key="note"
          label="note "
          value={text}
          submitLabel="keep"
          onInput={value => update($, note, () => value)}
          onSubmit={value => update($, note, () => value)}
        />,
        <Button
          key="close-too"
          label={closes ? '☑ close the pull request too' : '☐ close the pull request too'}
          onPress={() => update($, isClosing, c => !c)}
        />,
        <Box gap={2}>
          {canPost && (
            <Button
              key="post"
              label="post"
              variant="primary"
              onPress={() =>
                act($, `Reject #${r.number}`, {
                  action: 'reject',
                  number: r.number,
                  repo: r.path,
                  note: text,
                  close: closes,
                  head: r.head,
                  digest: r.digest,
                })
              }
            />
          )}
          <Button key="cancel" label="cancel" onPress={() => update($, screen, () => HOME)} />
        </Box>,
        r.needs_note && text.trim() === '' ? <Text dimColor>Foreman found nothing to give as a reason: write a note.</Text> : null,
      )
    }

    if (at.at === 'change') {
      const c = await read($, change)
      const title = at.number === undefined ? (at.branch ?? 'This branch') : `#${at.number}`
      if (c === null || c.problem !== null) {
        return page(heading(title), c?.problem ? <Text color="error">{c.problem}</Text> : unread('change', 'Reading the change…'))
      }
      const target = c.number === null ? c.branch : String(c.number)
      return page(
        heading(c.number === null ? c.branch : `#${c.number} ${c.title}`),
        <Text dimColor>
          {c.slug} · {c.branch}
          {c.base === null ? '' : ` → ${c.base}`}
        </Text>,
        stations(c.line?.stages, c.line?.stale === true),
        section(c.verdict ?? 'NO VERDICT', c.reasons.length === 0 ? undefined : c.reasons.length),
        ...reasons(c.reasons),
        more(c.reasons.length),
        c.review === null ? null : section(`REVIEW: ${c.review.verdict}${c.review.stale === true ? ' (of an earlier version)' : ''}`),
        ...(c.review?.findings ?? []).slice(0, SHOWN).map(f => (
          <Box flexDirection="column">
            <Text>
              <Text bold>{f.severity}</Text> {place(f.file, f.line)} {f.title}
            </Text>
            <Text dimColor>{f.why}</Text>
          </Box>
        )),
        more(c.review?.findings.length ?? 0),
        c.ci === null ? null : <Text dimColor>CI: {c.ci} (shown, never decides)</Text>,
        c.closes.length === 0 ? null : <Text dimColor>Closes {c.closes.join(', ')}</Text>,
        c.waits.length === 0 ? null : section('BEFORE IT CAN MERGE'),
        ...c.waits.map(w => <Text>{w.text}</Text>),
        <Box gap={2} marginTop={1} flexWrap="wrap">
          {!isBusy && c.number !== null && c.waits.every(w => w.kind === 'review') && (
            <Button
              key="merge"
              label="merge"
              hotkey="m"
              variant="primary"
              onPress={() => run($, `Merge #${c.number}`, `merge ${c.number}${on(c.path)}`)}
            />
          )}
          {!isBusy && (
            <Button key="review" label="review" hotkey="v" onPress={() => run($, `Review ${target}`, `review ${target}${on(c.path)}`)} />
          )}
          {!isBusy && c.number !== null && (
            <Button key="reject" label="reject" hotkey="r" onPress={() => openReject($, c.number ?? 0, c.path)} />
          )}
        </Box>,
      )
    }

    const w: Waiting | null = await read($, waiting)
    const repo = await read($, repository)
    const shown = Math.min(SHOWN, w?.changes?.length ?? 0) + Math.min(SHOWN, w?.allows?.length ?? 0)
    const later = w?.put_off ?? []
    const timeButton = (c: Row, back: boolean) => {
      const { number, head } = c
      const repo = c.path || c.slug
      if (isBusy || number === null || !repo || !head || c.why !== 'ready') return null
      const action = back ? 'now' : 'later'
      const label = back ? 'Put back' : 'Not now'
      return <Button key={`${action}:${repo}#${number}`} label={label} onPress={() => act($, `${label} #${number}`, { action, number, repo, head })} />
    }
    const facts = (c: Row) => (
      <Text color={c.ci && /fail/i.test(c.ci) ? 'warning' : undefined}>{[c.why, c.ci, c.head?.slice(0, 8)].filter(Boolean).join(' · ')}</Text>
    )
    const open = (await read($, unfolded)).split(' ')
    const isUnfolded = (id: string) => open.includes(id)
    const fold = (id: string, title: string, n: number, note = '') => (
      <Button
        key={`fold:${id}`}
        plain
        label={`${isUnfolded(id) ? '▾' : '▸'} ${title} ${n}${note}`}
        onPress={() => update($, unfolded, all => (all.split(' ').includes(id) ? all.split(' ').filter(x => x !== id) : [...all.split(' '), id]).filter(Boolean).join(' '))}
      />
    )
    const forTrials = (path: string, name: string, isOn: boolean) =>
      isBusy || path === '' ? null : (
        <Button
          key={`trials:${path}`}
          label={isOn ? 'not for trials' : 'for trials'}
          onPress={() => act($, `${isOn ? 'Not for trials' : 'For trials'}: ${name}`, { action: 'trials', on: !isOn, repo: path })}
        />
      )
    const listed = (c: Listed, of: string) => (
      <Box flexDirection="column" paddingLeft={2}>
        <Button
          key={`row:${of}:${c.slug}#${c.number ?? c.branch}`}
          plain
          label={`${c.repository} ${c.number === null ? c.branch : `#${c.number}`}${c.title && c.title !== c.branch ? ` ${c.title}` : ''}`}
          onPress={() => openChange($, { repo: c.path || c.slug, ...(c.number === null ? { branch: c.branch } : { number: c.number }) })}
        />
        <Text dimColor>
          {c.said}
          {age(c.age)}
        </Text>
      </Box>
    )
    const exception = (a: Allow) => (
      <Box flexDirection="column" borderStyle="round" borderColor="promptBorder" paddingX={1}>
        <Text bold color="warning">
          An exception the agent asked for
        </Text>
        <Text>
          {a.current ? '' : `${a.repository} · `}
          {place(a.file, a.line)} <Text dimColor>{a.label}</Text>
        </Text>
        {a.marked_line !== null && <Text dimColor>{a.marked_line.trim()}</Text>}
        {a.covers !== null && <Text dimColor>{a.covers}</Text>}
        {!isBusy && (
          <Box gap={2} flexWrap="wrap">
            <Button
              key={`allow:${a.path}#${a.id}`}
              label="allow for 24 h"
              onPress={() => act($, `Allow ${a.id}`, { action: 'allow', id: a.id, path: a.path })}
            />
            <Button key={`deny:${a.path}#${a.id}`} label="do not allow" onPress={() => act($, `Not allow ${a.id}`, { action: 'deny', id: a.id, path: a.path })} />
          </Box>
        )}
      </Box>
    )
    const lists = FOLDS.flatMap(f => {
      const list = f.id === 'later' ? undefined : w?.lists?.[f.id]
      const drawn =
        f.id === 'later'
          ? later.map(c => (
              <Box flexDirection="column" paddingLeft={2}>
                <Text>{c.repository} #{c.number} {c.title}</Text>
                {facts(c)}
                {timeButton(c, true)}
              </Box>
            ))
          : [...(list?.allows ?? []).map(exception), ...(list?.rows ?? []).map(c => listed(c, f.id))]
      const total = Math.max(w?.inbox?.counts?.[f.id] ?? 0, drawn.length)
      if (total === 0) return []
      const left = total - Math.min(LISTED, drawn.length)
      return [
        fold(f.id, f.title, total, f.note),
        ...(isUnfolded(f.id) ? [...drawn.slice(0, LISTED), left > 0 ? <Text dimColor>  and {left} more</Text> : null] : []),
      ]
    })
    // One GitHub does not find comes first: only the person knows whether it was deleted.
    const unanswered = (w?.inbox?.unchecked ?? [])
      .filter(u => u.missing || u.why !== 'not asked yet')
      .sort((a, b) => Number(b.missing === true) - Number(a.missing === true))
    const headline = failed.waiting || w?.problem ? undefined : w?.inbox?.headline
    const isSure = w?.inbox?.certain !== false
    const rows = Object.values(w?.lists ?? {}).flatMap(l => l?.rows ?? [])
    const mine = new Set([...(w?.changes ?? []), ...later, ...rows].map(c => `${c.path}#${c.number}`))
    const others = (repo?.prs ?? []).filter(p => !mine.has(`${repo?.path}#${p.number}`))
    return page(
      <Box flexDirection="column">
        {heading('Foreman', true)}
        {w === null || failed.waiting ? unread('waiting', 'Reading…') : headline !== undefined ? (
          <Box flexDirection="column">
            <Text bold color={!isSure ? 'warning' : count(w) === 0 ? 'success' : undefined}>
              {headline}
            </Text>
            {w.inbox?.detail ? <Text dimColor>{w.inbox.detail}</Text> : null}
          </Box>
        ) : <Text bold>{w.problem || w.sentence || w.inbox?.sentence || w.inbox?.problem || (count(w) ? `${count(w)} waiting for you` : 'Nothing waits for you.')}</Text>}
      </Box>,
      repo === null || repo.problem !== null ? (
        repo?.problem ? <Text dimColor>{repo.problem}</Text> : unread('repository', 'Reading the repository…')
      ) : (
        <Box flexDirection="column">
          <Text>
            <Text bold>{repo.slug}</Text>{' '}
            <Text dimColor>
              · {repo.branch.name} · {repo.branch.verdict ?? repo.branch.problem}
            </Text>
          </Text>
          <Box gap={2} flexWrap="wrap">
            <Button key="branch" label="this branch" onPress={() => openChange($, { repo: repo.path })} />
            {forTrials(repo.path, repo.name, repo.trials === true)}
          </Box>
        </Box>
      ),
      headline !== undefined ? null : section('WAITING FOR YOU', w === null ? undefined : count(w)),
      ...(w?.changes ?? []).slice(0, SHOWN).map((c, i) => (
        <Box flexDirection="column" borderStyle="round" borderColor={i === 0 ? 'suggestion' : 'promptBorder'} paddingX={1}>
          <Text>
            <Text bold>{c.number === null ? c.branch : `#${c.number}`}</Text> {c.title}
          </Text>
          <Text dimColor>
            {c.current ? '' : `${c.repository} · `}
            {c.line}
          </Text>
          {facts(c)}
          <Box gap={2} flexWrap="wrap">
            {!isBusy && c.number !== null && (
              <Button
                key={`merge:${c.path}#${c.number}`}
                label="merge"
                hotkey={i === 0 ? 'm' : undefined}
                variant={i === 0 ? 'primary' : 'secondary'}
                onPress={() => run($, `Merge #${c.number}`, `merge ${c.number}${on(c.path)}`)}
              />
            )}
            {!isBusy && c.number !== null && (
              <Button
                key={`reject:${c.path}#${c.number}`}
                label="reject"
                hotkey={i === 0 ? 'r' : undefined}
                onPress={() => openReject($, c.number ?? 0, c.path)}
              />
            )}
            {timeButton(c, false)}
            <Button
              key={`open:${c.path}#${c.number ?? c.branch}`}
              label="open"
              onPress={() => openChange($, { repo: c.path, ...(c.number === null ? { branch: c.branch } : { number: c.number }) })}
            />
          </Box>
        </Box>
      )),
      ...(w?.allows ?? []).slice(0, SHOWN).map(exception),
      count(w) > shown ? <Text dimColor>and {count(w) - shown} more</Text> : null,
      ...unanswered.slice(0, TOLD).map(u => (
        <Box flexDirection="column">
          <Text>
            <Text bold>{u.repo}</Text> <Text color="warning">{u.missing ? 'not found' : 'not checked'}</Text>
          </Text>
          <Text dimColor>
            {u.why}
            {u.missing ? ': deleted, or out of this login’s reach. Left, its changes go to the history, and it is followed again when an agent works there.' : ''}
          </Text>
          {u.missing && !isBusy ? (
            <Button key={`unfollow:${u.repo}`} label="stop following" onPress={() => act($, `Stop following ${u.repo}`, { action: 'unfollow', repo: u.repo })} />
          ) : null}
        </Box>
      )),
      unanswered.length > TOLD ? <Text dimColor>and {unanswered.length - TOLD} more repositories not checked</Text> : null,
      ...lists,
      others.length === 0 ? null : fold('others', 'Other pull requests here', others.length),
      ...(isUnfolded('others') ? others.slice(0, LISTED) : []).map(p => (
        <Box flexDirection="column" paddingLeft={2}>
          <Button key={`pr-${p.number}`} plain label={`#${p.number} ${p.title}`} onPress={() => openChange($, { repo: repo?.path ?? '', number: p.number })} />
          {stations(p.line?.stages, p.line?.stale === true)}
        </Box>
      )),
      isUnfolded('others') && others.length > LISTED ? <Text dimColor>  and {others.length - LISTED} more</Text> : null,
      repo?.github ? <Text dimColor>GitHub: {repo.github}</Text> : null,
    )
  })
}
