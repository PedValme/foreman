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

import type { Change, Job, Question, Reason, Rejection, Repository, Said, Screen, Station, Waiting } from '../types'

const PANE = 'foreman'
const HOME: Screen = { at: 'home' }
const VIEW_MS = 90_000 // a verdict has 60 seconds, and gh its own time
const ACT_MS = 600_000 // the most Claude Code gives a program: a review (seven minutes) and gh
const SHOWN = 6

const screen = atom({ plugin: 'foreman', key: 'screen' } as const, HOME, { shape: 'screen-1' })
const waiting = atom({ plugin: 'foreman', key: 'waiting' } as const, null, { shape: 'waiting-1' })
const repository = atom({ plugin: 'foreman', key: 'repository' } as const, null, { shape: 'repository-1' })
const change = atom({ plugin: 'foreman', key: 'change' } as const, null, { shape: 'change-1' })
const rejection = atom({ plugin: 'foreman', key: 'rejection' } as const, null, { shape: 'rejection-1' })
const jobs = atom({ plugin: 'foreman', key: 'jobs' } as const, [], { shape: 'jobs-1' })
const said = atom({ plugin: 'foreman', key: 'said' } as const, null, { shape: 'said-1' })
const note = atom({ plugin: 'foreman', key: 'note' } as const, '')
const isClosing = atom({ plugin: 'foreman', key: 'isClosing' } as const, false)
const isOpen = atom({ plugin: 'foreman', key: 'isOpen' } as const, false)
const tick = atom({ plugin: 'foreman', key: 'tick' } as const, 0)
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

async function look($: EngineInterface, request: { what: string } & Record<string, unknown>): Promise<Answer | undefined> {
  const answer = await ask($, { event: 'view', ...request }, VIEW_MS)
  // an answer to something else has none of the lists a screen draws
  const isMine = (answer as { what?: unknown }).what === request.what
  const problem = problemOf(answer) ?? (isMine ? undefined : 'Foreman gave no answer.')
  if (problem !== undefined) {
    await tell($, problem, true)
    return undefined
  }
  return answer
}

function count(w: Waiting | null): number {
  return w === null ? 0 : w.changes.length + w.allows.length
}

/** What waits for the person: small local files, no network. */
async function lookWaiting($: EngineInterface) {
  const answer = await look($, { what: 'waiting' })
  if (answer === undefined) {
    return
  }
  const now = answer as unknown as Waiting
  await update($, waiting, () => now)
  const n = count(now)
  $.ui.status(n === 0 ? undefined : `${n} waiting for you`)
}

/** The repository: the branch's verdict, and what `gh` says of its pull requests. Only while the panel is open. */
async function lookRepository($: EngineInterface, fresh = false) {
  const answer = await look($, { what: 'repository', fresh })
  if (answer !== undefined) {
    await update($, repository, () => answer as unknown as Repository)
  }
}

async function refresh($: EngineInterface, fresh = false) {
  await Promise.all([lookWaiting($), lookRepository($, fresh)])
}

async function openChange($: EngineInterface, to: { number?: number; branch?: string; repo: string }) {
  await update($, change, () => null)
  await update($, screen, (): Screen => ({ at: 'change', ...to }))
  const answer = await look($, { what: 'change', ...to })
  if (answer !== undefined) {
    await update($, change, () => answer as unknown as Change)
  }
}

async function openReject($: EngineInterface, number: number, repo: string) {
  await update($, rejection, () => null)
  await update($, note, () => '')
  await update($, isClosing, () => false)
  await update($, screen, (): Screen => ({ at: 'reject', number, repo }))
  const answer = await look($, { what: 'rejection', number, repo })
  if (answer !== undefined) {
    await update($, rejection, () => answer as unknown as Rejection)
  }
}

/** Runs one thing the person asked for, in view from its start to its result (docs/rules.md, rule 28). */
async function work($: EngineInterface, label: string, request: Record<string, unknown>): Promise<Answer> {
  const since = await $.clock.now()
  const job: Job = { id: since, label, since }
  await update($, said, () => null)
  await update($, tick, () => since)
  await update($, jobs, list => [...list, job])
  const answer = await ask($, { attended: true, ...request }, ACT_MS)
  await update($, jobs, list => list.filter(j => j.id !== job.id))
  return answer
}

async function finish($: EngineInterface, label: string, answer: Answer) {
  const problem = problemOf(answer)
  await tell($, problem ?? answer.reply ?? '', problem !== undefined)
  await update($, screen, () => HOME)
  $.ui.toast(problem === undefined ? `${label}: done` : `${label}: not done`)
  await refresh($, true)
}

/** A `/foreman` command from a button. A merge answers with its question, which becomes the card to confirm. */
async function run($: EngineInterface, label: string, args: string, answer?: { id: string; value: string }) {
  const got = await work($, label, { event: 'command', args, ...(answer === undefined ? {} : { answer }) })
  const question = got.question
  if (question !== undefined) {
    await update($, screen, (): Screen => ({ at: 'ask', args, question }))
    await showPane($)
    return
  }
  await finish($, label, got)
}

async function act($: EngineInterface, label: string, request: Record<string, unknown>) {
  await finish($, label, await work($, label, { event: 'act', ...request }))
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
  await update($, reviewer, () => problemOf(answer) ?? answer.reply ?? '')
}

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
  hook('session.start', async ($, e, next) => {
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
      argumentHint: '[status|verdict|review|merge|reject|allow|pipeline|use|help]',
      immediate: true,
    })
    const started = await next(e)
    if (e.isInteractive) {
      void lookWaiting($) // what waits in any repository, wherever this session is
    }
    if (e.isInteractive && (await $.session.repo()) !== null) {
      if ((await $.store.get('closed')) !== true) {
        void showPane($).then(() => lookRepository($))
      }
    }
    return started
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
    const answer = await ask($, { event: 'command', args, attended }, ACT_MS)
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
    const before = count(await read($, waiting))
    void (async () => {
      await lookWaiting($)
      if (await read($, isOpen)) {
        await lookRepository($)
      }
      const now = count(await read($, waiting))
      if (now > before && options.notify === true) {
        await $.ui.notify(`${now} waiting for you`, { title: 'Foreman' })
      }
    })()
    return done
  })

  hook('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const w = await read($, waiting)
    if (e.props.hasSurvey || w === null || count(w) === 0 || (await read($, isOpen))) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)
    const first = w.changes.find(c => c.number !== null)
    const words = [
      w.changes.length > 0 ? `${w.changes.length} to decide` : '',
      w.allows.length > 0 ? `${w.allows.length} to allow or not` : '',
    ].filter(s => s !== '')
    return (
      <Box flexDirection="column">
        <Text wrap="truncate-end">
          <Text bold color="suggestion">
            Foreman
          </Text>{' '}
          {words.join(' · ')}
          {first === undefined ? '' : ` · #${first.number} ${first.title}`}
        </Text>
        <Box gap={2}>
          <Button key="open" label="open the panel" variant="primary" onPress={() => showPane($).then(() => refresh($))} />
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
          <Button key="reviewer" label="reviewer" onPress={() => openReviewer($)} />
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
    const stations = (list: Station[] | undefined) =>
      list === undefined ? null : (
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
    // what is running and the last result, under the heading: a long list below never hides them
    const news = (
      <Box flexDirection="column">
        {running.map(j => (
          <Text color="suggestion">
            ◐ {j.label} {Math.max(0, Math.round((now - j.since) / 1000))}s
          </Text>
        ))}
        {last !== null && last.text !== '' && (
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
                variant={o.value === 'cancel' ? 'secondary' : 'primary'}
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
          <Button key="turn-off" label="only when I ask or merge" onPress={() => setReviewer($, 'every-turn off')} />
          <Button key="default" label="default reviewer" onPress={() => setReviewer($, 'default')} />
        </Box>,
      )
    }

    if (at.at === 'reject') {
      const r = await read($, rejection)
      const text = await read($, note)
      const closes = await read($, isClosing)
      if (r === null || r.problem !== null) {
        return page(heading(`Reject #${at.number}`), <Text dimColor>{r?.problem ?? 'Reading the change…'}</Text>)
      }
      const canPost = !isBusy && (!r.needs_note || text.trim() !== '')
      return page(
        heading(`Reject #${r.number}`),
        <Text dimColor>Posted on GitHub as your comment:</Text>,
        <Box flexDirection="column" borderStyle="round" borderColor="promptBorder" paddingX={1}>
          {r.before.split('\n').map(l => (
            <Text>{l === '' ? ' ' : l}</Text>
          ))}
          <Text dimColor>{text === '' ? '+ your note' : text}</Text>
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
        return page(heading(title), <Text dimColor>{c?.problem ?? 'Reading the change…'}</Text>)
      }
      const target = c.number === null ? c.branch : String(c.number)
      return page(
        heading(c.number === null ? c.branch : `#${c.number} ${c.title}`),
        <Text dimColor>
          {c.slug} · {c.branch}
          {c.base === null ? '' : ` → ${c.base}`}
        </Text>,
        stations(c.line?.stages),
        section(c.verdict ?? 'NO VERDICT', c.reasons.length === 0 ? undefined : c.reasons.length),
        ...reasons(c.reasons),
        c.review === null ? null : section(`REVIEW: ${c.review.verdict}${c.review.stale === true ? ' (of an earlier version)' : ''}`),
        ...(c.review?.findings ?? []).slice(0, SHOWN).map(f => (
          <Box flexDirection="column">
            <Text>
              <Text bold>{f.severity}</Text> {place(f.file, f.line)} {f.title}
            </Text>
            <Text dimColor>{f.why}</Text>
          </Box>
        )),
        c.ci === null ? null : <Text dimColor>CI: {c.ci} (shown, never decides)</Text>,
        c.closes.length === 0 ? null : <Text dimColor>Closes {c.closes.join(', ')}</Text>,
        c.waits.length === 0 ? null : section('BEFORE IT CAN MERGE'),
        ...c.waits.map(w => <Text>{w.text}</Text>),
        <Box gap={2} marginTop={1} flexWrap="wrap">
          {!isBusy && c.number !== null && c.waits.length === 0 && (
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

    const w = await read($, waiting)
    const repo = await read($, repository)
    const mine = new Set((w?.changes ?? []).map(c => `${c.path}#${c.number}`))
    const others = (repo?.prs ?? []).filter(p => !mine.has(`${repo?.path}#${p.number}`))
    return page(
      heading('Foreman', true),
      repo === null || repo.problem !== null ? (
        <Text dimColor>{repo?.problem ?? 'Reading the repository…'}</Text>
      ) : (
        <Box flexDirection="column">
          <Text>
            <Text bold>{repo.slug}</Text>{' '}
            <Text dimColor>
              · {repo.branch.name} · {repo.branch.verdict ?? repo.branch.problem}
            </Text>
          </Text>
          <Box gap={2} flexWrap="wrap">
            <Button key="branch" label="this branch" onPress={() => openChange($, { repo: repo.path, branch: repo.branch.name })} />
            <Button key="refresh" label="refresh" onPress={() => refresh($, true)} />
          </Box>
        </Box>
      ),
      section('WAITING FOR YOU', count(w)),
      count(w) === 0 ? <Text dimColor>Nothing waits for you.</Text> : null,
      ...(w?.changes ?? []).slice(0, SHOWN).map((c, i) => (
        <Box flexDirection="column" borderStyle="round" borderColor={i === 0 ? 'suggestion' : 'promptBorder'} paddingX={1}>
          <Text>
            <Text bold>{c.number === null ? c.branch : `#${c.number}`}</Text> {c.title}
          </Text>
          <Text dimColor>
            {c.current ? '' : `${c.repository} · `}
            {c.line}
          </Text>
          <Box gap={2} flexWrap="wrap">
            {!isBusy && c.number !== null && (
              <Button
                key={`merge-${i}`}
                label="merge"
                hotkey={i === 0 ? 'm' : undefined}
                variant={i === 0 ? 'primary' : 'secondary'}
                onPress={() => run($, `Merge #${c.number}`, `merge ${c.number}${on(c.path)}`)}
              />
            )}
            {!isBusy && c.number !== null && (
              <Button
                key={`reject-${i}`}
                label="reject"
                hotkey={i === 0 ? 'r' : undefined}
                onPress={() => openReject($, c.number ?? 0, c.path)}
              />
            )}
            <Button
              key={`open-${i}`}
              label="open"
              onPress={() => openChange($, { repo: c.path, ...(c.number === null ? { branch: c.branch } : { number: c.number }) })}
            />
          </Box>
        </Box>
      )),
      ...(w?.allows ?? []).slice(0, SHOWN).map((a, i) => (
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
                key={`allow-${i}`}
                label="allow for 24 h"
                onPress={() => act($, `Allow ${a.id}`, { action: 'allow', id: a.id, path: a.path })}
              />
              <Button key={`deny-${i}`} label="do not allow" onPress={() => act($, `Not allow ${a.id}`, { action: 'deny', id: a.id, path: a.path })} />
            </Box>
          )}
        </Box>
      )),
      others.length === 0 ? null : section('OTHER PULL REQUESTS', others.length),
      ...others.slice(0, SHOWN).map(p => (
        <Box flexDirection="column">
          <Button key={`pr-${p.number}`} plain label={`#${p.number} ${p.title}`} onPress={() => openChange($, { repo: repo?.path ?? '', number: p.number })} />
          {stations(p.line?.stages)}
        </Box>
      )),
      repo?.github ? <Text dimColor>GitHub: {repo.github}</Text> : null,
    )
  })
}
