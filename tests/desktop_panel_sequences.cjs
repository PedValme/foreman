// The Desktop panel through the sequences that hid it in the real app: navigation while a refresh is in flight, the
// REST call failing after a success, two commands sent quickly, a click with no chat box on screen, dispose and
// re-register, the status-bar chip, a render error, and a failed review with no bounce. Run by
// test_desktop_panel_sequences.py: node <this> <node_modules> <out dir with react.js and plugin.classic.js> <shim.js>
'use strict'
const fs = require('fs')
const path = require('path')

const [nodeModules, outDir, shimFile] = process.argv.slice(2)
const { JSDOM } = require(path.join(nodeModules, 'jsdom'))

const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', { runScripts: 'outside-only', pretendToBeVisual: true })
const w = dom.window
w.eval(fs.readFileSync(path.join(outDir, 'react.js'), 'utf8'))
w.eval(fs.readFileSync(shimFile, 'utf8'))
w.eval(fs.readFileSync(path.join(outDir, 'plugin.classic.js'), 'utf8'))

const M = w.__PREVIEW_MODULES__
const S = w.__PREVIEW_SDK__
const host = M['@hermes/plugin-sdk'].host
const plugin = w.__FOREMAN_PLUGIN__
const { createRoot } = M['react-dom/client']
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

const failures = []
const uncaught = []
function check(name, ok, detail) {
  if (!ok) failures.push(`${name}${detail ? ': ' + detail : ''}`)
}
w.addEventListener('error', e => uncaught.push(String(e.error || e.message)))

function station(name, status, detail) { return { name, status, detail: detail || '', at: null } }
function item(number, o) {
  return Object.assign({
    id: `acme/app#pr:${number}`, repo: 'acme/app', root: '/w/app',
    target: { kind: 'pr', number, branch: `feat/${number}`, title: `Change ${number}`, url: null },
    head: 'a'.repeat(40), stage: 'gate', bounces: 0, max_bounces: 3, updated: new Date().toISOString(),
    stages: [station('gate', 'fail', '1 blocker'), station('review', 'pending'), station('owner', 'pending'), station('merge', 'pending')],
    events: [{ at: new Date().toISOString(), text: 'Gate blocked the commit' }]
  }, o || {})
}
const snap = items => ({ version: 1, items, problem: null })
const BLOCKED = snap([item(6), item(7)])
const PASSED = { stage: 'ready', stages: [station('gate', 'pass'), station('review', 'pass'), station('owner', 'pending'), station('merge', 'pending')] }
const TWO = snap([item(6, PASSED), item(7, PASSED)])

function reset() {
  S.preview.chat.set([])
  S.preview.draft.set('')
  S.preview.toasts.set([])
  S.preview.paneVisible.set(true)
  host.composer.submit = (sessionId, text) => { S.preview.chat.set(S.preview.chat.get().concat([{ kind: 'sent', text }])); return true }
  host.composer.setDraft = (sessionId, text) => { S.preview.draft.set(text); S.preview.chat.set(S.preview.chat.get().concat([{ kind: 'draft', text: text.trim() }])); return Promise.resolve(true) }
  delete host.revealPane
}
const kinds = kind => S.preview.chat.get().filter(m => m.kind === kind).map(m => m.text)
const toasts = () => S.preview.toasts.get().map(t => t.message).join(' | ')

function mount(backend) {
  const env = S.createContext(backend)
  plugin.register(env.ctx)
  const pane = env.contributions.find(c => c.area === 'panes')
  const chip = env.contributions.find(c => c.area === 'statusBar.right')
  const paneEl = w.document.createElement('div')
  const chipEl = w.document.createElement('div')
  w.document.body.append(paneEl, chipEl)
  const onUncaughtError = error => uncaught.push(String(error && error.message))
  const roots = [createRoot(paneEl, { onUncaughtError }), createRoot(chipEl, { onUncaughtError })]
  roots[0].render(pane.render())
  roots[1].render(chip.render())
  const element = pane.render()
  const store = element.props.store || element.props.children.props.store
  return {
    env, paneEl, chipEl, store,
    text: () => paneEl.textContent,
    buttons: label => [...paneEl.querySelectorAll('button')].filter(b => b.textContent.includes(label)),
    unmount() { roots.forEach(r => r.unmount()); env.dispose(); paneEl.remove(); chipEl.remove() }
  }
}

async function restFailsAfterSuccess() {
  reset()
  let fail = false
  const m = mount(() => (fail ? Promise.reject(new Error('401 Unauthorized')) : Promise.resolve(JSON.parse(JSON.stringify(TWO)))))
  await sleep(80)
  check('rest: first answer drawn', m.text().includes('Change 6'), m.text().slice(0, 200))
  fail = true
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  check('rest: cards stay after a failure', m.text().includes('Change 6') && m.text().includes('Change 7'))
  check('rest: says reconnecting', m.text().includes('reconnecting'))
  fail = false
  m.env.emit('message.complete')
  await sleep(80)
  check('rest: recovers', !m.text().includes('reconnecting'))
  m.unmount()
}

// The profile changed to one without Foreman, or the plugin was turned off: one 404 may be a restart, two are the answer.
async function goneAfterTwoOffs() {
  reset()
  let fail = ''
  S.preview.where = () => ({ here: { path: '/w/app', name: 'app', repository: '/w/app' }, target: { path: '/w/app', name: 'app', branch: 'x', why: 'w', pinned: false }, differs: false, ids: ['acme/app#pr:6', 'acme/app#pr:7'], allow: 0 })
  S.preview.read = p => ({ what: p.what, problem: null, changes: [], allows: [{ id: 'bf281514', rule: 'r', label: 'test skipped', file: 'tests/t.py', line: 2, covers: 'c', repository: 'app', path: '/w/app' }] })
  const m = mount(() => (fail ? Promise.reject(new Error(fail)) : Promise.resolve(JSON.parse(JSON.stringify(TWO)))))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(100) }
  await sleep(150)
  check('off: buttons to begin with', m.buttons('Merge #').length === 2 && m.buttons('Allow for').length === 1, m.text())
  fail = '404 Not Found'
  await again()
  check('off: the first one keeps what is on screen', m.text().includes('Change 6') && m.text().includes('reconnecting'), m.text().slice(0, 200))
  fail = '503 Service Unavailable'
  await again()
  fail = '404 Not Found'
  await again()
  check('off: another failure between two is not two in a row', m.text().includes('Change 6'), m.text().slice(0, 200))
  await again()
  check('off: the second says so', m.text().includes('Foreman is not running for this profile') && !m.text().includes('Change 6'), m.text().slice(0, 300))
  check('off: and leaves nothing to press on what is not its', ['Merge #', 'Allow for', 'Do not allow', 'Another repository'].every(b => m.buttons(b).length === 0), m.text())
  check('off: the chip and the tab count nothing', !/\d/.test(m.chipEl.textContent) && !m.paneEl.querySelector('.fm-tab-n'), m.chipEl.textContent)
  fail = ''
  m.buttons('Retry')[0].click()
  await sleep(100)
  check('off: comes back', m.text().includes('Change 6') && !m.text().includes('reconnecting'), m.text().slice(0, 200))
  delete S.preview.where
  delete S.preview.read
  m.unmount()
}

// A finding the agent marked waits for the person like a change does: said by the chip and the header, not only the tab.
async function countsWhatWaitsForAnOk() {
  reset()
  const allow = id => ({ id, rule: 'test-skipped', label: 'test skipped', file: 'tests/t.py', line: 2, covers: 'c', repository: 'app', path: '/w/app' })
  let target = { path: '/w/app', name: 'app', branch: 'x', why: 'w', pinned: false }
  S.preview.where = () => (target ? { here: { path: '/w/app', name: 'app', repository: '/w/app' }, target, differs: false, ids: [], allow: 2 } : { off: true })
  S.preview.read = p => ({ what: p.what, problem: null, changes: [], allows: [allow('aaaaaaaa'), allow('bbbbbbbb')] })
  const waits = Object.assign(snap([]), { asks: [{ id: 'aaaaaaaa:t', root: '/w/app' }, { id: 'bbbbbbbb:t', root: '/w/app' }] })
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(waits))))
  await sleep(150)
  const sub = () => m.paneEl.querySelector('.fm-sub').textContent
  const tab = () => (m.paneEl.querySelector('.fm-tab-n') || {}).textContent
  check('ok: the chip, the header and the tab say the same', m.chipEl.textContent.includes('2 waiting for you') && sub() === '2 waiting for you' && tab() === '2', `${m.chipEl.textContent}|${sub()}|${tab()}`)
  check('ok: the chip looks like it', m.chipEl.querySelector('button').getAttribute('data-tone') === 'owner')
  check('ok: no first-use guide with something to decide', m.buttons('Allow for').length === 2 && !m.text().includes('Work as always') && !m.text().includes('No changes on the line yet'), m.text())
  target = null
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(150)
  check('ok: without a chat to decide from it says how many and where', sub() === '2 waiting for you' && m.text().includes('2 findings wait for your OK') && !m.text().includes('Work as always'), m.text())
  delete S.preview.where
  delete S.preview.read
  m.unmount()
}

async function navigationWhileRefreshing() {
  reset()
  let release = null
  let calls = 0
  const m = mount(() => {
    calls += 1
    if (calls === 1) return Promise.resolve(JSON.parse(JSON.stringify(TWO)))
    return new Promise(resolve => { release = () => resolve(JSON.parse(JSON.stringify(TWO))) })
  })
  await sleep(80)
  m.env.emit('plugin.foreman.pipeline.updated') // a refresh now in flight
  // The main area turns into a page (no chat box on screen) and the pane is hidden and shown again meanwhile.
  host.composer.submit = () => false
  host.state.focusedSessionId.set(null) // and no chat to act for
  S.preview.paneVisible.set(false)
  S.preview.paneVisible.set(true)
  m.env.emit('plugin.foreman.pipeline.updated')
  const merge = m.buttons('Merge #')
  check('nav: buttons are there', merge.length === 2, String(merge.length))
  merge[0].click()
  await sleep(30)
  // No chat box on screen: the clipboard, never a hidden chat's draft, never a navigation.
  check('nav: copied, not sent nor drafted', kinds('clipboard').some(t => /^\/foreman merge [67] --repo acme\/app$/.test(t)) &&
    kinds('sent').length === 0 && kinds('draft').length === 0, JSON.stringify(S.preview.chat.get()))
  check('nav: toast says why', toasts().includes('No chat on screen'), toasts())
  check('nav: no app action ran', kinds('action').length === 0)
  release && release()
  await sleep(50)
  check('nav: still drawn', m.text().includes('Change 7') && m.store.get().phase === 'ready')
  check('nav: still no app action', kinds('action').length === 0 && kinds('did').length === 0)
  host.state.focusedSessionId.set('chat-1')
  m.unmount()
}

async function doubleSubmit() {
  reset()
  await sleep(1600) // past the repeat window of the clicks in the previous sequence
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(TWO))))
  await sleep(80)
  const [a, b] = m.buttons('Merge #')
  a.click(); b.click(); a.click()
  await sleep(30)
  const did = kinds('did').map(t => JSON.parse(t))
  check('double: a repeat click is one action, two cards two', did.length === 2, JSON.stringify(did))
  check('double: the right ones, for this chat and its folder', JSON.stringify(did.map(d => [d.action, d.number, d.repo, d.session_id, d.cwd]).sort()) ===
    '[["merge",6,"acme/app","chat-1","/home/dev/app"],["merge",7,"acme/app","chat-1","/home/dev/app"]]', JSON.stringify(did))
  check('double: nothing in the chat', kinds('sent').length === 0 && kinds('draft').length === 0)
  check('double: pane intact', m.text().includes('Change 6'))
  m.unmount()
}

async function disposeAndRegisterAgain() {
  reset()
  const styles = () => w.document.querySelectorAll('style#foreman-plugin-style').length
  let release = null
  let first = true
  const m = mount(() => {
    if (first) { first = false; return new Promise(resolve => { release = () => resolve(JSON.parse(JSON.stringify(TWO))) }) }
    return Promise.resolve(JSON.parse(JSON.stringify(TWO)))
  })
  check('dispose: one style element', styles() === 1, String(styles()))
  const store = m.store
  m.unmount() // disabled while its first request is still out
  check('dispose: style removed', styles() === 0, String(styles()))
  release()
  await sleep(30)
  check('dispose: a late answer writes nothing', store.get().phase === 'loading', store.get().phase)
  // Registered twice without a dispose in between (a module the host could not unload): still one style element.
  const a = mount(() => Promise.resolve(JSON.parse(JSON.stringify(TWO))))
  const b = mount(() => Promise.resolve(JSON.parse(JSON.stringify(TWO))))
  check('register twice: one style element', styles() === 1, String(styles()))
  await sleep(80)
  check('register again: draws', b.text().includes('Change 6'))
  check('register: forgets a stale dismissal of its pane', S.preview.undismissed.every(id => id === 'foreman:pane') &&
    S.preview.undismissed.length >= 3, JSON.stringify(S.preview.undismissed))
  a.unmount(); b.unmount()
  // A host member that throws during register() must not stop the pane from registering (a throw there rolls back
  // every contribution, and an unregistered pane is the one layout adoption cannot put back).
  const saved = host.paneVisibility
  host.paneVisibility = () => { throw new Error('host broke') }
  const env = S.createContext(() => Promise.resolve(JSON.parse(JSON.stringify(TWO))))
  let threw = null
  try { plugin.register(env.ctx) } catch (err) { threw = err }
  host.paneVisibility = saved
  check('register: never throws', threw === null, String(threw))
  check('register: pane registered anyway', env.contributions.some(c => c.area === 'panes' && c.id === 'pane'))
  env.dispose()
}

async function chipBringsThePaneForward() {
  reset()
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(BLOCKED))))
  await sleep(80)
  check('chip: counts', m.chipEl.textContent.includes('2 blocked'), m.chipEl.textContent)
  S.preview.paneVisible.set(false)
  const revealed = []
  host.revealPane = id => { revealed.push(id); S.preview.paneVisible.set(true) }
  m.chipEl.querySelector('button').click()
  await sleep(400)
  check('chip: revealPane with the scoped id', revealed.join() === 'foreman:pane', revealed.join())
  check('chip: no toast when it worked', toasts() === '', toasts())
  check('chip: never toggles a sidebar', kinds('action').length === 0, JSON.stringify(kinds('action')))
  delete host.revealPane
  S.preview.paneVisible.set(false)
  m.chipEl.querySelector('button').click()
  await sleep(30)
  check('chip: older desktop gets a precise toast', toasts().includes('Ctrl+J') && toasts().includes('Capabilities'), toasts())
  check('chip: still no app action', kinds('action').length === 0)
  m.unmount()
}

async function renderErrorStaysInside() {
  reset()
  const odd = snap([null, 5, { id: 9, stage: 'gate', target: { kind: 'pr', number: 9, title: { x: 1 } }, stages: 'x',
    events: [{ text: { a: 1 } }, null] }])
  const m = mount(() => Promise.resolve(odd))
  await sleep(80)
  check('odd data: drawn without an error', !m.text().includes('hit an error') && uncaught.length === 0, m.text().slice(0, 200))
  const boom = {}
  Object.defineProperty(boom, 'stage', { enumerable: true, get() { throw new Error('boom') } })
  m.store.set({ phase: 'ready', snapshot: snap([boom]), error: null })
  await sleep(30)
  check('throw: the panel shows its reload card', m.text().includes('Foreman panel hit an error'), m.text().slice(0, 200))
  check('throw: the chip shows its reload state', m.chipEl.textContent.includes('reload'), m.chipEl.textContent)
  check('throw: nothing reached the host', uncaught.length === 0, uncaught.join())
  m.store.set({ phase: 'ready', snapshot: JSON.parse(JSON.stringify(TWO)), error: null })
  m.buttons('Reload')[0].click()
  await sleep(30)
  check('throw: reload draws again', m.text().includes('Change 6'), m.text().slice(0, 200))
  m.unmount()
}

async function failedReviewWithoutBounce() {
  reset()
  const it = item(8, { stage: 'bounced', bounces: 0,
    stages: [station('gate', 'pass', 'Clean'), station('review', 'fail', '1 blocking'), station('owner', 'pending'), station('merge', 'refused', 'review found blocking problems')] })
  const line = Object.assign({ text: '', stale: false }, it)
  S.preview.read = p => ({ what: p.what, problem: null, allows: [], changes: [], number: 8, branch: 'feat/8', title: 'Change 8', verdict: 'CLEAN', reasons: [], waits: [], slug: 'acme/app', path: '/w/app', line })
  const m = mount(() => Promise.resolve(snap([it])))
  await sleep(80)
  m.buttons('Blocked')[0].click()
  await sleep(50)
  check('no bounce: the list says why', m.paneEl.querySelector('.fm-row').textContent.includes('Review failed') && !m.paneEl.querySelector('.fm-token'), m.text())
  m.paneEl.querySelector('.fm-row').click()
  await sleep(100)
  const text = m.text()
  check('no bounce: opened, as the change it is', text.includes('Change 8') && m.buttons('Back').length === 1, text.slice(0, 300))
  check('no bounce: no bounce wording', !/Bounced back|fixing|0\/3/.test(text), text.slice(0, 300))
  check('no bounce: token at Review', m.paneEl.querySelector('.fm-token').style.getPropertyValue('--fm-pos') === '2')
  check('no bounce: no dashed track', !m.paneEl.querySelector('.fm-seg[data-s=bounce]'))
  m.buttons('Back')[0].click()
  m.unmount()
  delete S.preview.read
  reset()
  const real = mount(() => Promise.resolve(snap([Object.assign({}, it, { bounces: 1 })])))
  await sleep(80)
  check('fold: as the person left it', real.buttons('Blocked')[0].getAttribute('aria-expanded') === 'false')
  real.buttons('Blocked')[0].click()
  await sleep(50)
  check('one bounce: still Bounced back', real.text().includes('Bounced back · 1/3'), real.text().slice(0, 300))
  real.unmount()
}

// A slow /foreman command: the strip of its own chat shows it from the start, no other chat's does, and its result is
// asked for in the chat it belongs to.
async function stripShowsTheChatsCommand() {
  reset()
  const run = { id: 'abcdef012345', command: '/foreman review 7', sessions: ['key', 'chat-1'], state: 'running', elapsed: 61, headline: '' }
  let commands = []
  const m = mount(() => Promise.resolve(Object.assign(snap([]), { commands })))
  const React = M.react
  const strip = m.env.contributions.find(c => c.area === 'composer.top')
  const strips = []
  const els = ['chat-1', 'chat-2'].map(sessionId => {
    const el = w.document.createElement('div')
    w.document.body.append(el)
    const root = createRoot(el, { onUncaughtError: e => uncaught.push(String(e && e.message)) })
    strips.push(root)
    root.render(React.createElement(S.ComposerSession.Provider, { value: { sessionId, storedSessionId: null } }, strip.render()))
    return el
  })
  await sleep(80)
  check('strip: nothing to show, nothing drawn', els.every(el => el.textContent === ''))
  commands = [run]
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  check('strip: running with its time', /\/foreman review 7working…1:0[1-3]/.test(els[0].textContent), els[0].textContent)
  check('strip: only in its own chat', els[1].textContent === '', els[1].textContent)
  check('strip: the pane shows it too', m.text().includes('/foreman review 7'), m.text().slice(0, 200))
  commands = [Object.assign({}, run, { state: 'done', elapsed: 75, headline: 'Foreman review: NOTES <b>' })]
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  check('strip: the result', els[0].textContent.includes('finished1:15Foreman review: NOTES <b>'), els[0].textContent)
  check('strip: the chip counts it', m.chipEl.textContent.includes('1 to read'), m.chipEl.textContent)
  let sent = null
  host.composer.submit = (sessionId, text) => { sent = [sessionId, text]; return true }
  els[0].querySelector('button').click()
  await sleep(30)
  check('strip: asks in its own chat', JSON.stringify(sent) === '["chat-1","/foreman result abcdef012345"]', JSON.stringify(sent))
  commands = [Object.assign({}, commands[0], { output: 'line one\n  <i>two</i>', cut: true })]
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  m.buttons('Show')[0].click()
  await sleep(50)
  check('pane: the whole result, as text', m.text().includes('line one\n  <i>two</i>') && m.text().includes('Cut here'), m.text().slice(0, 300))
  check('pane: opened there, it leaves the strip', els[0].textContent === '', els[0].textContent)
  check('pane: and stays in the pane', m.text().includes('/foreman review 7') && !m.chipEl.textContent.includes('to read'), m.chipEl.textContent)
  check('pane: what was read is remembered', JSON.stringify(m.env.ctx.storage.get('seen', [])) === '["abcdef012345"]')
  commands = [{ id: '"><script>', command: '/x', state: 'running' }, null, { id: run.id, state: 'done' }]
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  check('strip: a malformed record draws nothing', els[0].textContent === '', els[0].textContent)
  strips.forEach(root => root.unmount())
  m.unmount()
  const SDK = M['@hermes/plugin-sdk']
  const hook = SDK.useComposerSession
  delete SDK.useComposerSession
  const older = mount(() => Promise.resolve(Object.assign(snap([item(6, PASSED)]), { commands })))
  await sleep(80)
  check('strip: an older desktop keeps the pane, without the strip', older.text().includes('Change 6') &&
    !older.env.contributions.some(c => c.area === 'composer.top'), older.text().slice(0, 200))
  older.unmount()
  SDK.useComposerSession = hook
}

// A command that cannot tell its repository: a button per repository, answered in the chat that asked.
async function asksWhichRepository() {
  reset()
  const ask = { id: 'abcdef012399', command: '/foreman review', sessions: ['key', 'chat-1'], state: 'choose', elapsed: 0, headline: '',
    read: false, options: ['/w/cart', '/w/a/app', 'C:\\w\\b\\app', '<img src=x>'] }
  const m = mount(() => Promise.resolve(Object.assign(snap([]), { commands: [ask] })))
  await sleep(80)
  check('ask: the question', m.text().includes('Which repository is /foreman review for?'), m.text().slice(0, 300))
  const labels = [...m.paneEl.querySelectorAll('.fm-choose-options button')].map(b => b.textContent)
  check('ask: names, and whole paths where two share one', JSON.stringify(labels) === JSON.stringify(['cart', '/w/a/app', 'C:\\w\\b\\app', '<img src=x>']), JSON.stringify(labels))
  check('ask: the chip says so', m.chipEl.textContent.includes('1 needs an answer') && !m.chipEl.textContent.includes('to read'), m.chipEl.textContent)
  m.paneEl.querySelectorAll('.fm-choose-options button')[2].click()
  await sleep(30)
  const did = JSON.parse(kinds('did')[0] || '{}')
  check('ask: answered by number, for the question and its own chat', did.action === 'choose' && did.option === 3 && did.id === 'abcdef012399' &&
    did.session_id === 'chat-1', JSON.stringify(did))
  m.unmount()
}

// The second step of a merge: the exact commit, what to know before deciding, and an answer to that card only.
async function confirmsAMerge() {
  reset()
  const card = { number: 7, repo: 'acme/app', title: 'Fix <b>it</b>', head: 'c'.repeat(40), base: 'main', method: 'squash', ci: 'CI failing (1 of 2)',
    closes: ['#3'], notes: ['LOW a.py:1 — Unused'], unreviewed: '' }
  const run = { id: 'abcdef012377', command: '/foreman merge 7', sessions: ['key', 'chat-1'], state: 'confirm', elapsed: 40, headline: '', read: false, card }
  let commands = [run]
  const m = mount(() => Promise.resolve(Object.assign(snap([]), { commands })))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(80) }
  await sleep(80)
  check('confirm: what will be merged', m.text().includes('acme/app#7Your callFix <b>it</b>Exactly commit ccccccc into main · squash · closes #3 · deletes its branch on GitHub (a fork\'s stays)'), m.text().slice(0, 400))
  check('confirm: what to know first', m.text().includes('CI failing (1 of 2)') && m.text().includes('LOW a.py:1 — Unused'))
  check('confirm: the chip', m.chipEl.textContent.includes('1 needs an answer'), m.chipEl.textContent)
  m.buttons('Confirm merge #7')[0].click()
  m.buttons('Confirm merge #7')[0].click()
  await sleep(30)
  m.buttons('Cancel')[0].click()
  await sleep(30)
  const did = kinds('did').map(t => JSON.parse(t)).map(d => [d.session_id, d.action, d.number, d.id])
  check('confirm: one answer per click, by its id', JSON.stringify(did) === JSON.stringify([['chat-1', 'confirm', 7, 'abcdef012377'], ['chat-1', 'cancel', 7, 'abcdef012377']]), JSON.stringify(did))
  commands = [run, Object.assign({}, run, { id: 'abcdef012378' })]
  await again()
  check('confirm: two of them, said as two', m.chipEl.textContent.includes('2 need an answer'), m.chipEl.textContent)
  commands = [Object.assign({}, run, { card: Object.assign({}, card, { unreviewed: 'no model' }) })]
  await again()
  check('confirm: without a review it says so on the button', m.buttons('Merge without review').length === 1 && m.text().includes('could not run (no model)'), m.text().slice(0, 400))
  for (const bad of [{ head: 'c'.repeat(7) }, { number: '7 --yes' }, { number: 0 }]) {
    commands = [Object.assign({}, run, { card: Object.assign({}, card, bad) })]
    await again()
    check('confirm: nothing to press on a card that does not say what it merges', m.buttons('Confirm').length === 0, JSON.stringify(bad))
  }
  m.unmount()
}

// What the card says of the stored review, the answers it has for each case, and a review's result that goes on from there.
async function goesOnWithoutTheReviewer() {
  reset()
  await sleep(1600) // past the repeat window
  const head = 'c'.repeat(40)
  const base = { number: 7, repo: 'acme/app', title: 'T', head, base: 'main', method: 'squash', ci: 'CI passing', closes: [], notes: ['only an older Desktop reads this'], unreviewed: '' }
  const of = review => ({ id: 'abcdef012371', command: '/foreman merge 7', sessions: ['key', 'chat-1'], state: 'confirm', elapsed: 4, headline: '', read: false,
    card: Object.assign({}, base, { review: Object.assign({ line: 'No second model has reviewed this change.', notes: [], findings: [], can: true, first: false }, review) }) })
  let commands = [of({ state: 'none' })]
  const m = mount(() => Promise.resolve(Object.assign(snap([]), { commands })))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(80) }
  const words = () => [...m.paneEl.querySelectorAll('.fm-confirm .fm-actions button')].map(b => b.textContent)
  const last = () => JSON.parse(kinds('did').slice(-1)[0] || '{}')
  await sleep(80)
  check('card: with no review, the usual answers and a review apart', JSON.stringify(words()) === JSON.stringify(['Confirm merge #7', 'Review first', 'Cancel']) &&
    m.text().includes('No second model has reviewed this change.') && !m.text().includes('only an older'), m.text())
  commands = [of({ state: 'none', first: true })]
  await again()
  check('card: where reviews are wanted, the review is the suggestion', JSON.stringify(words()) === JSON.stringify(['Review first', 'Merge without review', 'Cancel']), words().join())
  m.buttons('Review first')[0].click()
  await sleep(30)
  check('card: review first, of this card', last().action === 'review_first' && last().id === 'abcdef012371' && last().number === 7, JSON.stringify(last()))
  commands = [of({ state: 'passed', line: 'Second-model review of this commit: PASS.', can: false })]
  await again()
  check('card: a review that passed is said, and offers no other', JSON.stringify(words()) === JSON.stringify(['Confirm merge #7', 'Cancel']) && m.text().includes('PASS'), m.text())
  const finding = { severity: 'BLOCKING', file: 'a.py', line: 2, title: 'Loosened', why: 'it asserts <b>less</b>', quote: 'assert x', fix: 'put it back' }
  commands = [of({ state: 'unread', line: 'Foreman could not read whether', can: false })]
  await again()
  check('card: not known is not none', JSON.stringify(words()) === JSON.stringify(['Merge without review', 'Cancel']) && m.text().includes('could not read whether'), words().join())
  commands = [of({ state: 'blocked', line: 'L', can: false, findings: [finding], all: false })]
  await again()
  check('card: what it cannot show whole it does not offer to merge over', JSON.stringify(words()) === JSON.stringify(['Send back', 'Cancel']) && m.text().includes('/foreman review 7'), m.text())
  commands = [of({ state: 'blocked', line: 'The second-model review blocks this change', can: false, findings: [finding], all: true })]
  await again()
  check('card: a block shows what was found', ['a.py:2', 'Loosened', 'it asserts <b>less</b>', 'assert x', 'put it back'].every(t => m.text().includes(t)), m.text())
  check('card: and its answers', JSON.stringify(words()) === JSON.stringify(['Send back', 'Merge anyway', 'Cancel']), words().join())
  m.buttons('Merge anyway')[0].click()
  m.buttons('Merge anyway')[0].click()
  await sleep(30)
  check('card: merge anyway is its own answer, once', last().action === 'anyway' && last().id === 'abcdef012371' && kinds('did').filter(t => t.includes('"anyway"')).length === 1, kinds('did').join())
  S.preview.read = p => (p.what === 'rejection' ? { what: p.what, problem: null, head, digest: 'd'.repeat(64), before: 'THE COMMENT', after: '', note_heading: '' }
    : { what: p.what, problem: null, allows: [], changes: [], number: 7, branch: 'b', title: 'T', verdict: 'CLEAN', head, reasons: [], waits: [], slug: 'acme/app', path: '/w/app' })
  m.buttons('Send back')[0].click()
  await sleep(150)
  check('card: send back shows the comment, and posts nothing by itself', m.text().includes('THE COMMENT') && !kinds('did').some(t => t.includes('"reject"')), m.text())
  m.buttons('‹ Back')[0].click()
  await sleep(50)
  const then = { number: 7, repo: 'acme/app', path: '/w/app', head, blocked: false }
  commands = [{ id: 'abcdef012372', command: '/foreman review 7', sessions: ['key', 'chat-1'], state: 'done', elapsed: 60, headline: 'Foreman review: PASS', output: 'Foreman review: PASS', read: false, then }]
  await again()
  const go = () => [...m.paneEl.querySelectorAll('[aria-label="Go on with pull request 7"] button')]
  check('result: goes on without typing', JSON.stringify(go().map(b => b.textContent)) === JSON.stringify(['Merge #7', 'Send back']), m.text())
  go()[0].click()
  await sleep(30)
  check('result: its merge is the ordinary one', last().action === 'merge' && last().number === 7 && last().repo === '/w/app', JSON.stringify(last()))
  delete S.preview.read
  m.unmount()
}

// What a click tells the person: a refusal is said, no answer is never "nothing happened", and a result opens by itself.
async function sayHowAnActionWent() {
  reset()
  await sleep(1600) // past the repeat window
  const store = Object.assign({}, TWO, { commands: [] })
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(store))))
  await sleep(80)
  S.preview.act = () => ({ refused: 'Foreman: <b>no</b>' })
  m.buttons('Merge #')[0].click()
  await sleep(30)
  check('act: a refusal is said', toasts().includes('Foreman: <b>no</b>'), toasts())
  S.preview.act = () => Promise.reject(new Error('timeout'))
  m.buttons('Merge #')[1].click()
  await sleep(30)
  check('act: no answer is not "nothing happened"', toasts().includes('Look at Foreman’s pane before you try again'), toasts())
  check('act: and it is not sent another way', kinds('sent').length === 0 && kinds('clipboard').length === 0)
  await sleep(1600)
  S.preview.act = () => Promise.reject(Object.assign(new Error('permission_denied'), { code: 4003, data: { reason: 'permission_denied' } }))
  m.buttons('Merge #')[1].click()
  await sleep(30)
  check('act: a refusal of Hermes did not start', toasts().includes('so it did not start'), toasts())
  S.preview.act = () => Promise.reject(Object.assign(new Error('Method not found'), { code: -32601 }))
  m.buttons('Merge #')[0].click()
  await sleep(30)
  check('act: a Hermes without the method gets the command', kinds('sent').join() === '/foreman merge 6 --repo acme/app' ||
    kinds('sent').join() === '/foreman merge 7 --repo acme/app', kinds('sent').join())
  await sleep(1600)
  S.preview.act = () => ({ id: 'abcdef0123aa' })
  m.buttons('Merge #')[0].click()
  await sleep(30)
  store.commands = [{ id: 'abcdef0123aa', command: '/foreman verdict 6', sessions: ['key', 'chat-1'], state: 'done', elapsed: 2, headline: 'CLEAN', output: 'CLEAN: nothing found', read: false },
    { id: 'abcdef0123bb', command: '/foreman verdict 7', sessions: ['key', 'chat-1'], state: 'done', elapsed: 2, headline: 'x', output: 'typed elsewhere', read: false }]
  m.env.emit('plugin.foreman.pipeline.updated')
  await sleep(80)
  check('act: its result opens by itself, another one does not', m.text().includes('CLEAN: nothing found') && !m.text().includes('typed elsewhere'), m.text().slice(0, 400))
  delete S.preview.act
  m.unmount()
}

// Which repository Foreman acts on in this chat: its changes first, another one's below, and a way back when they differ.
async function saysWhereForemanActs() {
  reset()
  const app = { path: '/w/app', name: 'app', repository: '/w/app' }
  const on = (name, extra) => Object.assign({ here: app, target: { path: `/w/${name}`, name, branch: 'feat/x', why: 'this session', pinned: name !== 'app' },
    differs: name !== 'app', ids: ['acme/app#pr:6'], allow: 2 }, extra)
  let answer = on('app')
  const asked = []
  S.preview.where = (method, params) => { asked.push([method, params.session_id, params.cwd]); if (!answer) throw new Error('gone'); return answer }
  const m = mount(() => Promise.resolve(TWO))
  const stripEl = w.document.createElement('div')
  w.document.body.append(stripEl)
  createRoot(stripEl, { onUncaughtError: e => uncaught.push(String(e && e.message)) }).render(m.env.contributions.find(c => c.area === 'composer.top').render())
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(100) }
  await sleep(120)
  check('where: asked once for the strip and the pane', asked.length === 1, String(asked.length))
  check('where: asked for this chat and its folder', JSON.stringify(asked[0]) === '["plugin.foreman.where","chat-1","/home/dev/app"]', JSON.stringify(asked[0]))
  check('where: the strip', stripEl.textContent.includes('Foreman → appfeat/x1 waits for you here2 need your OK'), stripEl.textContent)
  check('where: what waits, of every repository, and no box to say what the strip says', m.text().includes('Change 6') && m.text().includes('Change 7') && !m.text().includes('This chat'), m.text().slice(0, 300))
  const view = name => [...m.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith(name)).click()
  view('Repository')
  await sleep(100)
  check('where: the box, with the repository', m.text().includes('This chat/w/appForeman acts on app · feat/x'), m.text().slice(0, 300))
  view('For you')
  answer = on('billing')
  await again()
  check('where: the pane says it too', m.text().includes('This chat is in app, and Foreman acts on billing'), m.text().slice(0, 300))
  check('where: says they differ', stripEl.textContent.includes('This chat is in app, and Foreman acts on billing'), stripEl.textContent)
  ;[...stripEl.querySelectorAll('button')].find(b => b.textContent === 'Point to app').click()
  await sleep(30)
  const did = JSON.parse(kinds('did')[0] || '{}')
  check('where: points back in its own chat', did.action === 'point' && did.session_id === 'chat-1' && did.root === '/w/app', JSON.stringify(did))
  ;[...stripEl.querySelectorAll('button')].find(b => b.textContent === 'Stay').click()
  await sleep(50)
  check('where: stays when told', stripEl.textContent.includes('Foreman → billing') && !stripEl.textContent.includes('This chat is in'), stripEl.textContent)
  answer = on('app', { here: { path: '/w/"x', name: 'x', repository: '/w/"x' }, differs: true })
  await again()
  check('where: no button for a path that cannot be typed', !stripEl.textContent.includes('Point to'), stripEl.textContent)
  answer = on('app', { target: null, differs: false, ids: [] })
  await again()
  check('where: none', m.text().includes('No repository here') && m.text().includes('Change 7') && stripEl.textContent === '', stripEl.textContent)
  answer = on('app')
  await again()
  check('where: back', stripEl.textContent.includes('Foreman → app'), stripEl.textContent)
  answer = null
  await again()
  check('where: a failed call leaves no old answer', stripEl.textContent === '' && !m.text().includes('This chat'), stripEl.textContent)
  // A tile of a messaging chat, for which Hermes gives no folder: nothing is asked and nothing is said.
  answer = on('app')
  S.preview.info = params => (params.session_id === 'telegram-1' ? {} : { cwd: '/w/of/' + params.session_id })
  const tiles = ['telegram-1', 'tile-2'].map(sessionId => {
    const el = w.document.createElement('div')
    w.document.body.append(el)
    createRoot(el, { onUncaughtError: e => uncaught.push(String(e && e.message)) }).render(M.react.createElement(S.ComposerSession.Provider,
      { value: { sessionId, storedSessionId: null } }, m.env.contributions.find(c => c.area === 'composer.top').render()))
    return el
  })
  await sleep(120)
  check('where: a chat without a folder is not told one', tiles[0].textContent === '' && !asked.some(a => a[1] === 'telegram-1'), tiles[0].textContent)
  check('where: a tile is asked with its own folder', asked.some(a => a[1] === 'tile-2' && a[2] === '/w/of/tile-2') && tiles[1].textContent.includes('Foreman → app'), JSON.stringify(asked.slice(-2)))
  const infos = []
  const info = S.preview.info
  S.preview.info = params => { infos.push(params.session_id); return info(params) }
  await again()
  check('where: the folder is not asked for every answer, nor again where there is none', infos.length === 0, infos.join())
  m.env.emit('session.info', { cwd: '/w/moved' }, 'tile-2')
  m.env.emit('session.info', { queued: 1 }, 'tile-2')
  await sleep(100)
  check('where: a chat that moved is asked again, where it is now', asked.some(a => a[1] === 'tile-2' && a[2] === '/w/moved'), JSON.stringify(asked.slice(-2)))
  delete S.preview.info
  delete S.preview.where
  m.unmount()
}

// The three views, the repository's menu and one change, on what `plugin.foreman.read` answers.
async function readsAndWalks() {
  reset()
  await sleep(1600) // past the repeat window
  const here = { path: '/w/app', name: 'app', repository: '/w/app' }
  let target = { path: '/w/app', name: 'app', branch: 'feat/x', why: 'this session', pinned: false }
  let ids = []
  S.preview.where = () => ({ here, target, differs: false, ids, allow: 0 })
  const evil = '<img src=x onerror=boom>'
  const change = { what: 'change', problem: null, age: 0, number: 7, branch: 'feat/7', title: evil, url: 'https://github.com/acme/app/pull/7', base: 'main', head: 'a'.repeat(40), state: 'OPEN',
    draft: false, mergeable: 'MERGEABLE', ci: 'CI passing', closes: ['#3'], verdict: 'CLEAN', reasons: [], more: 0, waits: [], slug: 'acme/app', path: '/w/app', read_at: new Date().toISOString(),
    review: { verdict: 'PASS WITH NOTES', model: 'acme / big', same_model: false, at: new Date().toISOString(), stale: false, error: null, more: 0, findings: [{ severity: 'LOW', file: 'a.py', line: 2, title: 'Unused', why: 'w', fix: 'f' }] },
    line: { stage: 'ready', text: '', stale: false, bounces: 0, max_bounces: 3, stages: [station('gate', 'pass'), station('review', 'pass')], events: [{ at: new Date().toISOString(), text: 'Review passed' }] } }
  const answers = {
    waiting: { what: 'waiting', problem: null, changes: [], more: 0, allows: [{ id: 'bf281514', rule: 'test-skipped', label: 'test skipped', file: 'tests/t.py', line: 2, message: 'm', marked_line: '@skip ' + evil, covers: 'It covers that line only.', repository: 'app', path: '/w/app', current: true },
      { id: 'x; rm', rule: 'r', label: 'odd id', file: 'b', line: null, covers: '', repository: 'app', path: '/w/app' }] },
    repositories: { what: 'repositories', problem: null, repositories: [{ path: '/w/app', name: 'app', why: 'w', current: true, waiting: 0 }, { path: '/w/shop', name: 'shop', why: 'w', current: false, waiting: 2 }] },
    repository: { what: 'repository', problem: null, name: 'app', slug: 'acme/app', path: '/w/app', github: null, read_at: new Date().toISOString(),
      branch: { name: 'feat/x', base: 'origin/main', commits: 2, uncommitted: 1, verdict: 'BLOCKED', more: 0, problem: null, reasons: [{ rule: 'test-deleted', label: 'test file deleted', file: 'tests/a.py', line: null, message: 'gone ' + evil, fix: 'Restore it', marked: false, id: null }] },
      prs: [{ number: 7, title: evil, branch: 'feat/7', url: null, draft: false, mergeable: 'MERGEABLE', ci: 'CI passing', closes: ['#3'], line: { stage: 'ready', text: '', stale: false } },
        { number: 9, title: 'Never seen', branch: 'b', url: null, draft: false, mergeable: 'UNKNOWN', ci: 'no CI checks', closes: [], line: null }],
      issues: [{ number: 12, title: 'An issue', url: 'https://github.com/acme/app/issues/12' }] },
    change
  }
  const asked = []
  let slow = {}
  S.preview.read = p => { asked.push(p); return slow[p.what] || answers[p.what] }
  let commands = []
  const m = mount(() => Promise.resolve(Object.assign(snap([item(6, { stage: 'ready', stages: [station('gate', 'pass'), station('review', 'pass')] })]), { commands })))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(100) }
  const tab = async name => { [...m.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith(name)).click(); await sleep(100) }
  await sleep(150)
  check('views: an allow with its line, as text', m.text().includes('Asks for your OK') && m.text().includes('@skip ' + evil) && m.text().includes('Your OK lasts 24 hours. It covers that line only.'), m.text().slice(0, 500))
  check('views: no button for an id that is not one', m.buttons('Allow for').length === 1 && m.buttons('Do not allow').length === 1, String(m.buttons('Allow for').length))
  m.buttons('Allow for')[0].click()
  m.buttons('Do not allow')[0].click()
  await sleep(50)
  const said = kinds('did').map(JSON.parse)
  check('views: yes and no name the finding and its repository', said.length === 2 && said[0].action === 'allow' && said[1].action === 'deny' &&
    said.every(p => p.id === 'bf281514' && p.path === '/w/app'), JSON.stringify(said))
  S.preview.chat.set([])
  // A rejection: its card opens the form, which shows the comment and is held to its commit.
  const rejection = { what: 'rejection', problem: null, age: 0, number: 6, title: 't', url: null, digest: '1'.repeat(64), head: 'a'.repeat(40),state: 'OPEN', verdict: 'CLEAN', needs_note: true,
    before: '### Changes requested ' + evil, note_heading: '\n\n#### Note\n\n', after: '\n\nPosted with Foreman', slug: 'acme/app', path: '/w/app', read_at: new Date().toISOString() }
  answers.rejection = rejection
  answers.change = Object.assign({}, change, { number: 6 })
  const type = async text => {
    const box = m.paneEl.querySelector('textarea')
    Object.getOwnPropertyDescriptor(w.HTMLTextAreaElement.prototype, 'value').set.call(box, text)
    box.dispatchEvent(new w.Event('input', { bubbles: true }))
    await sleep(30)
  }
  const rejected = () => kinds('did').map(JSON.parse).filter(p => p.action === 'reject')
  ids = ['acme/app#pr:6']
  await again()
  m.buttons('Reject…')[0].click()
  await sleep(150)
  check('reject: asks for what it would post, now', asked.some(p => p.what === 'rejection' && p.number === 6 && p.fresh === true), JSON.stringify(asked))
  check('reject: the comment as text, and where the person types', m.text().includes('### Changes requested ' + evil) && m.paneEl.querySelectorAll('img').length === 0 && w.document.activeElement === m.paneEl.querySelector('textarea'), m.text())
  check('reject: no word of an earlier one', !m.text().includes('already posted a rejection'))
  check('reject: a note is needed', m.buttons('Post the comment')[0].disabled === true && m.text().includes('Say why you reject it'), m.text())
  await type('one\n--close @x')
  check('reject: the note is in the comment shown', m.paneEl.querySelector('pre[aria-label="The comment"]').textContent.endsWith('#### Note\n\none\n--close @x\n\nPosted with Foreman'), m.text())
  for (const other of [{ digest: '2'.repeat(64) }, { digest: '2'.repeat(64), head: 'b'.repeat(40) }]) {
    m.buttons('I have read it').forEach(b => b.click())
    answers.rejection = Object.assign({}, rejection, other)
    await again()
    check('reject: another comment has to be read first', m.text().includes('The comment changed while you were here') && m.buttons('Post the comment')[0].disabled === true, m.text())
  }
  m.buttons('I have read it')[0].click()
  await sleep(30)
  m.paneEl.querySelector('input[type=checkbox]').click()
  await sleep(30)
  S.preview.act = () => ({ refused: 'Foreman is off.' })
  m.buttons('Post and close')[0].click()
  await sleep(50)
  check('reject: one that did not start keeps the form and the note', toasts().includes('Foreman is off.') && m.paneEl.querySelector('textarea').value === 'one\n--close @x', toasts())
  await sleep(1600)
  S.preview.act = () => { throw Object.assign(new Error('no method'), { code: -32601 }) }
  m.buttons('Post and close')[0].click()
  await sleep(50)
  check('reject: never the command in place of what the form shows', kinds('sent').length === 0 && kinds('draft').length === 0 && toasts().includes('did not start') && m.paneEl.querySelector('textarea'), JSON.stringify(S.preview.chat.get()))
  await sleep(1600)
  let answer
  S.preview.act = () => new Promise(resolve => { answer = resolve })
  m.buttons('Post and close')[0].click()
  await sleep(50)
  m.buttons('Back')[0].click()
  await sleep(50)
  answer({ id: 'abcdefabcdef' })
  await sleep(50)
  check('reject: a late answer does not bring the person back', m.buttons('Back').length === 0, m.text())
  delete S.preview.act
  m.buttons('Reject…')[0].click()
  await sleep(1600)
  m.paneEl.querySelector('input[type=checkbox]').click()
  await sleep(30)
  m.buttons('Post and close')[0].click()
  await sleep(50)
  const sent = rejected().slice(-1)[0] || {}
  check('reject: posts what was shown', sent.number === 6 && sent.repo === 'acme/app' && sent.note === 'one\n--close @x' && sent.close === true && sent.head === 'b'.repeat(40) && sent.digest === '2'.repeat(64),JSON.stringify(sent))
  check('reject: the form closes', !m.paneEl.querySelector('textarea') && m.buttons('Reject…').length === 1, m.text())
  for (const [stale, said] of [[false, true], [true, false], [null, false]]) {
    answers.change = Object.assign({}, change, { number: 6, line: Object.assign({}, change.line, { stage: 'rejected', stale }) })
    await again()
    m.buttons('Reject…')[0].click()
    await sleep(100)
    check(`reject: says that this commit was rejected already (stale ${stale})`, m.text().includes('already posted a rejection') === said, m.text())
    m.buttons('Cancel')[0].click()
    await sleep(30)
  }
  S.preview.read = p => { if (p.what === 'rejection') throw new Error('gone'); asked.push(p); return slow[p.what] || answers[p.what] }
  answers.change = Object.assign({}, change, { number: 8 })
  await again()
  m.buttons('Reject…')[0].click()
  await sleep(150)
  m.buttons('Type it in the chat')[0].click()
  await sleep(30)
  check('reject: without the comment, the command is left to type', kinds('draft').join() === '/foreman reject 8 --repo acme/app', JSON.stringify(S.preview.chat.get()))
  S.preview.read = p => { asked.push(p); return slow[p.what] || answers[p.what] }
  answers.change = Object.assign({}, change, { verdict: 'NEEDS YOUR OK', reasons: [{ rule: 'test-skipped', label: 'test skipped', file: 'tests/t.py', line: 2, message: 'm', fix: '', marked: true, id: 'bf281514:d8233e', covers: 'It covers that line only.' }] })
  await again()
  check('change: a marked reason is decided there', m.buttons('Do not allow').length === 1 && m.text().includes('It covers that line only.'), m.text())
  m.buttons('Do not allow')[0].click()
  await sleep(30)
  const no = JSON.parse(kinds('did').slice(-1)[0])
  check('change: by the id that names its repository', no.action === 'deny' && no.id === 'bf281514:d8233e' && no.path === '/w/app', JSON.stringify(no))
  const marked = id => ({ rule: 'test-skipped', label: 'test skipped', file: id + '.py', line: 2, message: 'm', fix: '', marked: true, id, covers: 'c' })
  answers.change = Object.assign({}, change, { verdict: 'NEEDS YOUR OK', reasons: [marked('aaaaaaaa'), marked('bbbbbbbb')] })
  await again()
  m.buttons('Allow for')[0].focus()
  answers.change = Object.assign({}, answers.change, { reasons: [marked('bbbbbbbb')] })
  await again()
  check('change: the focus does not pass to the next finding\'s button', m.buttons('Allow for').length === 1 && w.document.activeElement !== m.buttons('Allow for')[0])
  answers.change = Object.assign({}, change, { verdict: 'NEEDS YOUR OK', reasons: [Object.assign(marked('x'), { id: null })] })
  await again()
  m.buttons('Decide…')[0].click()
  await sleep(30)
  const checks = JSON.parse(kinds('did').slice(-1)[0])
  check('change: one that nobody recorded is checked first', checks.action === 'verdict' && checks.number === 7 && m.buttons('Allow for').length === 0, JSON.stringify(checks))
  answers.change = change
  ids = []
  S.preview.chat.set([])
  m.buttons('Back')[0].click()
  await sleep(30)
  await tab('Repository')
  check('repository: the branch and why', m.text().includes('feat/xBlocked2 commits over origin/main · 1 uncommitted file') && m.text().includes('Gone ' + evil) && m.text().includes('Fix: Restore it'), m.text().slice(0, 600))
  check('repository: the lists', m.text().includes('Pull requests · 2') && m.text().includes('Ready for you') && m.text().includes('Not checked yet') && m.text().includes('#12An issue'), m.text())
  slow = { repository: { pending: true } }
  m.buttons('Refresh')[0].focus()
  m.buttons('Refresh')[0].click()
  await sleep(100)
  const refresh = m.buttons('Refresh')[0]
  check('refresh: while it reads it only looks off, and keeps the focus', m.text().includes('Reading again') && !refresh.disabled && refresh.getAttribute('aria-disabled') === 'true' &&
    refresh.classList.contains('fm-run-show') && refresh.classList.contains('fm-held') && w.document.activeElement === refresh, refresh.outerHTML)
  const freshAsks = () => asked.filter(p => p.what === 'repository' && p.fresh === true).length
  const askedOnce = freshAsks()
  refresh.click()
  await sleep(50)
  check('refresh: and a press meanwhile asks nothing more', askedOnce === 1 && freshAsks() === 1, String(freshAsks()))
  slow = {}
  await again()
  check('refresh: then it can be pressed', !m.buttons('Refresh')[0].hasAttribute('aria-disabled'), m.buttons('Refresh')[0].outerHTML)
  slow = { change: { pending: true } }
  m.buttons('Never seen')[0].click()
  await sleep(100)
  check('change: says that it reads', m.text().includes('Reading #9'), m.text())
  const last = asked[asked.length - 1]
  check('change: asked by number and repository', last.what === 'change' && last.number === 9 && last.repo === '/w/app' && last.session_id === 'chat-1' && last.cwd === '/home/dev/app', JSON.stringify(last))
  check('change: nothing to press before it is known', m.buttons('Merge').length === 0)
  m.buttons('Back')[0].click()
  await sleep(50)
  slow = {}
  m.buttons(evil)[0].click()
  await sleep(100)
  check('change: open, as text', m.text().includes(evil) && m.text().includes('PASS WITH NOTES') && m.text().includes('a.py:2') && m.paneEl.querySelectorAll('img').length === 0, m.text())
  m.buttons('Merge #7')[0].click()
  await sleep(30)
  const did = JSON.parse(kinds('did')[0] || '{}')
  check('change: merge is the same action, in the folder that is open', did.action === 'merge' && did.number === 7 && did.repo === '/w/app', JSON.stringify(did))
  for (const [name, no] of [['blocked', { verdict: 'BLOCKED' }], ['a draft', { draft: true }], ['conflicts', { mergeable: 'CONFLICTING' }], ['merged', { state: 'MERGED' }],
    ['not pushed', { waits: [{ kind: 'unpushed', text: 'x' }] }], ['no verdict', { verdict: null, problem: 'gh did not answer' }]]) {
    answers.change = Object.assign({}, change, no)
    await again()
    check(`change: no merge when ${name}`, m.buttons('Merge #7').length === 0, m.text())
  }
  const lastDid = () => JSON.parse(kinds('did').slice(-1)[0] || '{}')
  answers.change = Object.assign({}, change, { waits: [{ kind: 'review', text: 'the review found' }] })
  await again()
  check('change: a review that blocks is said, and its merge asks', m.buttons('Merge #7').length === 1 && m.text().includes('The review found'), m.text())
  answers.change = Object.assign({}, change, { waits: [{ kind: 'unpushed', text: 'x' }], review: null })
  await again()
  m.buttons('Review')[0].click()
  await sleep(30)
  check('change: what is reviewed is what is shown, not the pull request without it', lastDid().branch === 'feat/7' && !('number' in lastDid()), JSON.stringify(lastDid()))
  answers.change = Object.assign({}, change, { branch: 'feat/x', waits: [{ kind: 'unpushed', text: 'x' }], review: null })
  await again()
  await sleep(1600)
  m.buttons('Review')[0].click()
  await sleep(30)
  check('change: the chat\'s own branch is reviewed with what is uncommitted', lastDid().action === 'review' && !('branch' in lastDid()) && !('number' in lastDid()), JSON.stringify(lastDid()))
  answers.change = Object.assign({}, change, { state: 'CLOSED' })
  await again()
  check('change: nothing to do with a closed one', m.buttons('Review').length === 0 && m.buttons('Reject').length === 0, m.text())
  answers.change = Object.assign({}, change, { number: null, path: '/w/clone2' })
  await again()
  check('change: a branch of another clone is not this chat\'s to act on', m.buttons('Review').length === 0 && m.buttons('Merge').length === 0, m.text())
  answers.change = Object.assign({}, change, { review: Object.assign({}, change.review, { stale: null }) })
  await again()
  check('change: not known is not earlier', m.text().includes('Not known if current') && !m.text().includes('Of an earlier version'), m.text())
  const card = { number: 7, repo: 'acme/app', title: 'x', head: 'c'.repeat(40), base: 'main', method: 'squash', ci: 'CI passing', closes: [], notes: [], unreviewed: '' }
  commands = [{ id: 'abcdef012388', command: '/foreman merge 7', sessions: ['key', 'chat-1'], state: 'confirm', elapsed: 4, headline: '', read: false, card }]
  await again()
  check('change: the card to confirm is where it was asked for', m.buttons('Confirm merge #7').length === 1 && m.text().includes('PASS WITH NOTES') === false && m.text().includes('Before it can merge') === false, m.text())
  commands = []
  await again()
  S.preview.paneVisible.set(false)
  asked.length = 0
  await again()
  check('hidden: a pane nobody sees asks nothing', asked.length === 0, JSON.stringify(asked))
  S.preview.paneVisible.set(true)
  await sleep(100)
  check('hidden: it asks when it is back', asked.some(p => p.what === 'change'), JSON.stringify(asked))
  host.state.focusedSessionId.set('chat-2')
  await sleep(100)
  check('another chat: the change was the other one\'s', m.buttons('Back').length === 0, m.text().slice(0, 200))
  const box = w.document.createElement('textarea')
  w.document.body.append(box)
  box.focus()
  host.state.focusedSessionId.set('chat-1')
  await sleep(100)
  check('focus: never taken from where the person types', m.buttons('Back').length === 1 && w.document.activeElement === box, w.document.activeElement.outerHTML.slice(0, 80))
  box.remove()
  m.buttons('Back')[0].click()
  await sleep(50)
  m.buttons(evil)[0].click()
  await sleep(100)
  check('focus: goes to the way back', w.document.activeElement === m.buttons('Back')[0])
  m.buttons('Back')[0].click()
  await sleep(50)
  check('focus: and back to the view', w.document.activeElement.getAttribute('role') === 'tab', w.document.activeElement.outerHTML.slice(0, 80))
  answers.repository = Object.assign({}, answers.repository, { branch: Object.assign({}, answers.repository.branch, { commits: null }), prs: [
    { number: 1, title: 'a', ci: '', closes: [], mergeable: 'MERGEABLE', line: { stage: 'gate', stale: false, bounces: 0, max_bounces: 3, stages: [station('gate', 'fail')] } },
    { number: 2, title: 'b', ci: '', closes: [], mergeable: 'MERGEABLE', line: { stage: 'review', stale: false, bounces: 0, max_bounces: 3, stages: [station('gate', 'pass'), station('review', 'fail')] } },
    { number: 3, title: 'c', ci: '', closes: [], mergeable: 'MERGEABLE', line: { stage: 'bounced', stale: false, bounces: 2, max_bounces: 3, stages: [station('gate', 'pass')] } },
    { number: 4, title: 'd', ci: '', closes: [], mergeable: 'MERGEABLE', line: { stage: 'ready', stale: true, bounces: 0, max_bounces: 3, stages: [] } }] })
  await again()
  check('repository: each row says how it stands', ['#1aBlocked at the gate', '#2bReview failed', '#3cBounced back · 2/3', '#4dNew commits'].every(t => m.text().includes(t)), m.text())
  check('repository: commits that are not known are not said', !m.text().includes('No commits of its own'))
  answers.repository.prs = [{ number: 7, title: evil, ci: '', closes: [], mergeable: 'MERGEABLE', line: null }]
  await again()
  m.buttons(evil)[0].click()
  answers.change = Object.assign({}, change, { review: Object.assign({}, change.review, { stale: true }) })
  await again()
  check('change: a review of something else is not this one\'s', m.text().includes('Of an earlier version') && m.buttons('Review again').length === 0, m.text())
  S.preview.read = () => { throw new Error('gone') }
  await again()
  check('change: what was read stays, and says so', m.text().includes('Showing the last answer') && m.text().includes('Of an earlier version'), m.text().slice(-200))
  S.preview.read = p => { asked.push(p); return answers[p.what] }
  await tab('Repository')
  answers.repository.trials = false
  await again()
  const trials = () => m.paneEl.querySelector('input[role=switch]')
  check('trials: off, and what it means', trials() && !trials().checked && m.text().includes('This repository is for trials') && m.text().includes('The gate blocks as always'), m.text().slice(0, 400))
  trials().click()
  await sleep(50)
  check('trials: the repository of the view', JSON.stringify([lastDid().action, lastDid().on, lastDid().repo]) === '["trials",true,"/w/app"]', JSON.stringify(lastDid()))
  answers.repository.trials = true
  await again()
  check('trials: on', trials().checked)
  m.buttons('Another repository')[0].click()
  await sleep(100)
  check('menu: the known ones', m.text().includes('shop2 waiting/w/shop') && m.text().includes('appThis one'), m.text().slice(0, 600))
  m.buttons('/w/shop')[0].click()
  await sleep(50)
  const used = lastDid()
  check('menu: picks by its path', used.action === 'use' && used.path === '/w/shop', JSON.stringify(used))
  check('menu: closes, and the focus stays on it', m.buttons('/w/shop').length === 0 && w.document.activeElement === m.buttons('Another repository')[0])
  const pick = headline => [{ id: 'abcdefabcdef', command: '/foreman use /w/shop', sessions: ['key', 'chat-1'], state: 'done', elapsed: 0, headline, output: headline, read: false }]
  commands = pick('Foreman: /w/shop is not inside a git repository.')
  await again()
  check('menu: one that went wrong says so', m.text().includes('/w/shop is not inside a git repository'), m.text().slice(0, 500))
  commands = pick('Foreman: pinned /w/shop for this session.')
  await again()
  check('menu: one that went well is not news', !m.text().includes('Foreman: pinned') && !m.chipEl.textContent.includes('to read'), m.chipEl.textContent)
  // What is seen where it was pressed: said once, and not left in the way of the next thing.
  answers.waiting = Object.assign({}, answers.waiting)
  S.preview.act = () => ({ id: 'abcdefabc001' })
  await tab('For you')
  m.buttons('Do not allow')[0].click()
  await sleep(50)
  const decided = id => [{ id, command: '/foreman allow --deny bf281514', sessions: ['key', 'chat-1'], state: 'done', elapsed: 0, headline: 'Foreman: you did not allow bf281514 [test-skipped] tests/t.py:2.', output: 'x', read: false }]
  commands = decided('abcdefabc001')
  await again()
  await again()
  check('decided: said once, not kept as news', toasts().split('You did not allow').length === 2 && !m.text().includes('allow --deny') && !m.chipEl.textContent.includes('to read'), toasts() + m.text().slice(0, 300))
  S.preview.act = () => ({ id: 'abcdefabc003' })
  answers.repository.branch = Object.assign({}, answers.repository.branch, { verdict: 'NEEDS YOUR OK', reasons: [{ rule: 'test-skipped', label: 'x', file: 'q.py', line: 1, message: '', fix: '', marked: true, id: null }] })
  await tab('Repository')
  await again()
  m.buttons('Decide…')[0].click()
  await sleep(50)
  const check3 = state => [{ id: 'abcdefabc003', command: '/foreman verdict', sessions: ['key', 'chat-1'], state, elapsed: 1, headline: 'Foreman verdict for branch feat/x: NEEDS YOUR OK.', output: 'x', read: false }]
  commands = check3('running')
  await again()
  check('decide: that it works is seen', m.text().includes('/foreman verdict'), m.text().slice(0, 300))
  commands = check3('done')
  await again()
  await again()
  check('decide: and its result is not in the way', !m.text().includes('/foreman verdict'), m.text().slice(0, 300))
  await tab('For you')
  commands = decided('abcdefabc002') // typed in the chat, by whoever is in it
  await again()
  check('decided: one from elsewhere is news', m.chipEl.textContent.includes('to read'), m.chipEl.textContent)
  delete S.preview.act
  commands = []
  target = { path: '/w/shop', name: 'shop', branch: 'main', why: 'pinned', pinned: true }
  asked.length = 0
  await again()
  await tab('Repository')
  check('another repository is another question', asked.some(p => p.what === 'repository' && p.repo === '/w/shop') && !asked.some(p => p.repo === '/w/app'), JSON.stringify(asked))
  // Full width: the list and the change side by side, the same data, and it reads while the pane is hidden.
  target = { path: '/w/app', name: 'app', branch: 'feat/x', why: 'w', pinned: false }
  answers.change = change
  await again()
  m.buttons('Full width')[0].click()
  const wideEl = w.document.createElement('div')
  w.document.body.append(wideEl)
  const wideRoot = createRoot(wideEl)
  wideRoot.render(S.preview.wide.render())
  S.preview.wideVisible.set(true)
  S.preview.paneVisible.set(false)
  asked.length = 0
  await again()
  check('wide: reads while the pane is hidden', asked.some(p => p.what === 'repository'), JSON.stringify(asked))
  const wideButton = text => [...wideEl.querySelectorAll('button')].find(b => b.textContent.includes(text))
  check('wide: not offered inside itself', !wideButton('Full width'))
  const press = text => { wideButton(text).focus(); wideButton(text).click() } // a browser's click gives the focus; jsdom's does not
  press('#7')
  await sleep(150)
  check('wide: the list stays beside the change', wideEl.querySelector('.fm-side').textContent.includes('PASS WITH NOTES') && wideEl.querySelector('[role=tabpanel]').textContent.includes('Pull requests'), wideEl.textContent)
  check('wide: the focus stays in it', wideEl.contains(w.document.activeElement), w.document.activeElement.outerHTML.slice(0, 80))
  press('Reject…')
  await sleep(150)
  check('wide: the form takes the focus where it was asked for', wideEl.querySelector('textarea') === w.document.activeElement, w.document.activeElement.outerHTML.slice(0, 80))
  // Both on screen: the side pane gives way, so nothing is there twice, and comes back with one press.
  S.preview.paneVisible.set(true)
  await sleep(100)
  asked.length = 0
  await again()
  check('wide: each thing is asked once', asked.filter(p => p.what === 'change').length === 1 && asked.filter(p => p.what === 'repository').length === 1, JSON.stringify(asked))
  check('wide: the pane says where it is, and nothing else', m.text().includes('Foreman is open in the main area') && m.paneEl.querySelectorAll('button').length === 1, m.text())
  check('wide: and takes no focus', wideEl.querySelector('textarea') === w.document.activeElement)
  wideEl.querySelector('.fm-side input[type=checkbox]').click()
  await sleep(30)
  const revealed = () => kinds('action').filter(t => t.startsWith('revealPane')).length
  const before = revealed()
  S.preview.paneVisible.set(false)
  m.chipEl.querySelector('button').click()
  check('wide: the chip opens no pane that would only say where it is', revealed() === before)
  S.preview.paneVisible.set(true)
  S.preview.wideVisible.set(false) // the chat's tab is in front of it
  await sleep(100)
  check('wide: the form goes on where it was left', m.paneEl.querySelector('.fm-check input:not([role=switch])').checked === true && m.buttons('Post and close').length === 1, m.text().slice(-300))
  answers.rejection = Object.assign({}, answers.rejection, { digest: '9'.repeat(64) })
  await again()
  S.preview.wideVisible.set(true)
  await sleep(100)
  check('wide: a comment that changed is still to be read in the other view', wideEl.textContent.includes('The comment changed while you were here'), wideEl.textContent.slice(-400))
  S.preview.wideVisible.set(false)
  await sleep(50)
  check('wide: behind another tab, the pane is back', m.buttons('Full width').length === 1, m.text().slice(0, 200))
  S.preview.wideVisible.set(true)
  await sleep(50)
  ;[...wideEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith('Activity')).click()
  await sleep(50)
  check('wide: another tab leaves the change', wideEl.querySelector('.fm-side').textContent.includes('PASS WITH NOTES'))
  let closed = 0
  S.preview.paneVisible.set(false)
  await sleep(50)
  press('Back')
  await sleep(50)
  check('wide: no empty half when nothing is open', !wideEl.querySelector('.fm-side') && !wideEl.querySelector('.fm-sides').dataset.open, wideEl.innerHTML.slice(0, 300))
  m.buttons('Bring it back')[0].click() // the shim's closer runs its onClose
  asked.length = 0
  await again()
  check('wide: a tab that is closed, or only remembered, reads nothing', asked.length === 0, JSON.stringify(asked))
  const open = host.openWorkspace
  host.openWorkspace = () => () => { closed += 1 }
  S.preview.paneVisible.set(true)
  await sleep(50)
  m.buttons('Full width')[0].click()
  host.openWorkspace = open
  wideRoot.unmount()
  wideEl.remove()
  S.preview.wideVisible.set(false)
  S.preview.paneVisible.set(true)
  await sleep(50)
  await tab('Activity')
  check('activity: says what it is for', m.text().includes('stays in this list with its result'), m.text())
  await tab('For you')
  delete S.preview.read
  delete S.preview.where
  m.unmount()
  check('wide: closes with the plugin', closed === 1, String(closed))
  delete host.openWorkspace
  const old = mount(() => Promise.resolve(snap([])))
  await sleep(100)
  check('wide: not offered where Hermes has no such tab', old.buttons('Full width').length === 0)
  old.unmount()
  host.openWorkspace = open
}

// The settings page, the number in the chat list, the notices of this computer and the first-use guide.
async function settingsBadgesAndNotices() {
  reset()
  await sleep(1600)
  let ids = ['acme/app#pr:6']
  S.preview.where = () => ({ here: { path: '/w/app', name: 'app', repository: '/w/app' }, target: { path: '/w/app', name: 'app', branch: 'x', why: 'w', pinned: false }, differs: false, ids, allow: 0 })
  const settings = { what: 'settings', problem: null, age: 0, auto_review: { value: 'merge', choices: ['merge', 'finish', 'off'] }, max_bounces: { value: 3, used: 2, min: 1, max: 10, hermes: 2 },
    reviewer: { name: '<b>big</b>', same_model: true, source: 'fallback', notes: [] }, notify: { on: false, destination: '', valid: false, last: null }, can_save: true }
  let answer = settings
  S.preview.read = p => (p.what === 'settings' ? answer : { what: p.what, problem: null, allows: [], changes: [] })
  let snapshot = snap([])
  const m = mount(() => Promise.resolve(snapshot))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(150) }
  const extra = []
  const draw = async node => {
    const el = w.document.createElement('div')
    w.document.body.append(el)
    const root = createRoot(el)
    root.render(node)
    extra.push(() => { root.unmount(); el.remove() })
    await sleep(150)
    return el
  }
  await sleep(200)
  check('first use: says how it works', m.text().includes('Work as always') && m.text().includes('spends model tokens'), m.text())
  m.buttons('Settings')[0].click()
  check('settings: opens its page in Hermes', kinds('action').includes('navigate /settings?tab=plugins&plugin=foreman'), JSON.stringify(kinds('action')))
  S.preview.paneVisible.set(false) // the pane is not on screen while the settings are
  const page = await draw(m.env.contributions.find(c => c.area === 'settings.plugins').render())
  const press = label => [...page.querySelectorAll('button')].find(b => (b.getAttribute('aria-label') || b.textContent) === label)
  const lastDid = () => JSON.parse(kinds('did').slice(-1)[0] || '{}')
  check('settings: as they are, as text', page.textContent.includes('<b>big</b>') && page.textContent.includes('the same model that writes') && page.textContent.includes('Hermes stops at 2') &&
    press('Suggest before a merge').getAttribute('aria-pressed') === 'true' && page.textContent.includes('suggests to review it first') && page.textContent.includes('A merge never waits for a model'), page.textContent)
  press('Suggest before a merge').click()
  await sleep(50)
  check('settings: the one it has is not set again', kinds('did').length === 0)
  press('Every turn').click()
  await sleep(50)
  check('settings: one key and its value', lastDid().action === 'set' && lastDid().key === 'auto_review' && lastDid().value === 'finish', JSON.stringify(lastDid()))
  check('settings: one change at a time', press('When I ask').getAttribute('aria-disabled') === 'true' && !press('One more').disabled)
  const before = kinds('did').length
  press('One more').click()
  await sleep(50)
  check('settings: and none is started meanwhile', kinds('did').length === before)
  answer = Object.assign({}, settings, { auto_review: { value: 'finish', choices: [] } })
  const ran = headline => [{ id: 'abcdefabcdef', command: 'Setting: x', sessions: ['key', 'chat-1'], state: 'done', elapsed: 0, headline, output: headline, read: false }]
  snapshot = Object.assign(snap([]), { commands: ran('Foreman: automatic review is now `finish`: x.') })
  await again()
  check('settings: shows what was saved', press('Every turn').getAttribute('aria-pressed') === 'true' && page.textContent.includes('is now `finish`') && !press('One more').hasAttribute('aria-disabled'), page.textContent)
  check('settings: and it is not news in the pane', !m.chipEl.textContent.includes('to read'), m.chipEl.textContent)
  check('reviewer: an older Foreman only says where to choose it', !press('Choose a model…') && page.textContent.includes('Choose it with Hermes’s other models'), page.textContent)
  const who = (over, pick) => Object.assign({}, settings, { reviewer: Object.assign({ name: 'other / reader', provider: 'other', model: 'reader', same_model: false, source: 'task', notes: [], pick: Object.assign({ chosen: false, model: true, provider: true }, pick) }, over) })
  answer = who()
  await again()
  check('reviewer: Hermes’s pick has nothing to give back', press('Choose a model…') && !press('Use Hermes’s pick') && page.textContent.includes('Hermes’s own pick'), page.textContent)
  press('Choose a model…').click()
  await sleep(50)
  check('reviewer: the menu is of this chat, through Hermes', S.preview.modelMenu.sessionId === 'chat-1' && typeof S.preview.modelMenu.request === 'function' && S.preview.modelMenu.controller.current.model === '')
  const picks = kinds('did').length
  S.preview.modelMenu.controller.setOptions({ effort: 'high' }, {})
  check('reviewer: an effort is said, not saved', kinds('did').length === picks && toasts().includes('no effort of its own'), toasts())
  press('openai / gpt-6').click()
  await sleep(50)
  check('reviewer: a pick is one provider and one model', lastDid().action === 'reviewer' && lastDid().provider === 'openai' && lastDid().model === 'gpt-6' && !press('openai / gpt-6'), JSON.stringify(lastDid()))
  answer = who({ name: 'openai / gpt-6', provider: 'openai', model: 'gpt-6', source: 'setting' }, { chosen: true })
  snapshot = Object.assign(snap([]), { commands: ran('Foreman: openai / gpt-6 reviews from now on.') })
  await again()
  check('reviewer: shows what was saved', page.textContent.includes('Now: openai / gpt-6') && page.textContent.includes('Chosen here.'), page.textContent)
  await sleep(1600)
  press('Use Hermes’s pick').click()
  await sleep(50)
  check('reviewer: and gives it back', lastDid().action === 'reviewer' && lastDid().provider === '' && lastDid().model === '', JSON.stringify(lastDid()))
  answer = who({}, { model: false, provider: false })
  await again()
  check('reviewer: without the grant it says how to give it', !press('Choose a model…') && page.textContent.includes('hermes plugins enable foreman'), page.textContent)
  const sdk = M['@hermes/plugin-sdk']
  const menu = sdk.ModelCatalogMenu
  delete sdk.ModelCatalogMenu
  answer = who()
  await again()
  check('reviewer: a Hermes without the menu', !press('Choose a model…') && page.textContent.includes('Choose it with Hermes’s other models'), page.textContent)
  sdk.ModelCatalogMenu = menu
  answer = Object.assign({}, settings, { auto_review: { value: 'finish', choices: [] } })
  await again()
  const phone = page.querySelector('input[aria-label="Notify me on my phone"]')
  check('settings: no phone notice without a place', phone.disabled && !press('Send a test') && page.textContent.includes('First say where'), page.textContent)
  check('minutes: nothing to choose with a Foreman from before', !press('10 minutes') && !page.textContent.includes('Minutes for the reviewer'), page.textContent)
  answer = Object.assign({}, settings, { review_minutes: { value: 7, chosen: 0, max: 30 } })
  await again()
  check('minutes: what counts now, also when it is none of the offered', page.textContent.includes('Now: 7 minutes, from Hermes’s own limit') && press('Hermes’s limit').getAttribute('aria-pressed') === 'true' && press('10 minutes').getAttribute('aria-pressed') === 'false', page.textContent)
  press('10 minutes').click()
  await sleep(50)
  check('minutes: one key and its value', lastDid().key === 'review_minutes' && lastDid().value === 10, JSON.stringify(lastDid()))
  answer = Object.assign({}, settings, { review_minutes: { value: 10, chosen: 10, max: 30 } })
  await again()
  check('minutes: shows what was saved', press('10 minutes').getAttribute('aria-pressed') === 'true' && page.textContent.includes('Now: 10 minutes.'), page.textContent)
  answer = Object.assign({}, settings, { can_save: false, notify: { on: true, destination: 'telegram', valid: true, last: { sent: false, why_not: 'no route', age: 60 } } })
  await again()
  check('settings: a Hermes that cannot save says so', press('Every turn').disabled && press('Send a test') && page.textContent.includes('not sent (no route), 1m ago'), page.textContent)
  await sleep(1600)
  S.preview.act = () => { throw Object.assign(new Error('no method'), { code: -32601 }) }
  press('Send a test').click()
  await sleep(50)
  check('settings: never a command in its place', kinds('sent').length === 0 && kinds('draft').length === 0 && toasts().includes('did not start'), JSON.stringify(S.preview.chat.get()))
  delete S.preview.act

  answer = settings
  await again()
  S.preview.read = p => { throw new Error('gone') }
  await again()
  check('settings: an old answer cannot be changed', press('Every turn').disabled && page.textContent.includes('Try again'), page.textContent)
  S.preview.read = p => (p.what === 'settings' ? answer : { what: p.what, problem: null, allows: [], changes: [] })

  const strip = m.env.contributions.find(c => c.area === 'composer.top')
  await draw(strip.render())
  const Row = m.env.contributions.find(c => c.area === 'sessionRow.trailing').data.render
  const mine = await draw(M.react.createElement(Row, { sessionId: 'chat-1' }))
  const other = await draw(M.react.createElement(Row, { sessionId: 'chat-9' }))
  const ready = n => item(n, { stage: 'ready', stages: [station('gate', 'pass'), station('review', 'pass')] })
  snapshot = snap([ready(6)])
  await again()
  check('badge: what waits, in its chat only', mine.textContent === '1' && other.textContent === '', `${mine.textContent}|${other.textContent}`)
  snapshot = Object.assign(snap([ready(6)]), { asks: [{ id: 'aa:bb', root: '/w/app' }, { id: 'cc:dd', root: '/w/other' }] })
  await again()
  check('badge: with what asks for an OK there', mine.textContent === '2', mine.textContent)
  check('badge: remembered for the next time', (m.env.ctx.storage.get('chats', {})['chat-1'] || {}).path === '/w/app', JSON.stringify(m.env.ctx.storage.get('chats', {})))
  snapshot = Object.assign(snap([]), { commands: [{ id: 'abcdef012345', command: '/foreman review', sessions: ['key', 'chat-1'], state: 'running', elapsed: 1, headline: '', read: false }] })
  await again()
  check('badge: a dot while it works', mine.querySelector('.fm-badge-dot') && mine.textContent === '' && !other.querySelector('.fm-badge-dot'), mine.innerHTML)

  S.preview.noticed.length = 0
  snapshot = snap([ready(6)])
  await again()
  check('notices: off until asked for', S.preview.noticed.length === 0, JSON.stringify(S.preview.noticed))
  page.querySelector('input[aria-label="Notify me on this computer"]').click()
  await sleep(30)
  await again()
  check('notices: not for what already waited', S.preview.noticed.length === 0 && m.env.ctx.storage.get('notices', false) === true, JSON.stringify(S.preview.noticed))
  snapshot = snap([ready(6), ready(7)])
  await again()
  await again()
  const said = S.preview.noticed.slice()
  snapshot = Object.assign(snap([ready(6), ready(7)]), { asks: [{ id: 'aa:bb', root: '/w/app' }] })
  await again()
  check('notices: for a finding that asks for an OK too', S.preview.noticed.length === 2, JSON.stringify(S.preview.noticed))
  m.env.ctx.storage.set('notices', false) // another window
  snapshot = snap([ready(6), ready(7), ready(8)])
  await again()
  check('notices: turned off in another window', S.preview.noticed.length === 2)
  check('notices: once, and it names nothing', said.length === 1 && said[0].body === 'Something waits for your decision.' && !JSON.stringify(said).includes('acme'), JSON.stringify(said))
  page.querySelector('input[aria-label="Notify me on this computer"]').click()
  S.preview.paneVisible.set(true)
  extra.forEach(f => f())
  delete S.preview.read
  delete S.preview.where
  m.unmount()
}

// The commands are asked for chat by chat, for those on screen, and each is drawn only where it belongs.
async function commandsOfEachChat() {
  reset()
  const standIn = S.preview.commands
  const says = commands => ({ what: 'commands', problem: null, age: 0, commands })
  const done = (id, command) => ({ id, command, sessions: ['key'], state: 'done', elapsed: 1, headline: `${command} ended`, output: 'x', read: false })
  const card = { number: 7, repo: 'acme/app', title: 'x', head: 'c'.repeat(40), base: 'main', method: 'squash', ci: 'CI passing', closes: [], notes: [], unreviewed: '', late: 'Foreman could not check <b>it</b>' }
  const waits = (id, sid) => ({ id, command: `/foreman merge 7 of ${sid}`, sessions: ['key'], state: 'confirm', elapsed: 1, headline: '', read: false, card })
  let of = { 'chat-1': [done('aaaaaaaaaaa1', '/foreman one')], 'chat-2': [done('aaaaaaaaaaa2', '/foreman two')], 'chat-3': [done('aaaaaaaaaaa3', '/foreman three')] }
  let asked = []
  S.preview.commands = sid => { asked.push(sid); return Promise.resolve(says(of[sid] || [])) }
  const ready = item(6, { stage: 'ready', stages: [station('gate', 'pass'), station('review', 'pass')] })
  const m = mount(() => Promise.resolve(snap([ready])))
  const strip = m.env.contributions.find(c => c.area === 'composer.top')
  const el = w.document.createElement('div')
  w.document.body.append(el)
  const root = createRoot(el, { onUncaughtError: e => uncaught.push(String(e && e.message)) })
  root.render(M.react.createElement(S.ComposerSession.Provider, { value: { sessionId: 'chat-2', storedSessionId: null } }, strip.render()))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(100) }
  const tab = async name => { [...m.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith(name)).click(); await sleep(50) }
  await sleep(150)
  check('chats: only those on screen are asked about', asked.includes('chat-1') && asked.includes('chat-2') && !asked.includes('chat-3'), asked.join())
  check('chats: a strip has its own', el.textContent.includes('/foreman two') && !el.textContent.includes('/foreman one'), el.textContent)
  check('chats: the chip counts both', m.chipEl.textContent.includes('2 to read'), m.chipEl.textContent)
  check('chats: For you has both, and every change', m.text().includes('/foreman one') && m.text().includes('/foreman two') && m.text().includes('Change 6'), m.text())
  await tab('Activity')
  check('activity: the open chat\'s only', m.text().includes('/foreman one') && !m.text().includes('/foreman two'), m.text())
  // An answer about the last chat that comes once another one is open.
  let late = null
  S.preview.commands = sid => (sid === 'chat-1' ? new Promise(resolve => { late = () => resolve(says([done('aaaaaaaaaaa4', '/foreman late')])) }) : Promise.resolve(says(of[sid] || [])))
  await again()
  host.state.focusedSessionId.set('chat-3')
  check('another chat: what the last one asked goes at once', !JSON.stringify(m.store.get().runs).includes('/foreman one'))
  await sleep(100)
  late()
  await sleep(100)
  check('another chat: a late answer of the last one is not drawn', m.text().includes('/foreman three') && !m.text().includes('/foreman late') && !m.chipEl.textContent.includes('3 to read'), m.text())
  await tab('For you')
  check('another chat: in no view', !m.text().includes('/foreman late'), m.text())
  // No answer now is not "no commands"; no answer ever is said.
  S.preview.commands = () => Promise.reject(new Error('gone'))
  await again()
  check('no answer: the last one stays', m.text().includes('/foreman three') && el.textContent.includes('/foreman two'), m.text())
  host.state.focusedSessionId.set('chat-4')
  await sleep(100)
  await tab('Activity')
  check('no answer: said where there was none before', m.text().includes('did not answer about this chat’s commands'), m.text())
  // A card says what its question said, and its buttons answer for the chat it was answered for.
  of = { 'chat-1': [waits('bbbbbbbbbbb1', 'chat-1')], 'chat-2': [] }
  S.preview.commands = sid => Promise.resolve(says(of[sid] || []))
  m.env.ctx.storage.set('notices', true)
  S.preview.noticed.length = 0
  host.state.focusedSessionId.set('chat-1')
  await tab('For you')
  await again()
  check('card: what could not be checked, as text', m.text().includes('Foreman could not check <b>it</b>'), m.text())
  m.buttons('Confirm merge #7')[0].click()
  await sleep(30)
  check('card: answered in its chat', JSON.parse(kinds('did').slice(-1)[0] || '{}').session_id === 'chat-1', JSON.stringify(kinds('did')))
  check('notices: opening a chat where something waits is not news', S.preview.noticed.length === 0, JSON.stringify(S.preview.noticed))
  of['chat-2'] = [waits('bbbbbbbbbbb2', 'chat-2')]
  await again()
  check('notices: what a chat on screen begins to wait for is', S.preview.noticed.length === 1, JSON.stringify(S.preview.noticed))
  S.preview.commands = () => Promise.reject(new Error('gone'))
  await again()
  S.preview.commands = sid => Promise.resolve(says(of[sid] || []))
  await again()
  check('notices: said once', S.preview.noticed.length === 1, JSON.stringify(S.preview.noticed))
  root.unmount()
  await sleep(50)
  asked = []
  S.preview.commands = sid => { asked.push(sid); return Promise.resolve(says([])) }
  await again()
  check('chats: one whose strip left the screen is not asked about', asked.includes('chat-1') && !asked.includes('chat-2'), asked.join())
  await tab('Activity')
  check('activity: empty says whose it is', m.text().includes('today in this chat') && m.text().includes('Another chat’s is in that chat'), m.text())
  await tab('For you')
  m.unmount()
  el.remove()
  // An older desktop, with no way to ask.
  const request = host.request
  delete host.request
  const old = mount(() => Promise.resolve(snap([ready])))
  await sleep(100)
  check('older desktop: the changes are there', old.text().includes('Change 6'), old.text())
  ;[...old.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith('Activity')).click()
  await sleep(50)
  check('older desktop: says where the results are', old.text().includes('type /foreman result there'), old.text())
  ;[...old.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith('For you')).click()
  await sleep(30)
  old.unmount()
  host.request = request
  S.preview.commands = standIn
}

// The panel comes forward by itself once, the first time it is on, and never again.
async function comesForwardOnce() {
  reset()
  let revealed = 0
  host.revealPane = () => { revealed += 1 }
  const m = mount(() => Promise.resolve(snap([])))
  await sleep(500)
  check('first time: comes forward', revealed === 1, String(revealed))
  const store = m.env.ctx.storage
  m.unmount()
  const env = S.createContext(() => Promise.resolve(snap([])))
  env.ctx.storage = store
  plugin.register(env.ctx)
  await sleep(500)
  check('next time: the layout is the person\'s', revealed === 1, String(revealed))
  env.dispose()
  reset()
}

// What Foreman answers when it says itself whose turn each change is (foreman/inbox.py). `place`: [view, why, later].
const placedAs = (it, view, why, later) => Object.assign({}, it, { view, why, later: later === true })
function boxed(items, more) {
  const o = more || {}
  const counts = { yours: 0, blocked: 0, moving: 0, history: 0, later: 0, trials: 0 }
  for (const i of items) counts[i.trials ? 'trials' : i.later ? 'later' : i.view] += 1
  Object.assign(counts, o.counts)
  const unchecked = o.unchecked || []
  const total = 'total' in o ? o.total : counts.yours
  return Object.assign(snap(items), { inbox: { total, sentence: o.sentence || `SENTENCE ${total}`, counts, asks: 0, not_inspected: 0, checked_age: 5, unchecked,
    certain: o.certain !== false && !unchecked.length, problem: o.problem || null } }, o.top)
}
const OK = [station('gate', 'pass'), station('review', 'pass')]
const inApp = extra => Object.assign({ here: { path: '/w/app', name: 'app', repository: '/w/app' }, target: { path: '/w/app', name: 'app', branch: 'x', why: 'w', pinned: false }, differs: false, ids: [], allow: 0 }, extra)

// Foreman says whose turn it is: no stage, and no count of the panel's own, says otherwise anywhere.
async function drawsWhatForemanDecides() {
  reset()
  const evil = '<img src=x onerror=boom>'
  S.preview.where = () => inApp({ ids: ['acme/app#pr:1', 'acme/app#pr:2'] })
  const opened = { what: 'change', problem: null, number: 1, branch: 'feat/1', title: 'Change 1', head: 'f'.repeat(40), verdict: 'CLEAN', reasons: [], waits: [], closes: [], slug: 'acme/app', path: '/w/app', state: 'OPEN',
    line: { stage: 'ready', text: '', stale: false, stages: OK } }
  S.preview.read = p => (p.what === 'change' ? opened : p.what === 'repositories' ? { what: p.what, problem: null, repositories: [{ path: '/w/shop', name: 'shop', why: 'w', current: false, waiting: 3 }] }
    : { what: p.what, problem: null, allows: [], lists: { trials: { rows: [], allows: [{ id: 'bf281514', rule: 'r', label: 'l', file: 'f', line: 1, covers: 'c', repository: 'demo', path: '/w/demo' }] } }, changes: [{ number: 1, slug: 'acme/app', head: 'e'.repeat(40) }], put_off: [{ number: 4, slug: 'acme/app', head: 'e'.repeat(40) }] }) // of a moment before: not the rows that are drawn
  const card = { number: 3, repo: 'ACME/app', title: 't', head: 'd'.repeat(40), base: 'main', method: 'squash', ci: 'CI passing', closes: [], notes: [], unreviewed: '' }
  const question = { id: 'abcdef012366', command: '/foreman merge 3', sessions: ['key', 'chat-1'], state: 'confirm', elapsed: 1, headline: '', read: false, card }
  const items = [
    placedAs(item(1, { head: 'b'.repeat(40), ci: 'CI failing (1 of 2)' + evil }), 'yours', 'ready'), // its stage says blocked at the gate, by an earlier scan of a part
    placedAs(item(2, { stage: 'ready', stages: OK, said: 'why 2' + evil, at: new Date().toISOString() }), 'moving', 'not_inspected'),
    placedAs(item(3, { stage: 'awaiting_owner', stages: OK, ci: 'CI passing' }), 'yours', 'question'),
    placedAs(item(4, { head: 'c'.repeat(40), stage: 'ready', stages: OK }), 'yours', 'ready', true),
    placedAs(item(5, { repo: 'acme/shop', id: 'acme/shop#pr:5', stage: 'bounced', bounces: 3, stages: OK }), 'yours', 'stuck'),
    placedAs(item(6, { stage: 'ready', stages: OK }), 'history', 'closed'),
    placedAs(item(8, { stage: 'ready', stages: OK, trials: true }), 'yours', 'ready')
  ]
  let snapshot = boxed(items, { counts: { trials: 2 }, top: { commands: [question] }, sentence: '3 things need your decision ' + evil })
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(snapshot))))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(150) }
  await again() // where this chat is was asked for by the sequence before
  const tab = () => (m.paneEl.querySelector('.fm-tab-n') || {}).textContent
  const view = async name => { [...m.paneEl.querySelectorAll('[role=tab]')].find(b => b.textContent.startsWith(name)).click(); await sleep(100) }
  check('inbox: the sentence is the first line, as text', m.paneEl.querySelector('.fm-first-line').textContent === '3 things need your decision ' + evil && m.paneEl.querySelectorAll('img').length === 0, m.text().slice(0, 200))
  check('inbox: one number everywhere, and an open question counts once', m.chipEl.textContent === 'Foreman· 3 waiting for you' && !m.paneEl.querySelector('.fm-sub'), m.chipEl.textContent)
  check('inbox: the number is said once in its own view', tab() === undefined, tab())
  await view('Activity')
  check('inbox: and on its tab from another', tab() === '3', tab())
  await view('For you')
  const cards = () => [...m.paneEl.querySelectorAll('.fm-card')].map(c => c.textContent)
  const cardOf = n => [...m.paneEl.querySelectorAll('.fm-card')].find(c => c.textContent.includes(`Change ${n}`))
  check('inbox: what waits, from every repository, and nothing else', cards().length === 3 && [1, 3, 5].every(n => cardOf(n)) && !m.text().includes('Change 2'), m.text())
  check('inbox: the rest, one folded line each', [...m.paneEl.querySelectorAll('.fm-fold')].map(b => `${b.textContent} ${b.getAttribute('aria-expanded')}`).join('|') ===
    '›Put off 1 false|›In progress 1 false|›History 1 false|›Trials 2not counted false', [...m.paneEl.querySelectorAll('.fm-fold')].map(b => b.textContent).join('|'))
  m.buttons('In progress')[0].click()
  m.buttons('Trials')[0].click()
  await sleep(50)
  const rowOf = n => [...m.paneEl.querySelectorAll('.fm-row')].find(r => r.textContent.includes(`Change ${n}`))
  check('inbox: why, with CI that fails in a warning tone and does not hold it', !cardOf(1).querySelector('.fm-pill') &&
    cardOf(1).querySelector('.fm-confirm-warn').textContent === 'CI failing (1 of 2)' + evil + '. You decide.' && cardOf(1).querySelector('button.pv-btn-default').textContent === 'Merge #1', cardOf(1).textContent)
  check('inbox: CI that passes is no warning', cardOf(3).textContent.includes('Asks to merge') && !cardOf(3).querySelector('.fm-confirm-warn'))
  check('inbox: a stage that says ready is not the person\'s turn', rowOf(2).textContent.includes('Not inspected yet') && rowOf(2).textContent.includes('Why 2') && !m.text().includes('Merge #2'), rowOf(2).textContent)
  check('trials: apart, with their exceptions, and nothing to merge in the list', rowOf(8).textContent.includes('Ready for you') && !m.text().includes('Merge #8') && m.buttons('Allow for').length === 1, m.text())
  check('inbox: only what is ready can be put off', m.buttons('Not now').length === 1, String(m.buttons('Not now').length))
  const Row = m.env.contributions.find(c => c.area === 'sessionRow.trailing').data.render
  const badge = w.document.createElement('div')
  const strip = w.document.createElement('div')
  w.document.body.append(badge, strip)
  const roots = [createRoot(badge), createRoot(strip)]
  roots[0].render(M.react.createElement(Row, { sessionId: 'chat-1' }))
  roots[1].render(m.env.contributions.find(c => c.area === 'composer.top').render())
  await sleep(100)
  check('inbox: the strip counts only here, and says so', strip.textContent.includes('1 waits for you here'), strip.textContent)
  check('inbox: the chat list counts a question and its change once', badge.textContent === '3', badge.textContent) // 1 and 3 by their folder, 5 too: every fixture has the same root
  ;[...strip.querySelectorAll('button')].find(b => b.textContent === 'Cancel') || check('inbox: the strip asks too', false, strip.textContent)
  check('inbox: the question is in the pane', m.buttons('Confirm merge #3').length === 1)

  // The change, opened, has it too: held to the commit it shows, and not there when that is another one.
  cardOf(1).querySelector('.fm-name-open').click()
  await sleep(100)
  check('later: not for a commit that is not the one shown', m.buttons('Back').length === 1 && m.buttons('Not now').length === 0, m.text().slice(0, 300))
  opened.head = 'b'.repeat(40)
  await again()
  check('later: in the change itself', m.buttons('Not now').length === 1, m.text().slice(0, 300))
  m.buttons('Not now')[0].click()
  await sleep(50)
  check('later: the same as on its card', JSON.stringify((d => [d.action, d.number, d.repo, d.head])(JSON.parse(kinds('did')[0] || '{}'))) === JSON.stringify(['later', 1, 'acme/app', 'b'.repeat(40)]), kinds('did').join())
  m.buttons('Back')[0].click()
  S.preview.chat.set([])
  await sleep(1600) // past the repeat window
  m.buttons('Not now')[0].click()
  await sleep(50)
  const put = JSON.parse(kinds('did')[0] || '{}')
  check('later: held to the commit of the row that is drawn', put.action === 'later' && put.number === 1 && put.repo === 'acme/app' && put.head === 'b'.repeat(40), JSON.stringify(put))
  const off = (list, headline) => boxed(list, { top: { commands: [{ id: 'abcdefabcdef', command: '/foreman later 1', sessions: ['key', 'chat-1'], state: 'done', elapsed: 0, headline, output: headline, read: false }] } })
  snapshot = off(items, 'Foreman: the pull request changed.')
  await again()
  check('later: one that did not go is news', m.text().includes('the pull request changed') && m.buttons('Not now').length === 1, m.text())
  await sleep(1600)
  S.preview.act = () => ({ id: 'abcdefabcde1' })
  m.buttons('Not now')[0].click()
  await sleep(50)
  delete S.preview.act
  snapshot = off([placedAs(items[0], 'yours', 'ready', true)].concat(items.slice(1)), 'whatever it says')
  snapshot.commands[0].id = 'abcdefabcde1'
  await again()
  check('later: out of the number, and said once where it was pressed', m.chipEl.textContent.includes('2 waiting for you') && toasts().includes('#1 is put off') && !m.text().includes('whatever it says'), m.chipEl.textContent + toasts())
  check('later: folded in one line', m.buttons('Put off 2').length === 1 && !cardOf(1) && !cardOf(4), m.text())
  m.buttons('Put off 2')[0].click()
  await sleep(50)
  check('later: opened, each with its way back and no merge', m.buttons('Put back').length === 2 && !m.text().includes('Merge #4') && cardOf(4).textContent.includes('Put off'), m.text())
  ;[...cardOf(4).querySelectorAll('button')].find(b => b.textContent === 'Put back').click()
  await sleep(50)
  const back = JSON.parse(kinds('did').slice(-1)[0] || '{}')
  check('later: put back, by its commit', back.action === 'now' && back.number === 4 && back.repo === 'acme/app' && back.head === 'c'.repeat(40), JSON.stringify(back))
  check('later: the fold is remembered', m.env.ctx.storage.get('laterOpen', false) === true)
  await view('Repository')
  m.buttons('Another repository')[0].click()
  await sleep(100)
  check('inbox: the menu says what Foreman counts', m.text().includes('shop3 waiting'), m.text().slice(0, 600))
  await view('For you')
  for (const view of [['history', 'merged'], ['history', 'closed']]) {
    snapshot = boxed([placedAs(item(3, { stage: 'awaiting_owner', stages: OK }), ...view)], { top: { commands: [question] } })
    await again()
    check('badge: a question about a change that is over counts nowhere', badge.textContent === '' && m.chipEl.textContent === 'Foreman' && !m.paneEl.querySelector('.fm-tab-n'), `${badge.textContent}|${m.chipEl.textContent}`)
  }
  snapshot = boxed([], { total: 1, top: { commands: [question] } })
  await again()
  check('badge: one about a change with no card still does', badge.textContent === '1', badge.textContent)
  roots.forEach(r => r.unmount())
  badge.remove(); strip.remove()
  delete S.preview.where
  delete S.preview.read
  m.unmount()
}

// With nothing to decide it says so at once, however much is finished; and a zero that is not known is not a plain zero.
async function saysThatNothingWaits() {
  reset()
  const done = Array.from({ length: 100 }, (_, i) => placedAs(item(i + 1, { stage: 'merged', stages: OK }), 'history', 'merged'))
  let snapshot = boxed(done, { counts: { history: 200 }, sentence: 'Nothing needs your decision · checked just now' })
  const m = mount(() => Promise.resolve(snapshot))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(100) }
  await sleep(150)
  check('zero: plainly, before anything else', m.paneEl.querySelector('.fm-first-line').textContent === 'Nothing needs your decision · checked just now' && m.paneEl.querySelectorAll('.fm-card').length === 0, m.text().slice(0, 300))
  check('zero: finished changes are one folded line, also those of a moment ago', m.buttons('History 200').length === 1 && m.buttons('History 200')[0].getAttribute('aria-expanded') === 'false' && !m.text().includes('Just finished'), m.text())
  check('zero: no number anywhere', m.chipEl.textContent === 'Foreman' && !m.paneEl.querySelector('.fm-tab-n') && m.chipEl.querySelector('button').getAttribute('aria-label').includes('Nothing needs your decision'), m.chipEl.innerHTML)
  m.buttons('History 200')[0].click()
  await sleep(100)
  check('history: opened, remembered, a few at a time', m.paneEl.querySelectorAll('.fm-row').length === 20 && m.env.ctx.storage.get('historyOpen', false) === true)
  for (let i = 0; i < 4; i++) { m.buttons('Show 20 more')[0].click(); await sleep(30) }
  check('history: and it says what it does not list', m.paneEl.querySelectorAll('.fm-row').length === 100 && m.text().includes('and 100 more') && !m.buttons('Show').length, m.text().slice(-200))
  m.buttons('History 200')[0].click()
  snapshot = boxed([], { sentence: 'Nothing needs your decision as far as Foreman knows · 4 repositories not checked on GitHub',
    unchecked: ['a/a', 'b/b', 'c/c', 'd/d', 'e/e'].map(repo => ({ repo, why: repo === 'e/e' ? 'not asked yet' : '<b>404</b>', missing: repo === 'c/c' })) })
  await again()
  const boxes = [...m.paneEl.querySelectorAll('.fm-box')].map(b => b.textContent)
  check('not known: which, as text, the one not found first', boxes.length === 3 && boxes[0].startsWith('c/cNot found<b>404</b>') && boxes[1].startsWith('a/aNot checked') && m.text().includes('and 1 more repositories not checked') && !m.text().includes('e/e'), m.text())
  check('not known: with a way to ask again, and to leave only the one that is not found', m.buttons('Refresh').length === 1 && m.buttons('Try again').length === 3 && m.buttons('Stop following').length === 1, m.text())
  m.buttons('Stop following')[0].click()
  await sleep(50)
  const left = JSON.parse(kinds('did').slice(-1)[0] || '{}')
  check('not known: left, by its name', left.action === 'unfollow' && left.repo === 'c/c', JSON.stringify(left))
  snapshot = Object.assign(boxed([], { problem: 'unreadable', certain: false, sentence: 'Foreman cannot read its own state' }), { problem: 'unreadable' })
  await again()
  check('not known: an unreadable state is not an empty line', !m.text().includes('No changes on the line yet') && m.text().includes('could not be read'), m.text())
  for (const odd of [null, 5, { total: '2', sentence: 'x' }, { total: 1 }, { total: 0, sentence: 'x', counts: 7, unchecked: [null, 'a', {}] }]) {
    snapshot = Object.assign(snap([Object.assign(item(6), { view: 'constructor', why: 3, later: 'yes', ci: {} })]), { inbox: odd })
    await again()
    if (m.buttons('Blocked')[0].getAttribute('aria-expanded') !== 'true') { m.buttons('Blocked')[0].click(); await sleep(50) }
    check('odd inbox: drawn by its stages', m.text().includes('Change 6') && m.text().includes('Blocked at the gate'), JSON.stringify(odd) + m.text().slice(0, 200))
  }
  m.unmount()
}

// The question a new person gets once: two buttons, the setting's own path, and what could not be saved is said.
async function offersTheReviewOnce() {
  reset()
  await sleep(1600)
  S.preview.where = () => inApp()
  let answer = { what: 'offer', problem: null, ask: true }
  S.preview.read = p => (p.what === 'offer' ? answer : { what: p.what, problem: null, allows: [], changes: [], put_off: [] })
  const said = (id, headline) => Object.assign(boxed([]), { commands: [{ id, command: 'Setting: x', sessions: ['key', 'chat-1'], state: 'done', elapsed: 0, headline, output: headline, read: true }] })
  let snapshot = boxed([])
  const m = mount(() => Promise.resolve(snapshot))
  const again = async () => { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(200) }
  const sets = () => kinds('did').map(JSON.parse).filter(p => p.action === 'set')
  await sleep(300)
  check('offer: says what it does, what it sends and that it waits for nothing', ['Do you want a second model', 'sends the change’s diff', 'uses its quota', 'a merge never waits', 'stays off if you do not answer', 'Settings'].every(t => m.text().includes(t)), m.text())
  check('offer: is not a decision that waits', !/\d/.test(m.chipEl.textContent), m.chipEl.textContent)
  S.preview.act = () => ({ id: 'abcdef0999aa' })
  m.buttons('Turn it on')[0].click()
  await sleep(50)
  m.buttons('Leave it off')[0].click()
  await sleep(50)
  check('offer: one answer, one setting', sets().length === 1 && sets()[0].key === 'auto_review' && sets()[0].value === 'merge', JSON.stringify(sets()))
  snapshot = said('abcdef0999aa', 'Foreman: cannot save it: PermissionError: managed.')
  await again()
  check('offer: what was not saved is said, and it can be answered again', m.text().includes('cannot save it') && m.buttons('Turn it on').length === 1, m.text())
  await sleep(1600)
  S.preview.act = () => ({ id: 'abcdef0999bb' })
  m.buttons('Turn it on')[0].click()
  await sleep(50)
  answer = { what: 'offer', problem: null, ask: false }
  snapshot = said('abcdef0999bb', 'Foreman: automatic review is now `merge`: x.')
  await again()
  check('offer: then who reviews', m.text().includes('review is on') && !m.buttons('Turn it on').length, m.text())
  m.buttons('Choose the reviewer')[0].click()
  await sleep(50)
  check('offer: in the settings page, and the card is gone', kinds('action').some(t => t.startsWith('navigate /settings')) && !m.text().includes('review is on'), JSON.stringify(kinds('action')))
  m.unmount()

  answer = { what: 'offer', problem: null, ask: true }
  snapshot = boxed([])
  await sleep(1600)
  const off = mount(() => Promise.resolve(snapshot))
  await sleep(300)
  S.preview.act = () => ({ id: 'abcdef0999cc' })
  off.buttons('Leave it off')[0].click()
  await sleep(50)
  answer = { what: 'offer', problem: null, ask: false }
  snapshot = said('abcdef0999cc', 'Foreman: automatic review is now `off`: x.')
  off.env.emit('plugin.foreman.pipeline.updated')
  await sleep(200)
  check('offer: off is an answer too', sets().slice(-1)[0].value === 'off' && !off.text().includes('second model to review changes'), off.text())
  off.unmount()

  S.preview.read = p => (p.what === 'offer' ? { refused: 'Foreman does not know that question.' } : { what: p.what, problem: null, allows: [], changes: [], put_off: [] })
  const older = mount(() => Promise.resolve(boxed([])))
  await sleep(300)
  check('offer: an older Foreman asks nothing', !older.text().includes('Do you want a second model'), older.text())
  older.unmount()
  delete S.preview.act
  delete S.preview.read
  delete S.preview.where
}

// GitHub is asked when the pane comes on screen, at Refresh and when a turn ends with it on screen; never by a poll.
async function asksGitHubOnlyWhenLookedAt() {
  reset()
  S.preview.where = () => inApp()
  S.preview.paneVisible.set(false)
  let asked = []
  let answer = null
  S.preview.read = p => { asked.push(p); return answer || { what: p.what, problem: null, allows: [], changes: [], put_off: [] } }
  const m = mount(() => Promise.resolve(boxed([])))
  const looked = () => asked.filter(p => p.look === true).length
  const turn = async () => { m.env.emit('message.complete'); await sleep(150) }
  await sleep(150)
  await turn()
  check('look: a hidden pane asks nothing', asked.length === 0, JSON.stringify(asked))
  S.preview.paneVisible.set(true)
  await sleep(150)
  check('look: once when it is shown', looked() === 1 && asked.filter(p => p.what === 'offer' && !p.look).length === 1 && asked.filter(p => p.what !== 'offer').every(p => p.what === 'waiting'), JSON.stringify(asked))
  asked = []
  for (let i = 0; i < 3; i++) { m.env.emit('plugin.foreman.pipeline.updated'); await sleep(80) }
  check('look: a change of Foreman\'s own is read without GitHub', asked.some(p => p.what === 'waiting') && looked() === 0, JSON.stringify(asked))
  asked = []
  await turn()
  check('look: again when a turn ends', looked() === 1, JSON.stringify(asked))
  asked = []
  answer = { pending: true }
  m.buttons('Refresh')[0].click()
  await sleep(100)
  check('look: Refresh', looked() === 1 && m.text().includes('Asking GitHub'), JSON.stringify(asked) + m.text().slice(0, 200))
  m.buttons('Refresh')[0].click()
  answer = null
  await sleep(3300) // it asks how that went by itself, of what Foreman keeps
  check('look: and one Refresh is one question', looked() === 1 && asked.length >= 2 && !m.text().includes('Asking GitHub'), JSON.stringify(asked))
  S.preview.paneVisible.set(false)
  await sleep(50)
  asked = []
  await turn()
  check('look: hidden again, nothing', asked.length === 0, JSON.stringify(asked))
  S.preview.read = () => { throw new Error('gone') }
  S.preview.paneVisible.set(true)
  await sleep(150)
  check('look: no answer is said beside what is known', m.text().includes('SENTENCE 0') && m.text().includes('did not answer: this is what it knew'), m.text().slice(0, 300))
  delete S.preview.where
  delete S.preview.read
  m.unmount()
}

// A notice is for something new: never for what the first list has, whether the plugin, or Foreman, has just started.
async function noticesOnlyWhatIsNew() {
  reset()
  S.preview.noticed.length = 0
  const ready = (n, later) => placedAs(item(n, { stage: 'ready', stages: OK }), 'yours', 'ready', later)
  let snapshot = snap([item(1)]) // a Foreman from before
  const env = S.createContext(() => Promise.resolve(JSON.parse(JSON.stringify(snapshot))))
  env.ctx.storage.set('notices', true)
  env.ctx.storage.set('shown', true)
  plugin.register(env.ctx)
  const next = async (snapshot_, name, count) => {
    snapshot = snapshot_
    S.preview.noticed.length = 0
    env.emit('plugin.foreman.pipeline.updated')
    await sleep(80)
    check(`notices: ${name}`, count ? S.preview.noticed.length === 1 && S.preview.noticed[0].body.startsWith(count === 1 ? 'Something' : `${count} things`) : S.preview.noticed.length === 0, JSON.stringify(S.preview.noticed))
  }
  await sleep(80)
  check('notices: none for the first list', S.preview.noticed.length === 0)
  const unasked = { unchecked: [{ repo: 'acme/app', why: 'not asked yet' }] }
  await next(boxed([ready(1), ready(2)], unasked), 'none for the first list of an updated Foreman', 0)
  await next(boxed([ready(1), ready(2), ready(3)]), 'none for what was open when GitHub is first asked', 0)
  await next(boxed([ready(1), ready(2), ready(3), ready(4)]), 'one for a new one', 1)
  await next(Object.assign(boxed([], { problem: 'unreadable' }), { problem: 'unreadable' }), 'none while the state cannot be read', 0)
  await next(boxed([ready(1), ready(2), ready(3), ready(4)]), 'nor when it can again', 0)
  await next(boxed([ready(1, true), ready(2), ready(3), ready(4)]), 'none for one put off', 0)
  const card = { number: 7, repo: 'acme/app', title: 't', head: 'd'.repeat(40), base: 'main', method: 'squash', ci: '', closes: [], notes: [], unreviewed: '' }
  const asks = { commands: [{ id: 'abcdef012355', command: '/foreman merge 7', sessions: [], state: 'confirm', elapsed: 1, headline: '', read: false, card }] }
  await next(boxed([ready(2), ready(3), ready(4), placedAs(item(7), 'yours', 'question')], { top: asks }), 'a question and its change are one thing', 1)
  const at = (n, head, later) => Object.assign(ready(n, later), { head: head.repeat(40) })
  await next(boxed([ready(1), ready(2), at(8, 'b')]), 'none for one put back, one for the new one', 1)
  await next(boxed([ready(1), ready(2), at(8, 'b', true)]), 'none when the new one is put off', 0)
  await next(boxed([ready(1), ready(2), at(8, 'b')]), 'nor when it is put back', 0)
  await next(boxed([ready(1), ready(2), at(8, 'b', true)]), 'put off again', 0)
  await next(boxed([ready(1), ready(2), at(8, 'c')]), 'one when it comes back with another commit', 1)
  await next(boxed([ready(1), ready(2), at(8, 'c'), at(9, 'a', true)]), 'none for one first seen already put off', 0)
  await next(boxed([ready(1), ready(2), at(8, 'c'), at(9, 'a')]), 'nor when that one is put back', 0)
  const over = { commands: [Object.assign({}, asks.commands[0], { id: 'abcdef012356', card: Object.assign({}, card, { number: 10 }) })] }
  await next(boxed([ready(1), ready(2), at(8, 'c'), placedAs(item(10), 'history', 'merged')], { top: over }), 'none for a question about a merged change', 0)
  env.dispose()
}

// Foreman's own answers, made by its Python in this same run (answers.json): the panel reads them as they are.
async function readsForemansOwnAnswers() {
  reset()
  S.preview.noticed.length = 0
  const steps = JSON.parse(fs.readFileSync(path.join(outDir, 'answers.json'), 'utf8'))
  let step = steps[0]
  const chat = 'local-abc'
  host.state.focusedSessionId.set(chat)
  S.preview.where = () => step.where
  S.preview.read = p => { if (!step[p.what]) throw new Error('not in this answer'); return step[p.what] }
  const m = mount(() => Promise.resolve(JSON.parse(JSON.stringify(step.pipeline))))
  m.env.ctx.storage.set('notices', true)
  const strip = w.document.createElement('div')
  const badge = w.document.createElement('div')
  w.document.body.append(strip, badge)
  const roots = [createRoot(strip), createRoot(badge)]
  roots[0].render(M.react.createElement(S.ComposerSession.Provider, { value: { sessionId: chat, storedSessionId: chat } }, m.env.contributions.find(c => c.area === 'composer.top').render()))
  roots[1].render(M.react.createElement(m.env.contributions.find(c => c.area === 'sessionRow.trailing').data.render, { sessionId: chat }))
  const go = async n => { step = steps[n]; S.preview.noticed.length = 0; m.env.emit('plugin.foreman.pipeline.updated'); await sleep(200) }
  await go(0)
  const box = () => step.pipeline.inbox
  const same = name => check(`answers: one number, ${name}`, m.paneEl.querySelector('.fm-first-line').textContent === box().headline && m.paneEl.querySelector('.fm-first-detail').textContent.toLowerCase() === box().detail.toLowerCase() && m.chipEl.textContent.includes(`${box().total} waiting for you`) &&
    !m.paneEl.querySelector('.fm-tab-n') && step.waiting.total === box().total, `${box().total}|${m.chipEl.textContent}|${m.text().slice(0, 200)}`)
  same('at first')
  check('answers: the first list', box().total === 3 && m.buttons('Not now').length === 2 && m.buttons('Allow for').length === 1 && m.buttons('Put off 1').length === 1 && m.buttons('History 1').length === 1 &&
    m.buttons('In progress 1').length === 1 && m.text().includes('CI passing'), m.text())
  check('answers: the chat list says what its repository has, and nothing of a merge that is over', badge.textContent === String(step.where.waiting) && step.where.waiting === 2, `${badge.textContent}|${step.where.waiting}`)
  const card = [...m.paneEl.querySelectorAll('.fm-card')].find(c => c.textContent.includes('Change 7'))
  ;[...card.querySelectorAll('button')].find(b => b.textContent === 'Not now').click()
  await sleep(50)
  const did = JSON.parse(kinds('did').slice(-1)[0] || '{}')
  check('answers: not now, of its row', did.action === 'later' && did.number === 7 && did.head === step.pipeline.items.find(i => i.target.number === 7).head, JSON.stringify(did))
  await go(1)
  same('put off')
  check('answers: put off', box().total === 2 && m.buttons('Put off 2').length === 1 && S.preview.noticed.length === 0, m.text())
  await go(2)
  same('put back')
  check('answers: put back is not news', box().total === 3 && S.preview.noticed.length === 0, JSON.stringify(S.preview.noticed))
  await go(3)
  same('with another commit')
  check('answers: another commit is', S.preview.noticed.length === 1, JSON.stringify(S.preview.noticed))
  roots.forEach(r => r.unmount())
  strip.remove(); badge.remove()
  host.state.focusedSessionId.set('chat-1')
  delete S.preview.where
  delete S.preview.read
  m.unmount()
}

;(async () => {
  for (const run of [restFailsAfterSuccess, goneAfterTwoOffs, countsWhatWaitsForAnOk, drawsWhatForemanDecides, saysThatNothingWaits, asksGitHubOnlyWhenLookedAt, offersTheReviewOnce, noticesOnlyWhatIsNew, readsForemansOwnAnswers, navigationWhileRefreshing, doubleSubmit, disposeAndRegisterAgain,
    chipBringsThePaneForward, renderErrorStaysInside, failedReviewWithoutBounce, stripShowsTheChatsCommand, commandsOfEachChat, comesForwardOnce, asksWhichRepository, saysWhereForemanActs, confirmsAMerge, goesOnWithoutTheReviewer, sayHowAnActionWent, readsAndWalks, settingsBadgesAndNotices]) {
    try {
      await run()
    } catch (err) {
      failures.push(`${run.name} threw: ${err && err.stack}`)
    }
  }
  check('no uncaught error anywhere', uncaught.length === 0, uncaught.join(' | '))
  if (failures.length) {
    console.log(failures.join('\n'))
    process.exit(1)
  }
  console.log('ok')
  process.exit(0)
})()
