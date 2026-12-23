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

type Sent = { event: string; path?: string; number?: number; repo?: string; note?: string; args?: string; what?: string; action?: string; attended?: boolean; answer?: { id: string; value: string } }

/** The engine beneath the mod, with a Foreman that answers from memory; what it was asked is kept. */
function engine(on: Parameters<Parameters<typeof test>[1]>[1], broken?: { exitCode: number; stdout: string; stderr: string }, say?: (request: Sent) => unknown) {
  const sent: Sent[] = []
  const clock = mock.clock(on)
  mock.store(on)
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.cwd', () => ({ value: '/r' }))
  on('session.id', () => ({ value: 's1' }))
  on('session.repo', () => ({ value: null }))
  on('tool.register', (_, e) => ({ value: { tool: `mcp__foreman__${e.name}` } }))
  on('tool.check', () => ({ decision: 'allow' }))
  on('command.register', () => ({ value: { command: 'foreman' } }))
  on('process.hookEnv', () => ({ value: { CLAUDE_CODE_SESSION_ATTENDED: '1' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.status', () => ({ value: undefined }))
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
  return { sent, toasts, settle: () => clock.settle() }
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
    sent.length = 0
    await $.command.run({ ...TYPED, origin: { kind }, args: 'allow 3f2a3f2a' })
    const command = sent.find(s => s.event === 'command')
    expect(command?.args).toBe('allow 3f2a3f2a')
    expect(command?.attended).toBe(kind === 'composer')
    await settle()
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
