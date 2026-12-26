import { expect, mock, test } from 'claude-code/testing'

const PANE = {
  plugin: 'foreman',
  component: 'Pane',
  requestId: 'foreman',
  props: { title: 'Foreman', isFocused: false, bodyColumns: 60, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} },
} as const

const WAITING = {
  what: 'waiting',
  problem: null,
  changes: [{ number: 6, branch: 'retry', title: 'Retry the upload', stage: 'ready', line: 'gate ok > review ok', path: '/r', repository: 'widgets', current: true }],
  allows: [
    { id: '3f2a3f2a', label: 'test skipped or isolated', file: 'tests/test_net.py', line: 14, message: 'm', marked_line: null, covers: null, path: '/o', repository: 'other', current: false },
  ],
}
const REPOSITORY = {
  what: 'repository',
  problem: null,
  name: 'widgets',
  slug: 'acme/widgets',
  path: '/r',
  branch: { name: 'fix', verdict: 'CLEAN', reasons: [], problem: null, uncommitted: 0 },
  prs: [],
  issues: [],
  github: null,
}
const QUESTION = { id: 'q1', question: 'Merge PR #6 of acme/widgets (abc1234, squash) into main?', options: [{ value: 'merge', label: 'Merge PR #6' }, { value: 'cancel', label: 'Cancel' }] }

const TYPED = { command: 'foreman', origin: { kind: 'composer' }, presentation: { isFullscreen: true, columns: 160 } } as const

type Sent = { event: string; look?: boolean; fresh?: boolean; head?: string; path?: string; number?: number; repo?: string; note?: string; args?: string; what?: string; action?: string; attended?: boolean; answer?: { id: string; value: string } }

/** The engine beneath the mod, with a Foreman that answers from memory; what it was asked is kept. */
function engine(on: Parameters<Parameters<typeof test>[1]>[1], broken?: { exitCode: number; stdout: string; stderr: string }, say?: (request: Sent) => unknown, over: { repo?: string; noPane?: boolean } = {}) {
  const sent: Sent[] = []
  const clock = mock.clock(on)
  mock.store(on)
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('turn.complete', () => ({ text: '' }))
  on('session.cwd', () => ({ value: '/r' }))
  on('session.id', () => ({ value: 's1' }))
  on('session.repo', () => ({ value: over.repo ?? null }) as never)
  on('tool.register', (_, e) => ({ value: { tool: `mcp__foreman__${e.name}` } }))
  on('tool.check', () => ({ decision: 'allow' }))
  on('command.register', () => ({ value: { command: 'foreman' } }))
  on('process.hookEnv', () => ({ value: { CLAUDE_CODE_SESSION_ATTENDED: '1' } }))
  on('ui.open', () => {
    if (over.noPane) throw new Error('no pane here')
    return { value: { isPlaced: true } }
  })
  const states: (string | undefined)[] = []
  on('ui.status', (_, e) => {
    states.push((e as { text?: string }).text)
    return { value: undefined }
  })
  const notices: string[] = []
  on('ui.notify', (_, e) => {
    notices.push(String(e.text))
    return { value: undefined } as never
  })
  const toasts: string[] = []
  on('ui.toast', (_, e) => {
    toasts.push(String(e.text))
    return { value: undefined }
  })
  on('process.run', async (_, e) => {
    const request = JSON.parse(e.init?.stdin ?? '{}') as Sent
    sent.push(request)
    const own = await say?.(request)
    const answer =
      own !== undefined ? own : request.event === 'view'
        ? request.what === 'waiting'
          ? WAITING
          : REPOSITORY
        : request.args?.startsWith('merge') && request.answer === undefined
          ? { question: QUESTION }
          : { reply: 'said' }
    const ran = broken ?? { exitCode: 0, stdout: JSON.stringify(answer), stderr: '' }
    return { value: { ...ran, isStdoutTruncated: false, isStderrTruncated: false } }
  })
  return { sent, toasts, states, notices, settle: () => clock.settle() }
}

test('a merge is one press, then a card, and only the card merges', async ($, on) => {
  const { sent, settle } = engine(on)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'merge:/r#6' })
  const asked = sent.filter(s => s.event === 'command')
  expect(asked.length).toBe(1)
  expect(asked[0]?.args).toBe('merge 6 --repo "/r"')
  expect(asked[0]?.answer).toBe(undefined)
  expect((await ui.find({ type: 'Text', text: /abc1234/ }))?.text).toBe(QUESTION.question)
  await ui.press({ key: 'pick-0' })
  await settle()
  expect(sent.filter(s => s.event === 'command')[1]?.answer).toEqual({ id: 'q1', value: 'merge' })
  await ui.unmount()
})

test('a command the person did not type finds nobody attending', async ($, on) => {
  const { sent, settle } = engine(on)
  for (const kind of ['scheduled-trigger', 'peer', 'sdk', 'bridge', 'composer'] as const) {
    for (const args of ['allow 3f2a3f2a', 'later 6', 'later 6 --undo']) {
      sent.length = 0
      await $.command.run({ ...TYPED, origin: { kind }, args })
      const command = sent.find(s => s.event === 'command')
      expect(command?.args).toBe(args)
      expect(command?.attended).toBe(kind === 'composer')
      await settle()
    }
  }
})

test('the agent reads the verdict of the directory it names, and decides nothing', async ($, on) => {
  const { sent } = engine(on, undefined, request => (request.event === 'check' ? { what: 'change', problem: null, verdict: 'BLOCKED' } : undefined))
  await $.session.start({ cwd: '/r', isInteractive: false } as never)
  const got = (await $.tool.call({ tool: 'mcp__foreman__foreman_check', path: '/other' } as never)) as { result?: unknown }
  expect(String(got.result)).toContain('BLOCKED')
  const asked = sent.filter(s => s.event === 'check')
  expect(asked.length).toBe(1)
  expect(asked[0]?.path).toBe('/other')
  expect(asked[0]?.attended).toBe(undefined)
})

test('the panel draws what waits on every surface', async ($, on) => {
  const { settle } = engine(on)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ type: 'Text', text: /Retry the upload/ })).toBeDefined()
    expect(await ui.find({ key: 'allow:/o#3f2a3f2a' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /other · tests.test_net.py:14/ })).toBeDefined()
    await ui.unmount()
  }
})

test('an answer Foreman could not give is said, and nothing is drawn from it', async ($, on) => {
  const { settle } = engine(on, { exitCode: 1, stdout: '', stderr: 'Foreman: boom' })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /could not run: Foreman: boom/ })).toBeDefined()
  expect(await ui.find({ key: 'merge:/r#6' })).toBe(undefined)
  await ui.unmount()
})

test('the inbox shows the full total and keeps both decisions on the displayed commit', async ($, on) => {
  const head = 'a'.repeat(40)
  const row = { ...WAITING.changes[0], why: 'ready', head, ci: 'CI failing' }
  const { sent, settle } = engine(on, undefined, r => r.what === 'waiting' ? {
    ...WAITING, total: 19, sentence: '19 things need your decision', changes: [row], put_off: [{ ...row, number: 7 }],
  } : undefined)
  await $.session.start({ cwd: '/r', isInteractive: true } as never)
  await settle()
  expect(sent.filter(r => r.event === 'view').map(r => r.what)).toEqual(['waiting'])
  expect(sent[0]?.look).toBe(undefined)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  expect(sent.some(r => r.what === 'waiting' && r.look === true)).toBe(true)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /19 things need your decision/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /ready · CI failing/ })).toBeDefined()
  expect(await ui.find({ key: 'merge:/r#6' })).toBeDefined()
  expect(await ui.find({ key: 'now:/r#7' })).toBe(undefined)
  await ui.press({ key: 'fold:later' })
  for (const [action, number] of [['later', 6], ['now', 7]] as const) {
    await ui.press({ key: `${action}:/r#${number}` })
    await settle()
    expect(sent.find(r => r.action === action)).toEqual({ cwd: '/r', session: 's1', attended: true, event: 'act', action, number, repo: '/r', head })
  }
  await ui.unmount()
})

const LISTED = { branch: 'x', title: 'T', repository: 'web', slug: 'acme/web', path: '/w', current: false, age: 7200, view: 'x' }

test('what is not the person’s turn is one folded line each, and says why once unfolded', async ($, on) => {
  const { sent, settle } = engine(on, undefined, r => r.what === 'waiting' ? {
    ...WAITING, changes: [], allows: [], total: 0,
    inbox: { total: 0, sentence: 'x', headline: 'Nothing needs your decision', detail: 'checked 2 min ago', certain: false, counts: { blocked: 1, moving: 0, history: 200, later: 0, trials: 2 },
      unchecked: [{ repo: 'acme/slow', why: 'timeout', missing: false }, { repo: 'acme/gone', why: 'no such repository', missing: true }, { repo: 'acme/new', why: 'not asked yet', missing: false }] },
    lists: { blocked: { rows: [{ ...LISTED, number: 9, said: 'conflicts with main' }], more: 0 }, moving: { rows: [], more: 0 },
      history: { rows: Array.from({ length: 50 }, (_, i) => ({ ...LISTED, number: 100 + i, said: 'merged on GitHub' })), more: 150 },
      trials: { rows: [{ ...LISTED, number: 3, path: '/t', said: 'a draft' }], more: 0, allows: [WAITING.allows[0]] } },
  } : r.what === 'repository' ? { ...REPOSITORY, trials: false } : undefined)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Nothing needs your decision/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /checked 2 min ago/ })).toBeDefined()
  expect(await ui.find({ key: 'fold:moving' })).toBe(undefined)
  expect(await ui.find({ type: 'Text', text: /conflicts with main/ })).toBe(undefined)
  for (const id of ['blocked', 'history', 'trials']) await ui.press({ key: `fold:${id}` })
  expect(await ui.find({ type: 'Text', text: /conflicts with main · 2 h ago/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /and 180 more/ })).toBeDefined()
  expect(await ui.find({ key: 'allow:/o#3f2a3f2a' })).toBeDefined()
  await ui.press({ key: 'fold:history' })
  expect(await ui.find({ type: 'Text', text: /and 180 more/ })).toBe(undefined)
  expect(await ui.find({ type: 'Text', text: /acme.new/ })).toBe(undefined)
  expect(await ui.find({ key: 'unfollow:acme/slow' })).toBe(undefined)
  await ui.press({ key: 'unfollow:acme/gone' })
  await settle()
  await ui.press({ key: 'trials:/r' })
  await settle()
  expect(sent.filter(r => r.event === 'act').map(r => [r.action, r.repo, (r as { on?: boolean }).on, r.attended])).toEqual([['unfollow', 'acme/gone', undefined, true], ['trials', '/r', true, true]])
  await ui.press({ key: 'row:blocked:acme/web#9' })
  await settle()
  expect(sent.find(r => r.what === 'change')?.number).toBe(9)
  await ui.unmount()
})

test('allow is one press, for that finding of that repository', async ($, on) => {
  const { sent, settle } = engine(on)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'allow:/o#3f2a3f2a' })
  await settle()
  const act = sent.find(s => s.event === 'act')
  expect(act).toEqual({ cwd: '/r', session: 's1', attended: true, event: 'act', action: 'allow', id: '3f2a3f2a', path: '/o' })
  await ui.unmount()
})

const REJECTION = (n: number) => ({ what: 'rejection', problem: null, number: n, title: `t${n}`, head: 'a', digest: `d${n}`, before: `about ${n}`, note_heading: '#### Note', after: 'end', needs_note: false, path: '/r' })
const TWO = { ...WAITING, changes: [WAITING.changes[0], { ...WAITING.changes[0], number: 7, title: 'Seven' }] }

/** A gate an answer waits at, so a test decides when it lands. */
function gate() {
  let open = () => {}
  const passed = new Promise<void>(resolve => (open = resolve))
  return { open: () => open(), passed }
}

test('a late answer never replaces the form on screen', async ($, on) => {
  const slow = gate()
  const { sent, settle } = engine(on, undefined, async q => {
    if (q.what === 'waiting') return TWO
    if (q.what !== 'rejection') return undefined
    if (q.number === 6) await slow.passed
    return REJECTION(q.number ?? 0)
  })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const first = ui.press({ key: 'reject:/r#6' })
  await settle()
  await ui.press({ key: 'back' })
  await ui.press({ key: 'reject:/r#7' })
  slow.open()
  await first
  await settle()
  expect(await ui.find({ type: 'Text', text: /^about 7$/ })).toBeDefined()
  expect(await ui.find({ key: 'read' })).toBe(undefined) // no earlier result stands over a form
  await ui.input({ key: 'note', text: 'for seven' })
  expect(await ui.find({ type: 'Text', text: /^#### Note$/ })).toBeDefined()
  await ui.press({ key: 'post' })
  await settle()
  const posted = sent.filter(q => q.event === 'act')
  expect(posted.length).toBe(1)
  expect([posted[0]?.number, posted[0]?.note]).toEqual([7, 'for seven'])
  await ui.unmount()
})

test('two quick presses post once', async ($, on) => {
  const slow = gate()
  const { sent, settle } = engine(on, undefined, async q => {
    if (q.what === 'rejection') return REJECTION(6)
    if (q.event === 'act') await slow.passed
    return undefined
  })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'reject:/r#6' })
  await settle()
  const presses = [ui.press({ key: 'post' }), ui.press({ key: 'post' }).catch(() => undefined)]
  await settle()
  slow.open()
  await Promise.all(presses)
  await settle()
  expect(sent.filter(q => q.event === 'act').length).toBe(1)
  await ui.unmount()
})

test('a refused merge is not told as done, and a failed refresh does not hide it', async ($, on) => {
  let isMerged = false
  const { settle, toasts } = engine(on, undefined, q => {
    if (q.event === 'command') {
      isMerged = true
      return { reply: 'Foreman will not merge PR #6: it is BLOCKED.' }
    }
    return isMerged ? { refused: 'gh is slow' } : undefined
  })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'merge:/r#6' })
  await settle()
  expect(toasts.join()).not.toMatch(/done|merged/i)
  expect(await ui.find({ type: 'Text', text: /will not merge PR #6/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /gh is slow/ })).toBeDefined()
  await ui.unmount()
})

test('a list that was not read is not an empty one', async ($, on) => {
  const { settle } = engine(on, { exitCode: 1, stdout: '', stderr: 'boom' })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Nothing waits/ })).toBe(undefined)
  await ui.unmount()
})

test('a merge that was cut short does not say it failed', async ($, on) => {
  const { settle } = engine(on, undefined, q => {
    if (q.event === 'command') throw new Error('timed out')
    return undefined
  })
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'merge:/r#6' })
  await settle()
  expect(await ui.find({ type: 'Text', text: /not known whether it merged/ })).toBeDefined()
  await ui.unmount()
})

test('what another session found already there is counted and is no news', { options: { notify: true } }, async ($, on) => {
  let now = { total: 0, news: 0 }
  const { notices, states, settle } = engine(on, undefined, r => (r.what === 'waiting' ? { ...WAITING, ...now } : undefined))
  await $.session.start({ cwd: '/r', isInteractive: true } as never)
  await settle()
  for (const [total, news, told] of [[3, 0, []], [4, 1, ['4 waiting for you']], [4, 1, ['4 waiting for you']]] as const) {
    now = { total, news }
    await $.turn.complete({ reason: 'answer', answer: 'done' } as never)
    await settle()
    expect(notices).toEqual([...told])
    expect(states.at(-1)).toBe(`${total} waiting for you`)
  }
})

test('a session starts with what is known here, and GitHub is asked after', async ($, on) => {
  let answerGitHub = () => {}
  const { sent, settle } = engine(on, undefined, r => (r.look ? new Promise(done => (answerGitHub = () => done(undefined))) : undefined), { repo: '/r' })
  await $.session.start({ cwd: '/r', isInteractive: true } as never)
  await settle()
  expect(sent.filter(r => r.what === 'waiting').map(r => r.look)).toEqual([undefined, true])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ key: 'merge:/r#6' })).toBeDefined() // GitHub has not answered yet
  answerGitHub()
  await settle()
  await ui.unmount()
})

test('without a pane, what waits is read all the same', async ($, on) => {
  const { sent, states, settle } = engine(on, undefined, undefined, { repo: '/r', noPane: true })
  await $.session.start({ cwd: '/r', isInteractive: true } as never)
  await settle()
  expect(sent.map(r => [r.what, r.look])).toEqual([['waiting', undefined]])
  expect(states.at(-1)).toMatch(/waiting for you/)
})

test('an old look that lands late changes nothing, and only the person\'s refresh lifts the wait after a failure', async ($, on) => {
  const held: ((answer: unknown) => void)[] = []
  let isHeld = false
  const { sent, states, settle } = engine(on, undefined, r => (r.what === 'waiting' && isHeld ? new Promise(done => held.push(done)) : undefined))
  await $.session.start({ cwd: '/r', isInteractive: true } as never)
  await $.command.run({ ...TYPED, args: '' })
  await settle()
  sent.length = 0
  isHeld = true
  await $.turn.complete({ reason: 'answer', answer: 'done' } as never)
  await settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const pressed = ui.press({ key: 'refresh' })
  await settle()
  expect(sent.filter(r => r.what === 'waiting').map(r => [r.look, r.fresh])).toEqual([[true, undefined], [true, true]])
  held[1]?.({ ...WAITING, total: 5, sentence: '5 things need your decision' })
  await pressed
  await settle()
  held[0]?.({ refused: 'too late' })
  await settle()
  expect(states.at(-1)).toBe('5 waiting for you')
  expect(await ui.find({ type: 'Text', text: /5 things need your decision/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /too late/ })).toBe(undefined)
  await ui.unmount()
})
