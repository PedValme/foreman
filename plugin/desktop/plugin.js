// Foreman: the Desktop half. A pane that shows each change on Foreman's line, Gate -> Review -> Owner -> Merge, with
// a token at the station where the change is now, plus a status-bar chip ("Foreman · 2 waiting for you") and a strip
// above the chat box that shows the /foreman command this chat is waiting for, from Enter to its result.
//
// Disk plugin, loaded uncompiled: only @hermes/plugin-sdk, react and react/jsx-runtime resolve, so there is no JSX
// and no build step; this file is the source.
//
// Data: GET /api/plugins/foreman/pipeline (dashboard/plugin_api.py), through ctx.rest. It returns Foreman's own state
// file and nothing else. The commands come from `plugin.foreman.read` (`commands`), chat by chat, for the chat in focus
// and those with their strip on screen: Hermes says which ones this window may ask about. The panel refreshes
// on the `plugin.foreman.pipeline.updated` event, when a turn completes, and by polling: every 2 s while the pane is on
// screen, every 15 s while it is not (for the chip), never while the window is hidden. Every timer and listener goes through ctx, so it ends with the plugin. Those polls are of Foreman's
// own files: it asks GitHub what changed only when the pane comes on screen, at Refresh, and when a turn ends with the
// pane on screen (`read` with `look`).
//
// Whose turn a change is, and how many things wait for the person, is Foreman's to say (foreman/inbox.py): every number
// here is its number. The reading by stages below is for a Foreman from before it said so.
//
// Safety: titles, branch names, paths and event lines come from pull requests and the agent. They are rendered as
// React text only, never as HTML. A button asks Foreman (`plugin.foreman.act`, foreman/act.py) for one action from its
// closed list, with values, never a text to run; Foreman does what the same command does, with its own checks and
// confirmation, and the pane shows how it goes. Nothing here calls gh, git or the network, and nothing here decides.
//
// Robustness: every host call is wrapped (a host that lacks a member or throws changes nothing here), both
// contributions render inside their own error boundary (a bad snapshot shows a small "reload" card, never a throw into
// the app), a failing REST call keeps the last answer on screen ("reconnecting…"), and nothing writes after dispose.
import { atom, Button, host, PALETTE_AREA, PANES_AREA, STATUSBAR_AREAS, useValue } from '@hermes/plugin-sdk'
// What an older Desktop may lack is read from here: importing a name it does not export would lose the whole panel.
import * as sdk from '@hermes/plugin-sdk'
import { Component, useEffect, useId, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'foreman'
const PANE_ID = 'pane'
const PANE_KEY = `${ID}:${PANE_ID}` // the contribution-scoped id the host knows the pane by
const WIDE_ID = ID // the full-width tab's own id; Hermes knows its pane by the one below
const WIDE_KEY = `plugin-workspace:${WIDE_ID}`
const STYLE_ID = 'foreman-plugin-style'
const EVENT = `plugin.${ID}.pipeline.updated`
const POLL_VISIBLE_MS = 2000
const POLL_BACKGROUND_MS = 15000

// ─── tiny element helper (React.createElement's shape over jsx/jsxs) ──────────────────────────────────────────────

function h(type, props, ...children) {
  const p = props ? { ...props } : {}
  const key = p.key
  delete p.key
  const kids = children.filter(c => c !== null && c !== undefined && c !== false && c !== '')
  if (kids.length === 1) p.children = kids[0]
  else if (kids.length > 1) p.children = kids
  return kids.length > 1 ? jsxs(type, p, key) : jsx(type, p, key)
}

// A host call that may be missing on this desktop build or may throw: the fallback instead.
function safe(fn, fallback) {
  try {
    const v = fn()
    return v === undefined ? fallback : v
  } catch {
    return fallback
  }
}

const str = v => (typeof v === 'string' ? v : typeof v === 'number' && Number.isFinite(v) ? String(v) : '')

// ─── the model: where a change stands ─────────────────────────────────────────────────────────────────────────────

const STATIONS = ['gate', 'review', 'owner', 'merge']
const LABEL = { code: 'Agent', gate: 'Gate', review: 'Review', owner: 'Owner', merge: 'Merge' }
// Where the token sits: 0 is the coding side, 1..4 the stations.
const POSITION = { bounced: 0, gate: 1, review: 2, ready: 3, awaiting_owner: 3, rejected: 3, merged: 4 }
const WORDS = {
  gate: { pass: 'passed', fail: 'blocked', skipped: 'skipped', pending: 'waiting', active: 'checking' },
  review: { pass: 'passed', notes: 'notes', fail: 'failed', error: 'error', skipped: 'skipped', pending: 'waiting', active: 'reviewing' },
  owner: { approved: 'approved', rejected: 'rejected', skipped: 'skipped', pending: 'waiting', active: 'your call' },
  merge: { done: 'merged', refused: 'refused', skipped: 'skipped', pending: 'waiting', active: 'merging' }
}
const KIND = { pass: 'ok', approved: 'ok', done: 'ok', fail: 'bad', rejected: 'bad', refused: 'bad', notes: 'warn', error: 'error', skipped: 'skip' }
// What is not the person's turn: one folded line each, under what is.
const FOLDS = [
  { id: 'later', label: 'Put off' },
  { id: 'blocked', label: 'Blocked', note: 'the agent’s turn' },
  { id: 'moving', label: 'In progress' },
  { id: 'done', label: 'History' },
  { id: 'trials', label: 'Trials', note: 'not counted' }
]
const HISTORY_STEP = 20
// Foreman says whose turn a change is (foreman/inbox.py: `view`, `why`, `later`, `trials`); the panel only draws it.
const GROUP_OF = new Map([['yours', 'owner'], ['blocked', 'blocked'], ['moving', 'moving'], ['history', 'done']])
const placed = item => GROUP_OF.has(item.view)
const WHY_PILL = new Map([['ready', 'Ready for you'], ['question', 'Asks to merge'], ['stuck', 'The agent is stuck'], ['gate', 'Blocked at the gate'],
  ['review', 'Review failed'], ['conflicts', 'Conflicts'], ['rejected', 'Rejected'], ['draft', 'Draft'], ['waits', 'Waits at the gate'],
  ['not_inspected', 'Not inspected yet'], ['not_checked', 'Not checked on GitHub'], ['merged', 'Merged'], ['closed', 'Closed'], ['gone', 'Branch gone'],
  ['left', 'Not followed'], ['fork', 'From a fork']])
const WHY_YOURS = new Map([['question', 'A merge waits for you to confirm it, in the chat that asked for it.'], ['stuck', 'The agent could not get past the review by itself.']])

function stationsOf(item) {
  const out = {}
  for (const s of Array.isArray(item.stages) ? item.stages : []) if (s && STATIONS.includes(s.name)) out[s.name] = s
  for (const name of STATIONS) out[name] = out[name] || { name, status: 'pending', detail: '' }
  // Ready is said only by a scan of the whole change as it is now: what an earlier, partial one left here is not news.
  if (item.view === 'yours' && item.why === 'ready' && out.gate.status !== 'pass') out.gate = { name: 'gate', status: 'pass', detail: '' }
  if (item.stage === 'merged' && out.merge.status === 'pending') out.merge = { ...out.merge, status: 'done' }
  return out
}

function groupOf(item, st) {
  if (placed(item) && item.trials === true) return 'trials'
  if (placed(item)) return item.view === 'yours' && item.later === true ? 'later' : GROUP_OF.get(item.view)
  // An older Foreman, which does not say it: what its stages say.
  if (item.stage === 'merged' || item.stage === 'rejected') return 'done'
  if (item.stage === 'ready' || item.stage === 'awaiting_owner') return 'owner'
  if (item.stage === 'bounced') return 'blocked'
  if (item.stage === 'gate' && st.gate.status === 'fail') return 'blocked'
  if (item.stage === 'review' && (st.review.status === 'fail' || st.review.status === 'error')) return 'blocked'
  return 'moving'
}

function toneOf(item, group) {
  if (group === 'later' || group === 'trials') return 'rejected'
  if (placed(item) && group === 'done') return item.why === 'merged' ? 'merged' : 'rejected'
  if (placed(item) && group === 'owner') return 'owner'
  if (item.stage === 'merged') return 'merged'
  if (item.stage === 'rejected') return 'rejected'
  if (item.stage === 'bounced') return 'bounced'
  return group
}

function bounceText(item) {
  const n = Number.isInteger(item.bounces) ? item.bounces : 0
  return Number.isInteger(item.max_bounces) ? `${n}/${item.max_bounces}` : `${n}`
}

function pillText(item, st) {
  if (placed(item)) {
    if (groupOf(item, st) === 'later') return 'Put off'
    if (item.why === 'branch' && (item.stage === 'ready' || item.stage === 'awaiting_owner')) return 'No pull request yet'
    if (WHY_PILL.has(item.why) && !(item.stage === 'bounced' && item.view === 'blocked' && item.why === 'review')) return WHY_PILL.get(item.why)
  }
  switch (item.stage) {
    case 'gate': return st.gate.status === 'fail' ? 'Blocked at the gate' : 'At the gate'
    case 'review':
      if (st.review.status === 'fail') return 'Review failed'
      if (st.review.status === 'error') return 'Review error'
      return 'In review'
    case 'bounced': return `Bounced back · ${bounceText(item)}`
    case 'ready': return 'Ready for you'
    case 'awaiting_owner': return 'Waiting for you'
    case 'merged': return 'Merged'
    case 'rejected': return 'Rejected'
    default: return item.stage
  }
}

function refOf(item) {
  const t = item.target || {}
  if (t.kind === 'pr' && Number.isInteger(t.number)) return `#${t.number}`
  return t.branch || ''
}

function titleOf(item) {
  const t = item.target || {}
  return t.title || t.branch || item.id
}

// The reader (dashboard/plugin_api.py) already validates every field; this keeps the panel from throwing on anything
// that still slips through (a newer or hand-edited state file): strings stay strings, lists stay lists.
// A review that failed with no bounce counted (a merge-time review, or a state file written before Foreman stopped
// calling that a bounce) is not "bounced back": it reads as the failed review it is, at the Review station.
function shapeOf(raw, i) {
  const item = raw && typeof raw === 'object' ? raw : {}
  const bounces = Number.isInteger(item.bounces) && item.bounces > 0 ? item.bounces : 0
  let stage = item.stage === 'bounced' && !bounces ? 'review' : str(item.stage) || 'gate'
  // The token stands where the change is now, though its stage was written for an earlier commit or before GitHub answered.
  if (item.view === 'history' && item.why === 'merged') stage = 'merged'
  if (item.view === 'yours' && (item.why === 'ready' || item.why === 'question') && (stage === 'gate' || stage === 'bounced')) stage = 'awaiting_owner'
  const t = item.target && typeof item.target === 'object' ? item.target : {}
  return {
    ...item,
    id: str(item.id) || `item-${i}`,
    repo: str(item.repo),
    ci: str(item.ci),
    said: str(item.said),
    at: str(item.at) || str(item.updated),
    stage,
    bounces,
    updated: str(item.updated),
    target: { ...t, title: str(t.title), branch: str(t.branch), url: str(t.url) || null },
    stages: Array.isArray(item.stages) ? item.stages.filter(s => s && typeof s === 'object')
      .map(s => ({ ...s, detail: str(s.detail), model: str(s.model) })) : [],
    events: Array.isArray(item.events) ? item.events.filter(e => e && typeof e === 'object')
      .map(e => ({ at: str(e.at), text: str(e.text) })) : []
  }
}

function sortItems(items) {
  const rank = { owner: 0, blocked: 1, moving: 2, later: 3, done: 4, trials: 5 }
  return items
    .map(shapeOf)
    .map(item => {
      const st = stationsOf(item)
      const group = groupOf(item, st)
      return { item, st, group, tone: toneOf(item, group) }
    })
    .sort((a, b) => rank[a.group] - rank[b.group] || String(b.item.at || '').localeCompare(String(a.item.at || '')))
}

function countsOf(items) {
  const c = { owner: 0, blocked: 0, moving: 0, later: 0, done: 0, trials: 0 }
  for (const row of sortItems(items)) c[row.group] += 1
  return c
}

// Foreman's own count of what waits for the person, the same number in every place that says one; null from an older
// Foreman, and then each place counts what it can see.
function boxOf(state) {
  const box = state.snapshot && state.snapshot.inbox
  if (!box || typeof box !== 'object' || !Number.isInteger(box.total) || box.total < 0 || !str(box.sentence)) return null
  const n = view => (box.counts && Number.isInteger(box.counts[view]) ? box.counts[view] : 0)
  return { total: box.total, sentence: str(box.sentence), headline: str(box.headline) || str(box.sentence), detail: str(box.headline) ? str(box.detail) : '', certain: box.certain === true, problem: str(box.problem),
    counts: { owner: box.total, blocked: n('blocked'), moving: n('moving'), later: n('later'), done: n('history'), trials: n('trials') }, yours: n('yours'),
    unchecked: listOf(box.unchecked).map(u => ({ repo: str(u.repo), why: str(u.why), missing: u.missing === true })).filter(u => u.repo) }
}

const itemsOf = state => (state.snapshot && Array.isArray(state.snapshot.items) ? state.snapshot.items : [])
const sameRepo = (a, b) => str(a).toLowerCase() === str(b).toLowerCase()
// The card of a pull request, by its repository's name and its number.
const cardOn = (items, slug, number) => (str(slug) && items.find(i => i && i.target && i.target.kind === 'pr' && i.target.number === number && sameRepo(i.repo, slug))) || null
// What the card says of whose turn it is, laid over what a read says of the same change.
const placeFrom = card => (card && placed(card) ? { view: card.view, why: card.why, later: card.later } : {})

function summaryText(c) {
  const parts = []
  if (c.owner) parts.push(`${c.owner} waiting for you`)
  if (c.blocked) parts.push(`${c.blocked} blocked`)
  if (c.moving) parts.push(`${c.moving} in progress`)
  if (!parts.length && c.done) parts.push(`${c.done} done`)
  return parts.join(' · ')
}

function ago(iso, now) {
  const t = Date.parse(iso || '')
  if (!Number.isFinite(t)) return ''
  const s = Math.max(0, Math.round((now - t) / 1000))
  if (s < 45) return 'just now'
  const m = Math.round(s / 60)
  if (m < 60) return `${m}m ago`
  const hr = Math.round(m / 60)
  if (hr < 24) return `${hr}h ago`
  return `${Math.round(hr / 24)}d ago`
}

// ─── commands: the same text a person types ───────────────────────────────────────────────────────────────────────

const SAFE_BRANCH = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/

// The argument a Foreman command takes for this change: a PR number, or a branch name that cannot carry anything else.
function argOf(item) {
  const t = item.target || {}
  if (t.kind === 'pr' && Number.isInteger(t.number) && t.number > 0) return String(t.number)
  if (t.kind === 'branch' && typeof t.branch === 'string' && SAFE_BRANCH.test(t.branch) && !t.branch.includes('..') &&
      !/^#?\d+$/.test(t.branch)) return t.branch // all digits would read as a PR number
  return null
}

const SAFE_REPO = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/

// A Foreman command acts on the chat's repository unless it names one with `--repo owner/name` (which Foreman accepts
// only for a repository it already knows on this machine), so each names its card's. Without a usable repository name
// and with several repositories on the line, no command is offered rather than one that could reach the wrong one.
function actionsOf(item, st, group, oneRepo) {
  const repo = typeof item.repo === 'string' && SAFE_REPO.test(item.repo) && !item.repo.includes('..') ? item.repo : null
  const arg = repo || oneRepo ? argOf(item) : null
  const where = repo ? ` --repo ${repo}` : ''
  const isPr = (item.target || {}).kind === 'pr'
  const change = isPr ? { number: Number(arg) } : { branch: arg }
  const out = []
  if (arg && group === 'owner' && isPr) {
    out.push({ id: 'merge', label: `Merge ${refOf(item)}`, command: `/foreman merge ${arg}${where}`, act: { action: 'merge', ...change, repo }, primary: true,
      hint: 'Foreman checks it with git and GitHub; then you confirm the exact commit.' })
    out.push({ id: 'reject', label: 'Reject…', command: `/foreman reject ${arg}${where}`, mode: 'draft', form: true,
      hint: 'Shows the comment first: add a note, and close the pull request or not.' })
    // Held to the commit of the very row that is drawn: one read at another moment could be of a commit not shown.
    const head = /^[0-9a-f]{40}$/.test(str(item.head)) ? item.head : null
    if (item.why === 'ready' && repo && head) {
      out.push({ id: 'later', label: 'Not now', command: `/foreman later ${arg}${where}`, act: { action: 'later', ...change, repo, head }, puts: true,
        hint: 'Takes it out of what waits for you until the pull request changes. Nothing changes on GitHub.' })
    }
  } else if (group === 'later') {
    if (arg && isPr && repo) {
      out.push({ id: 'now', label: 'Put back', command: `/foreman later ${arg} --undo${where}`, act: { action: 'now', ...change, repo, head: str(item.head) }, puts: false,
        hint: 'It waits for you again.' })
    }
  } else if (arg && group === 'owner') { // a branch whose agent is stuck: what it says, and another review when that one failed
    out.push({ id: 'verdict', label: 'Show verdict', command: `/foreman verdict ${arg}${where}`, act: { action: 'verdict', ...change, repo },
      hint: 'Read-only: CLEAN or BLOCKED, with the reasons and the exact line.' })
    if (item.stage === 'review' && st.review.status === 'error') {
      // fresh: a review that failed twice is not tried again without it.
      out.push({ id: 'review', label: 'Review again', command: `/foreman review ${arg} --fresh${where}`, act: { action: 'review', ...change, repo, fresh: true },
        hint: 'A second model reads the change; it spends model tokens.' })
    }
  }
  return out
}

function notify(message) {
  safe(() => host.notify({ kind: 'info', title: 'Foreman', message }), null)
}

// ─── commands under way: what a chat is waiting for ───────────────────────────────────────────────────────────────

const RUN_ID = /^[0-9a-f]{12}$/
const RUN_WORDS = { choose: 'needs an answer', confirm: 'waits for you', done: 'finished', failed: 'failed', interrupted: 'interrupted' }

// The day's commands of the chats on screen, as the backend reports them (foreman/panel_api.py). `read`: the chat has the
// result, or the person opened or dismissed it in this window; until then it stays above the chat box.
const $seen = atom([])
// What was started from this window's buttons: its result opens by itself in the pane.
const $started = atom([])
// The repository picked from the menu: when it went well the pane already shows it, so its result is not news.
const $quiet = atom([])
// What went well and is seen where it was pressed: a repository picked, a setting changed. Anything else is news.
const SETTLED = /^Foreman(: (pinned |automatic review is now |a change now goes back |notifications are |allowed |you did not allow |you stopped following |\S+ is (for trials now|like any other repository again))| verdict for .*: NEEDS YOUR OK)/
// Of those, what is said once in passing: the finding it was about is gone from where it was pressed.
const DECIDED = /^Foreman: (allowed |you did not allow )/
// «Not now» and «Put back», by command: { [run id]: { id: the card, off, ref } }. It went well when the card says so.
const $puts = atom({})
// What the person opened and has not hidden: it is read, and stays where they are reading it.
const $reading = atom([])
const markSeen = id => { if (!$seen.get().includes(id)) $seen.set([...$seen.get(), id].slice(-100)) }

// A merge to confirm: nothing to press without its number and its whole commit.
function cardOf(raw) {
  if (!raw || typeof raw !== 'object' || !Number.isInteger(raw.number) || raw.number < 1 || !/^[0-9a-f]{40}$/.test(str(raw.head))) return null
  const list = v => (Array.isArray(v) ? v.map(str).filter(Boolean) : [])
  return { number: raw.number, head: raw.head, repo: str(raw.repo), title: str(raw.title), base: str(raw.base), method: str(raw.method),
    ci: str(raw.ci), closes: list(raw.closes), notes: list(raw.notes), unreviewed: str(raw.unreviewed), late: str(raw.late), review: cardReview(raw.review) }
}

// What the card says of the stored review; null from a Foreman before it did: then `notes` and `unreviewed` are what there is.
function cardReview(raw) {
  if (!raw || typeof raw !== 'object' || !['passed', 'none', 'failed', 'blocked', 'unread'].includes(raw.state)) return null
  return { state: raw.state, all: raw.all === true, line: str(raw.line), notes: Array.isArray(raw.notes) ? raw.notes.map(str).filter(Boolean) : [], can: raw.can === true, first: raw.first === true,
    findings: (Array.isArray(raw.findings) ? raw.findings : []).filter(f => f && typeof f === 'object') }
}

// The pull request a review was of, to go on with it from its result.
function thenOf(raw) {
  if (!raw || typeof raw !== 'object' || !Number.isInteger(raw.number) || raw.number < 1 || !str(raw.path)) return null
  return { number: raw.number, path: raw.path, repo: str(raw.repo), blocked: raw.blocked === true }
}

const canAsk = () => typeof host.request === 'function'
// The chats whose strip is on screen, one entry per strip.
const $strips = atom([])
// The chats whose commands are asked for: the one in focus, first, and those with their strip on screen.
const chatsOnScreen = () => [...new Set([str(hostState('focusedSessionId').get()), ...$strips.get()])].filter(Boolean)

// What was answered for each chat (`state.runs`), as one list. `chats`: those it was answered for, so whose it is.
function runsOf(state, seen = []) {
  if (!state.snapshot) return []
  const all = new Map()
  for (const [sid, { list, at }] of Object.entries(state.runs || {})) {
    for (const r of list) {
      if (!r || typeof r !== 'object') continue
      const known = all.get(r.id)
      if (known) known.chats.push(sid)
      else all.set(r.id, { ...r, chats: [sid], at })
    }
  }
  return [...all.values()]
    .filter(r => RUN_ID.test(str(r.id)) && str(r.command) && (r.state === 'running' || r.state in RUN_WORDS))
    .map(r => ({ id: r.id, chats: r.chats, at: r.at, command: str(r.command), state: r.state, headline: str(r.headline), output: str(r.output), cut: r.cut === true,
      options: r.state === 'choose' && Array.isArray(r.options) ? r.options.map(str) : [],
      card: r.state === 'confirm' ? cardOf(r.card) : null,
      then: r.state === 'done' ? thenOf(r.then) : null,
      read: r.state !== 'running' && (r.read === true || seen.includes(r.id)),
      elapsed: Number.isFinite(r.elapsed) && r.elapsed > 0 ? r.elapsed : 0 }))
}

const isQuestion = run => run.state === 'choose' || run.state === 'confirm'
// A question dismissed above the chat box still waits, and Foreman counts it: the pane goes on showing it.
function openSeen(state, seen) {
  if (!boxOf(state)) return seen
  const open = runsOf(state).filter(isQuestion).map(r => r.id)
  return seen.filter(id => !open.includes(id))
}

function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

// Put the command where the person can send it, and never move them anywhere: host.composer answers only for a chat
// box that is on screen (it never navigates), so when none is (a page such as Capabilities fills the main area) a
// command that runs goes to the clipboard with a toast; a command to finish by hand goes into the chat box draft.
async function sendCommand(ctx, action, sessionId = null) {
  const composer = safe(() => host.composer, null)
  const call = async (name, ...args) => {
    try {
      return composer && typeof composer[name] === 'function' ? await composer[name](...args) : undefined
    } catch {
      return undefined
    }
  }
  // A second click on the same command within a moment is the same intent, not a second command.
  const now = Date.now()
  if (now - (recentClicks.get(action.command) || 0) < REPEAT_MS) return
  recentClicks.set(action.command, now)
  if (action.mode === 'submit') {
    if ((await call('submit', sessionId, action.command)) === true) return
    // No chat box on screen. The draft door could land in a chat kept hidden behind the page, so the clipboard.
  } else {
    const draft = await call('getDraft', null)
    // Never overwrite what the person is typing.
    if (!(typeof draft === 'string' && draft.trim()) && (await call('setDraft', null, `${action.command} `)) === true) {
      await call('focus', null)
      return
    }
  }
  let copied = false
  try {
    copied = (await ctx.os?.writeClipboard?.(action.command)) === true
  } catch {
    copied = false
  }
  notify(copied ? `No chat on screen: copied ${action.command}. Open a chat and paste it.` : `Type ${action.command} in a chat.`)
}

// Do it: Foreman starts the action and answers at once; how it goes, and its result, are in the pane. The action
// belongs to a chat (Hermes checks that this window may act on it), on screen or not. Where there is none, or on a
// desktop without plugin methods, the command itself is what is left.
async function perform(ctx, action, sessionId = null) {
  const sid = sessionId || str(hostState('focusedSessionId').get())
  if (!sid || typeof host.request !== 'function') return sendCommand(ctx, { ...action, mode: 'submit' }, sessionId)
  const key = JSON.stringify([sid, action.act])
  const at = Date.now()
  if (at - (recentClicks.get(key) || 0) < REPEAT_MS) return
  recentClicks.set(key, at)
  const ask = asks.get(sid) || {}
  asks.set(sid, ask)
  let cwd = ''
  try {
    cwd = await folderOf(sid, ask)
  } catch {
    cwd = '' // Foreman then knows only what was chosen for this chat
  }
  let answer
  try {
    answer = await host.request(`plugin.${ID}.act`, { ...action.act, session_id: sid, cwd }, 15000)
  } catch (err) {
    const code = err && err.code
    // Hermes or Foreman without this method (an older one, or not reloaded yet): the command is what is left.
    // Not for a form: the command would post something else than what it shows.
    if (code === -32601 && action.form) return notify(`Foreman is not answering in this Hermes yet, so ${action.command} did not start. Try again in a moment.`)
    if (code === -32601) return sendCommand(ctx, { ...action, mode: 'submit' }, sid)
    // A refusal of Hermes's own comes before Foreman is asked.
    if (typeof code === 'number' && (err.data && err.data.reason) !== 'plugin_rpc_failed') {
      return notify(`Hermes refused ${action.command} for this chat, so it did not start.`)
    }
    // It may have started: never "nothing happened", and never sent again by itself.
    return notify(`No answer about ${action.command}. Look at Foreman’s pane before you try again.`)
  }
  const id = answer && str(answer.id)
  if (!RUN_ID.test(id)) return notify((answer && str(answer.refused)) || `Foreman did not start ${action.command}.`)
  if (action.quiet) $quiet.set([...$quiet.get(), id].slice(-20))
  $started.set([...$started.get(), id].slice(-50))
  return id
}

const REPEAT_MS = 1500
const recentClicks = new Map()

// ─── data: one store, one poller ──────────────────────────────────────────────────────────────────────────────────

function describeError(err) {
  const text = String((err && (err.message || err.statusText)) || err || '')
  if (/\b404\b|not found|not enabled/i.test(text)) return { kind: 'off', text }
  return { kind: 'down', text }
}

// Is the pane on screen? host.paneVisibility is a memoized atom per pane id (safe to keep for the plugin's life); an
// older desktop without it, or one that throws, counts as "on screen" so polling never stops.
function paneAtom(key = PANE_KEY) {
  return safe(() => (typeof host.paneVisibility === 'function' ? host.paneVisibility(key) : null), null)
}

function paneOnScreen(visible) {
  return visible ? safe(() => visible.get() === true, true) : true
}

function startData(ctx, store) {
  let last = null
  let inflight = null
  let cancel = null
  let offs = 0 // answers in a row that said Foreman is not there
  // A poll can still be in flight when the plugin is disabled or reloaded: nothing may write or re-arm after that.
  let disposed = false
  const visible = paneAtom()
  const wide = paneAtom(WIDE_KEY)
  const put = value => { if (!disposed) store.set({ runs: store.get().runs, ...value }) }

  // Only the chats on screen keep an answer: one that comes after the person left its chat is dropped. A chat that did
  // not answer now keeps what it said last.
  const keep = (sid, list) => {
    const was = store.get().runs || {}
    const runs = {}
    for (const chat of chatsOnScreen()) {
      const key = chat === sid && list ? JSON.stringify(list) : null
      if (key !== null && !(was[chat] && was[chat].key === key)) runs[chat] = { list, key, at: Date.now() }
      else if (was[chat]) runs[chat] = was[chat]
      else if (chat === sid) runs[chat] = { list: [], key: '', at: 0, failed: true }
    }
    const chats = Object.keys(runs)
    if (chats.length !== Object.keys(was).length || chats.some(chat => runs[chat] !== was[chat])) put({ ...store.get(), runs })
  }
  const asking = new Map() // chat -> { again }: one question at a time for each
  const askCommands = sid => {
    if (asking.has(sid)) {
      asking.get(sid).again = true
      return
    }
    const ask = { again: false }
    asking.set(sid, ask)
    ;(async () => {
      let list = null
      try {
        const answer = await host.request(`plugin.${ID}.read`, { what: 'commands', session_id: sid }, 8000)
        list = answer && answer.off ? [] : answer && Array.isArray(answer.commands) ? answer.commands : null
      } catch {
        list = null
      }
      asking.delete(sid)
      if (disposed) return
      keep(sid, list)
      if (ask.again && chatsOnScreen().includes(sid)) askCommands(sid)
    })()
  }
  const askChats = () => { if (!disposed && canAsk()) chatsOnScreen().forEach(askCommands) }

  const refresh = () => {
    askChats()
    if (inflight) return inflight
    inflight = (async () => {
      try {
        if (typeof ctx.rest !== 'function') throw new Error('not enabled: this desktop has no plugin REST')
        const snapshot = await ctx.rest('/pipeline')
        offs = 0
        const key = JSON.stringify(snapshot)
        if (key !== last || store.get().phase !== 'ready' || store.get().error) {
          last = key
          put({ phase: 'ready', snapshot: snapshot && Array.isArray(snapshot.items) ? snapshot : { items: [] }, error: null, at: Date.now() })
        }
      } catch (err) {
        // A profile or connection switch, a gateway restart, a 401 while a grant is re-minted: keep the last answer
        // on screen ("reconnecting…") and let the next poll recover. Not when Foreman is not there, said twice in a row:
        // the profile changed to one without it, or it was turned off, and what is on screen is no longer its to act on.
        const prev = store.get()
        const error = describeError(err)
        offs = error.kind === 'off' ? offs + 1 : 0
        const snapshot = offs > 1 ? null : prev.snapshot
        put({ phase: snapshot ? 'ready' : 'error', snapshot, error, at: prev.at })
      } finally {
        inflight = null
      }
    })()
    return inflight
  }

  safe(() => ctx.onDispose(() => { disposed = true; safe(() => cancel?.(), null) }), null)
  const schedule = () => {
    if (disposed) return
    safe(() => cancel?.(), null)
    const ms = paneOnScreen(visible) || (wide && $wideOpen.get() && paneOnScreen(wide)) ? POLL_VISIBLE_MS : POLL_BACKGROUND_MS
    cancel = safe(() => ctx.setTimeout(tick, ms), null)
  }
  const tick = async () => {
    if (disposed) return
    if (typeof document === 'undefined' || !document.hidden) await refresh()
    schedule()
  }
  const wake = () => { if (!disposed) void refresh().then(schedule) }

  safe(() => ctx.onEvent(EVENT, () => { $changed.set($changed.get() + 1); void refresh() }), null)
  safe(() => ctx.onEvent('session.info', event => moved(event)), null)
  // The agent may have moved to another folder in its turn.
  safe(() => ctx.onEvent('message.complete', () => { lookAgain(); void refresh() }), null)
  if (typeof document !== 'undefined') {
    safe(() => ctx.addEventListener(document, 'visibilitychange', () => { if (!document.hidden) { lookAgain(); wake() } }), null)
  }
  for (const pane of [visible, wide, $wideOpen]) {
    if (!pane || typeof pane.listen !== 'function') continue
    const stop = safe(() => pane.listen(on => { if (on) wake() }), null)
    if (typeof stop === 'function') safe(() => ctx.onDispose(stop), null)
  }
  for (const chats of [hostState('focusedSessionId'), $strips]) { // another chat on screen: its commands, not the last one's
    const stop = safe(() => chats.listen(() => { keep('', null); askChats() }), null)
    if (typeof stop === 'function') safe(() => ctx.onDispose(stop), null)
  }
  void tick()
  return refresh
}

// Bring the pane into view: host.revealPane (desktop 0.23+, the same reveal the app's own toggles use) fronts the
// tab, opens its side, restores its zone and puts a closed pane back. It never toggles anything closed. On a desktop
// without it, say where the pane is instead of guessing with a sidebar toggle (view.toggleRightSidebar is the file
// browser's ⌘J and acts on whichever column sits outermost on the right, not on this pane).
const WHERE = 'Open the right side (Ctrl+J, ⌘J on a Mac) and pick the Foreman tab; if its zone is folded, click the ' +
  'rail. No tab? Hermes Market → Installed, Foreman: turn its switch off and on (in the classic layout, Capabilities → Plugins, its Desktop switch).'

function reveal(ctx) {
  const wide = paneAtom(WIDE_KEY)
  if (wide && $wideOpen.get() && paneOnScreen(wide)) return // it is in front already, at full width
  const visible = paneAtom()
  if (visible && paneOnScreen(visible)) return
  const revealed = safe(() => {
    if (typeof host.revealPane !== 'function') return false
    host.revealPane(PANE_KEY)
    return true
  }, false)
  if (!revealed) return notify(`Foreman’s pane is not on screen. ${WHERE}`)
  safe(() => ctx.setTimeout(() => {
    if (visible && !paneOnScreen(visible)) notify(`Foreman could not bring its pane forward. ${WHERE}`)
  }, 300), null)
}

// ─── hooks ────────────────────────────────────────────────────────────────────────────────────────────────────────

function useReducedMotion() {
  const query = '(prefers-reduced-motion: reduce)'
  const [reduced, setReduced] = useState(() => typeof matchMedia === 'function' && matchMedia(query).matches)
  useEffect(() => {
    if (typeof matchMedia !== 'function') return undefined
    const mq = matchMedia(query)
    const on = () => setReduced(mq.matches)
    on()
    mq.addEventListener?.('change', on)
    return () => mq.removeEventListener?.('change', on)
  }, [])
  return reduced
}

function useNow(ms) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms)
    return () => clearInterval(t)
  }, [ms])
  return now
}

// ─── glyphs (inline SVG, drawn in currentColor) ───────────────────────────────────────────────────────────────────

const PATHS = {
  check: ['M3.5 8.4l2.9 2.9 6.1-6.6'],
  x: ['M4.6 4.6l6.8 6.8', 'M11.4 4.6l-6.8 6.8'],
  bang: ['M8 3.8v5', 'M8 11.6v.4'],
  warn: ['M8 2.6l5.8 10.2H2.2z', 'M8 6.6v2.8', 'M8 11v.3'],
  minus: ['M4.4 8h7.2'],
  question: ['M6 6.1a2 2 0 1 1 2.9 1.8c-.6.3-.9.7-.9 1.3v.4', 'M8 11.5v.3'],
  code: ['M6 4.8L2.8 8 6 11.2', 'M10 4.8L13.2 8 10 11.2'],
  gate: ['M8 1.9l5 2v3.7c0 3-2.1 5.3-5 6.5-2.9-1.2-5-3.5-5-6.5V3.9z'],
  review: ['M1.6 8s2.4-4.3 6.4-4.3S14.4 8 14.4 8s-2.4 4.3-6.4 4.3S1.6 8 1.6 8z', 'M8 9.8a1.8 1.8 0 1 0 0-3.6 1.8 1.8 0 0 0 0 3.6z'],
  owner: ['M8 7.6a2.4 2.4 0 1 0 0-4.8 2.4 2.4 0 0 0 0 4.8z', 'M3.4 13.4c.7-2.4 2.5-3.6 4.6-3.6s3.9 1.2 4.6 3.6'],
  merge: ['M4.5 6.2a1.9 1.9 0 1 0 0-3.8 1.9 1.9 0 0 0 0 3.8z', 'M11.5 13.6a1.9 1.9 0 1 0 0-3.8 1.9 1.9 0 0 0 0 3.8z',
    'M4.5 14V6.2', 'M4.5 6.2a5.5 5.5 0 0 0 5.1 5.5'],
  back: ['M6 3.6L2.8 6.6 6 9.6', 'M3 6.6h6.4a3.6 3.6 0 0 1 0 7.2H7']
}

function Glyph({ name, size = 14 }) {
  return h('svg', { className: 'fm-glyph', width: size, height: size, viewBox: '0 0 16 16', fill: 'none', stroke: 'currentColor',
    strokeWidth: 1.6, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true, focusable: 'false' },
  (PATHS[name] || PATHS.question).map((d, i) => h('path', { key: i, d })))
}

// ─── the line ─────────────────────────────────────────────────────────────────────────────────────────────────────

function stationView(name, station, active) {
  const status = station.status
  const words = WORDS[name]
  if (status === 'pending' || status === undefined) {
    return { kind: active ? 'active' : 'idle', glyph: name, word: active ? words.active : words.pending }
  }
  if (status === null || !(status in words)) return { kind: 'unknown', glyph: 'question', word: 'unknown' }
  const kind = KIND[status] || 'idle'
  const glyph = { ok: 'check', bad: 'x', warn: 'bang', error: 'warn', skip: 'minus' }[kind] || name
  return { kind, glyph, word: words[status] }
}

function Station({ name, view, detail, active }) {
  const label = `${LABEL[name]}: ${view.word}`
  return h('div', { className: 'fm-st', role: 'listitem', tabIndex: 0, 'aria-label': detail ? `${label}. ${detail}` : label,
    title: detail || label, 'data-kind': view.kind, 'data-active': active ? 'true' : 'false' },
  h('span', { className: 'fm-dot' }, h(Glyph, { name: view.glyph })),
  h('span', { className: 'fm-st-name' }, LABEL[name]),
  h('span', { className: 'fm-st-word' }, view.word))
}

function Line({ item, st, tone }) {
  const pos = POSITION[item.stage] ?? 1
  const prev = useRef(pos)
  const dir = pos < prev.current ? 'back' : 'forward'
  useEffect(() => { prev.current = pos }, [pos])
  const bounced = item.stage === 'bounced'
  const segs = [0, 1, 2, 3].map(i => {
    let state = i < pos ? 'done' : 'todo'
    if (bounced && i < 2) state = 'bounce'
    return h('span', { key: i, className: 'fm-seg', 'data-s': state, style: { left: `${10 + i * 20}%` } })
  })
  const codeView = bounced
    ? { kind: 'warn', glyph: 'back', word: `fixing · ${bounceText(item)}` }
    : { kind: 'idle', glyph: 'code', word: item.bounces ? `${bounceText(item)} bounces` : 'coding' }
  const ref = refOf(item)
  return h('div', { className: 'fm-line' },
    h('span', { className: 'fm-track', 'aria-hidden': true }),
    segs,
    h('div', { className: 'fm-token', 'data-dir': dir, 'data-tone': tone, style: { '--fm-pos': pos }, 'aria-hidden': true },
      h('span', { className: 'fm-token-chip' }, bounced ? `↺ ${bounceText(item)}` : ref || '•'),
      h('span', { className: 'fm-token-tip' })),
    h('div', { className: 'fm-stations', role: 'list', 'aria-label': `Where ${ref || 'this change'} stands on the line` },
      h(Station, { key: 'code', name: 'code', view: codeView, active: bounced, detail: bounced ? `Bounced back to the agent (${bounceText(item)})` : '' }),
      STATIONS.map((name, i) => {
        const active = item.view !== 'history' && pos === i + 1 && (st[name].status === 'pending' || st[name].status === undefined)
        const view = stationView(name, st[name], active)
        return h(Station, { key: name, name, view, active, detail: st[name].detail || '' })
      })))
}

// ─── a card ───────────────────────────────────────────────────────────────────────────────────────────────────────

function Timeline({ events, now }) {
  const list = (Array.isArray(events) ? events : []).slice(-4).reverse()
  if (!list.length) return null
  return h('ol', { className: 'fm-events', 'aria-label': 'Latest events' },
    list.map((e, i) => h('li', { key: `${e.at || ''}-${i}`, className: 'fm-event' },
      h('span', { className: 'fm-event-at' }, ago(e.at, now) || '·'),
      h('span', { className: 'fm-event-text' }, e.text))))
}

// «Not now» and «Put back»: seen where they are pressed, so their result is not one more thing to read.
async function putOff(ctx, action, item) {
  const id = await perform(ctx, { ...action, quiet: true })
  if (id) $puts.set(Object.fromEntries([...Object.entries($puts.get()), [id, { id: item.id, off: action.puts, ref: refOf(item) }]].slice(-20)))
}

// What GitHub says of its checks: shown, never what decides.
const CI_TITLE = 'GitHub’s checks are shown; they do not decide whether it waits for you.'
const isFailing = item => /^CI failing/.test(item.ci)

// Why it waits for the person, when that is not just that it is ready, and checks that fail.
function Waits({ item }) {
  const why = WHY_YOURS.get(item.why)
  if (!why && !isFailing(item)) return null
  return h('div', { className: 'fm-waits-why' },
    why ? h('p', { className: 'fm-reason-why' }, why) : null,
    isFailing(item) ? h('p', { className: 'fm-confirm-warn', title: CI_TITLE }, `${item.ci}. You decide.`) : null)
}

function Actions({ ctx, item, st, group, oneRepo }) {
  const actions = actionsOf(item, st, group, oneRepo)
  const url = (item.target || {}).url
  const blind = !actions.length && !oneRepo && group !== 'done' && argOf(item)
  if (!actions.length && !url && !blind) return null
  const hint = blind ? 'Several repositories are on the line: pick this one in the chat with /foreman use, then run /foreman there.' : ''
  return h('div', { className: 'fm-actions-wrap' },
    h('div', { className: 'fm-actions' },
      actions.map(a => h(Button, {
        key: a.id, size: 'sm', variant: a.primary ? 'default' : 'outline',
        title: `${a.command} (${item.repo || 'this repository'}): ${a.hint}`,
        'aria-label': a.act || a.form ? `${a.label}, ${item.repo || 'this repository'}` : `${a.label}: puts ${a.command} in the chat box`,
        onClick: () => void ('puts' in a ? putOff(ctx, a, item) : a.act ? perform(ctx, a)
          : a.form && canRead() ? openChange(item.target.number, '', repoOf(item.repo, item.root), true) : sendCommand(ctx, a))
      }, a.label)),
      url && !canRead() ? h(Button, { key: 'open', size: 'sm', variant: 'ghost', title: url, 'aria-label': `Open ${refOf(item)} in the browser`,
        onClick: () => void Promise.resolve(safe(() => ctx.os.openExternal(url), null)).catch(() => null) }, 'Open ↗') : null),
    hint ? h('p', { className: 'fm-hint' }, hint) : null)
}

// One that waits for the person, whole, or one they put off. Where it stands on the line is in the change itself.
function Card({ ctx, row, oneRepo }) {
  const { item, st, group, tone } = row
  const titleId = useId() // the same card may be in the pane and at full width
  const ref = refOf(item)
  return h('article', { className: 'fm-card', 'data-tone': tone, 'data-compact': group === 'later' ? 'true' : 'false', 'aria-labelledby': titleId },
    h('div', { className: 'fm-meta' },
      h('span', { className: 'fm-repo', title: item.repo || '' }, item.repo || 'local repository'),
      ref ? h('span', { className: 'fm-ref', title: ref, 'data-pr': ref.startsWith('#') ? 'true' : 'false' }, ref) : null,
      placed(item) && item.why === 'ready' && group === 'owner' ? (item.ci && !isFailing(item) ? h('span', { className: 'fm-ci', title: CI_TITLE }, item.ci) : null)
        : h('span', { key: item.stage, className: 'fm-pill', 'data-tone': tone }, pillText(item, st))),
    h('h3', { id: titleId, className: 'fm-name', title: titleOf(item) },
      ref && str(hostState('focusedSessionId').get()) && typeof host.request === 'function'
        ? h('button', { type: 'button', className: 'fm-name-open', onClick: () => openChange((item.target || {}).number, (item.target || {}).branch, repoOf(item.repo, item.root)) }, titleOf(item))
        : titleOf(item)),
    group === 'owner' ? h(Waits, { item }) : null,
    h(Actions, { ctx, item, st, group, oneRepo }))
}

// One that does not: what it is and why it is there. Opening it has the rest.
function ChangeRow({ row, now }) {
  const { item, st, tone } = row
  const t = item.target
  const ref = refOf(item)
  const inside = [
    h('span', { key: 'meta', className: 'fm-meta' }, h('span', { className: 'fm-repo', title: item.repo }, item.repo || 'local repository'),
      ref ? h('span', { className: 'fm-ref', title: ref, 'data-pr': ref.startsWith('#') ? 'true' : 'false' }, ref) : null, h(Pill, { tone }, pillText(item, st))),
    t.title && t.title !== ref ? h('span', { key: 'title', className: 'fm-row-title', title: t.title }, t.title) : null,
    h('span', { key: 'why', className: 'fm-row-sub', title: item.said }, [capital(item.said), ago(item.at, now)].filter(Boolean).join(' · '))]
  return h('li', { 'data-tone': tone }, ref && canRead()
    ? h('button', { type: 'button', className: 'fm-row', onClick: () => openChange(t.number, t.branch, repoOf(item.repo, item.root)) }, inside)
    : h('div', { className: 'fm-row' }, inside))
}

// One folded line, how many it has, and what is under it.
function Fold({ label, count, note, open, onToggle }) {
  return h('button', { type: 'button', className: 'fm-fold', 'aria-expanded': open, onClick: onToggle },
    h('span', { className: 'fm-caret', 'data-open': open ? 'true' : 'false', 'aria-hidden': true }, '›'), h('span', null, label), ' ',
    h('span', { className: 'fm-fold-n' }, String(count)), note ? h('span', { className: 'fm-fold-note' }, note) : null)
}

// A repository GitHub did not answer for, and what the person can do. One it does not find may be deleted or out of their
// reach: only they know, so only they can leave it.
function Unanswered({ ctx, repo, why, missing, read, again }) {
  const held = read ? hold(read.pending, false) : null
  const act = SAFE_REPO.test(repo) && !repo.includes('..') ? { action: 'unfollow', repo } : null
  const said = /^gh\b/.test(why) ? why : capital(why) // the program's own name
  return h('article', { className: 'fm-box', 'aria-label': repo },
    h('div', { className: 'fm-meta' }, h('span', { className: 'fm-box-title', title: repo }, repo), h(Pill, { tone: 'bounced' }, missing ? 'Not found' : 'Not checked')),
    h('p', { className: 'fm-reason-why' }, missing ? `${said}: it may be deleted, or out of this login’s reach.` : `${said}. What is shown of it is the last that was known.`),
    h('div', { className: 'fm-actions' },
      missing && act ? h(Button, { size: 'sm', variant: 'outline', 'aria-label': `Stop following ${repo}`, onClick: () => void perform(ctx, { command: `/foreman unfollow ${repo}`, act, quiet: true }) }, 'Stop following') : null,
      read ? h(Button, { ...held, size: 'sm', variant: 'outline', 'aria-label': `Try ${repo} again`, onClick: () => { if (!read.pending) again() } }, 'Try again') : null),
    missing && act ? h('p', { className: 'fm-hint' }, 'Its changes go to the history. It is followed again when an agent works there. The gate does not change.') : null)
}

// Closed until the person opens it, and then as they left it.
function useFold(ctx, key) {
  const [open, setOpen] = useState(() => safe(() => ctx.storage.get(key, false), false) === true)
  return [open, () => {
    setOpen(!open)
    safe(() => ctx.storage.set(key, !open), null) // storage is a convenience
  }]
}

// The first line of the pane: Foreman's own sentence, what it says big and what it says small.
function FirstLine({ box, read, again }) {
  const held = read ? hold(read.pending, false) : null
  return h('div', { className: 'fm-first', role: 'group', 'aria-label': 'What waits for you', 'aria-live': 'polite' },
    h('p', { className: 'fm-first-line' }, box.headline),
    box.detail ? h('p', { className: 'fm-first-detail' }, capital(box.detail)) : null,
    read ? h('p', { className: 'fm-refresh', role: 'status' }, read.failed ? read.why || 'Foreman did not answer: this is what it knew.' : read.pending ? 'Asking GitHub…' : '',
      h('button', { type: 'button', ...held, className: `fm-run-show ${held.className || ''}`.trim(), onClick: () => { if (!read.pending) again() } }, 'Refresh')) : null)
}

// ─── the pane ─────────────────────────────────────────────────────────────────────────────────────────────────────

function MiniLine() {
  return h('div', { className: 'fm-mini', 'aria-hidden': true },
    STATIONS.map((name, i) => h('span', { key: name, className: 'fm-mini-st' },
      i ? h('span', { className: 'fm-mini-bar' }) : null,
      h('span', { className: 'fm-mini-dot' }, h(Glyph, { name, size: 12 })))))
}

const PROBLEMS = {
  unreadable: 'Foreman’s state file could not be read.',
  too_large: 'Foreman’s state file is larger than the panel reads.',
  unsupported: 'Foreman’s state file is from a newer version of Foreman.'
}

function Empty({ ctx, problem }) {
  if (PROBLEMS[problem]) { // never "nothing yet": what is on the line is not known
    return h('div', { className: 'fm-empty' },
      h('p', { className: 'fm-empty-title' }, PROBLEMS[problem]),
      h('p', { className: 'fm-empty-text' }, 'So it does not know what is on the line. It is written again on the next change.'))
  }
  return h('div', { className: 'fm-empty' },
    h(MiniLine, null),
    h('p', { className: 'fm-empty-title' }, 'No changes on the line yet'),
    h('p', { className: 'fm-empty-text' },
      'When the agent commits, opens a pull request or asks for a review, the change shows up here and moves Gate → Review → Owner → Merge. '),
    h('ol', { className: 'fm-guide', 'aria-label': 'How it works' },
      h('li', null, h('b', null, 'Work as always. '), 'Foreman stops a commit that skips or deletes tests, changes what the check runs or carries a secret, and tells the agent how to fix it.'),
      h('li', null, h('b', null, 'Answer what waits for you. '), 'It shows in For you: an exception the agent asks for, or a pull request that is ready.'),
      h('li', null, h('b', null, 'Merge or reject from here. '), 'A second model can review the change first, when you ask for it; that spends model tokens, and a merge never waits for it.')),
    h(Button, { size: 'sm', variant: 'outline', onClick: () => void perform(ctx, { command: '/foreman verdict', act: { action: 'verdict' } }) }, 'Check this branch'))
}

function Loading() {
  return h('div', { className: 'fm-loading', role: 'status', 'aria-label': 'Loading Foreman’s line' },
    [0, 1].map(i => h('div', { key: i, className: 'fm-skel' },
      h('span', { className: 'fm-skel-bar fm-skel-short' }),
      h('span', { className: 'fm-skel-bar' }),
      h('span', { className: 'fm-skel-line' }))))
}

function Failure({ error, onRetry }) {
  const off = error && error.kind === 'off'
  return h('div', { className: 'fm-empty', role: 'alert' },
    h('p', { className: 'fm-empty-title' }, off ? 'Foreman is not running for this profile' : 'Foreman’s line is unreachable'),
    h('p', { className: 'fm-empty-text' }, off
      ? 'Turn Foreman on in Hermes Market → Installed (in the classic layout, Capabilities → Plugins, the Agent column), then retry.'
      : 'The gateway did not answer. It may be restarting.'),
    h(Button, { size: 'sm', variant: 'outline', onClick: onRetry }, 'Retry'))
}

function Panel({ ctx, store, refresh, wide = false }) {
  const state = useValue(store)
  const reduced = useReducedMotion()
  const now = useNow(30000)
  const folds = { later: useFold(ctx, 'laterOpen'), blocked: useFold(ctx, 'blockedOpen'), moving: useFold(ctx, 'movingOpen'), done: useFold(ctx, 'historyOpen'), trials: useFold(ctx, 'trialsOpen') }
  const [historyShown, setHistoryShown] = useState(HISTORY_STEP)
  const items = itemsOf(state)
  const focused = useValue(hostState('focusedSessionId')) || null
  const where = useWhere(focused)
  // Every list is of every repository, as it is counted.
  const lined = sortItems(items)
  const box = boxOf(state)
  const counts = countsOf(items)
  const oneRepo = new Set(lined.map(r => r.item.repo)).size <= 1
  // Foreman is not running here: nothing it said before is drawn, in any view, and no button of it.
  const gone = state.phase === 'error' && Boolean(state.error) && state.error.kind === 'off'
  const scope = where && where.target ? where.target.path : ''
  const asker = (where || box) && !gone ? focused : null
  const waiting = useRead(asker, { what: 'waiting' }, scope, true, true)
  const allows = listOf(waiting.data && waiting.data.allows)
  const trialAllows = listOf(((waiting.data && waiting.data.lists) || {}).trials && waiting.data.lists.trials.allows)
  const askAgain = () => { waiting.again(); void refresh() }
  const okays = asksOf(state).length // the same findings, as the snapshot counts them: known without a chat, and sooner
  const asked = !okays || allows.length ? null : asker ? h(Note, { read: waiting, what: 'what waits for your OK' })
    : h('p', { className: 'fm-note' }, `${plural(okays, 'finding waits', 'findings wait')} for your OK. Open a chat that works in a folder to decide here, or type /foreman allow.`)
  const unanswered = (box ? box.unchecked : []).filter(u => u.missing || u.why !== 'not asked yet')
  let body
  if (state.phase === 'loading') body = h(Loading, null)
  else if (state.phase === 'error') body = h(Failure, { error: state.error, onRetry: () => void refresh() })
  else if (!lined.length && state.snapshot && PROBLEMS[state.snapshot.problem]) body = h(Empty, { ctx, problem: state.snapshot.problem })
  else if (!lined.length && !allows.length && !okays && !trialAllows.length && !unanswered.length) body = h(Empty, { ctx, problem: state.snapshot && state.snapshot.problem })
  else {
    const children = [asked && h('div', { key: 'asked' }, asked)]
    // Foreman counts every card; the list it sends has a limit.
    const more = (key, counted, list) => { if (counted > list.length) children.push(h('p', { key, className: 'fm-note' }, `and ${counted - list.length} more`)) }
    const yours = lined.filter(r => r.group === 'owner')
    for (const r of yours) children.push(h(Card, { key: r.item.id, ctx, row: r, oneRepo }))
    if (box) more('m-owner', box.yours, yours)
    const told = unanswered.filter(u => u.missing).concat(unanswered.filter(u => !u.missing)).slice(0, 3)
    for (const u of told) children.push(h(Unanswered, { key: `u-${u.repo}`, ctx, ...u, read: asker && typeof host.request === 'function' ? waiting : null, again: askAgain }))
    if (unanswered.length > told.length) children.push(h('p', { key: 'm-u', className: 'fm-note' }, `and ${unanswered.length - told.length} more repositories not checked`))
    children.push(h('div', { key: 'folds', className: 'fm-folds' }, FOLDS.map(({ id, label, note }) => {
      const list = lined.filter(r => r.group === id)
      const apart = id === 'trials' ? trialAllows : []
      const n = Math.max(list.length + apart.length, box ? box.counts[id] : 0)
      if (!n) return null
      const [open, toggle] = folds[id]
      const drawn = id === 'done' ? list.slice(0, historyShown) : list
      const left = n - drawn.length - apart.length
      return h('section', { key: id, 'aria-label': label },
        h(Fold, { label, count: n, note, open, onToggle: toggle }),
        open ? h('div', { className: 'fm-under' },
          h(Allows, { ctx, list: apart }),
          id === 'later' ? h('div', { className: 'fm-list' }, drawn.map(r => h(Card, { key: r.item.id, ctx, row: r, oneRepo })))
            : h('ul', { className: 'fm-rows' }, drawn.map(r => h(ChangeRow, { key: r.item.id, row: r, now }))),
          list.length > drawn.length ? h('button', { type: 'button', className: 'fm-run-show', onClick: () => setHistoryShown(historyShown + HISTORY_STEP) }, `Show ${Math.min(HISTORY_STEP, list.length - drawn.length)} more`)
            : left > 0 ? h('p', { className: 'fm-note' }, `and ${left} more`) : null) : null)
    })))
    body = h('div', { className: 'fm-list' }, children)
  }
  const ready = state.phase === 'ready'
  const seen = useValue($seen)
  const quiet = useValue($quiet)
  const puts = useValue($puts)
  const runs = runsOf(state, openSeen(state, seen))
  const putWell = r => puts[r.id] && lined.some(x => x.item.id === puts[r.id].id && (x.group === 'later') === puts[r.id].off)
  const settled = r => quiet.includes(r.id) && r.state === 'done' && (SETTLED.test(r.headline) || putWell(r))
  useEffect(() => {
    for (const r of runs.filter(settled)) {
      if ($seen.get().includes(r.id)) continue // read already, or said by the other view
      markSeen(r.id)
      if (putWell(r)) notify(puts[r.id].off ? `${puts[r.id].ref} is put off: it waits for you again when the pull request changes.` : `${puts[r.id].ref} waits for you again.`)
      if (DECIDED.test(r.headline)) notify(capital(r.headline.replace(/^Foreman: /, ''))) // the notice is titled Foreman
    }
  }, [state, quiet, puts])
  const all = runs.filter(r => r.read || !(settled(r) || (quiet.includes(r.id) && r.state === 'running' && !r.command.startsWith('/foreman verdict')))) // a check may take a while: that it works is seen
  const fresh = all.filter(r => !r.read)
  const held = useValue($reading)
  const view = useValue($view)
  const opened = useValue($open)
  const open = opened && opened.sid === focused ? opened : null // a change is open for its chat, not for another one
  const asking = fresh.filter(r => r.state === 'choose' || r.state === 'confirm').length
  const marked = gone ? 0 : allows.length || okays
  const forYou = box ? box.total : counts.owner + marked + asking
  const commands = list => (list.length ? h('div', { className: 'fm-runs', role: 'group', 'aria-label': 'Commands' },
    h('h2', { className: 'fm-group-label' }, 'Commands'),
    list.map(run => h(Run, { key: run.id, ctx, run, at: run.at, sessionId: null, pane: true }))) : null)
  const chat = where ? h(ThisChat, { ctx, state, where, sid: focused }) : null
  let shown
  // What this chat asked shows where it was asked: a merge's card, a result to read.
  const here = all.filter(r => r.chats.includes(focused))
  const ours = commands(here.filter(r => !r.read || held.includes(r.id)))
  const at = wide ? 'wide-' : ''
  const elsewhere = useWideShown() && !wide // the same thing twice, side by side, is only confusing
  const change = open && focused && !gone ? h(ChangeView, { key: JSON.stringify({ ...open, reject: undefined }), at, ctx, sid: focused, open, scope, items, current: where && where.target ? where.target.branch : '' }) : null
  if (gone) shown = h('div', { className: 'fm-view' }, body)
  else if (change && !wide) shown = h('div', { className: 'fm-view' }, ours, change)
  else if (view === 'repository') {
    shown = h('div', { className: 'fm-view' }, chat, ours,
      focused && scope ? h(RepositoryView, { key: scope, ctx, sid: focused, scope, items }) : h('p', { className: 'fm-note' }, focused ? 'Choose a repository to see its branch, pull requests and issues.' : 'Open a chat to see its repository.'))
  } else if (view === 'activity') {
    shown = h('div', { className: 'fm-view' }, commands([...here.filter(r => !r.read), ...here.filter(r => r.read)]) || h('p', { className: 'fm-note' },
      !canAsk() ? 'This Hermes Desktop cannot ask for a chat’s commands. What they answered is in their chat: type /foreman result there.'
        : !focused ? 'Open a chat to see what you asked Foreman in it.'
          : ((state.runs || {})[focused] || {}).failed ? 'Foreman did not answer about this chat’s commands. Type /foreman result in the chat to read the last one.'
            : 'What you ask Foreman today in this chat, here or with /foreman, stays in this list with its result. Another chat’s is in that chat.'))
  } else {
    // Which repository this chat acts on is above its chat box and in Repository; here, only when that needs the person.
    shown = h('div', { className: 'fm-view' }, focused ? h(Offer, { key: `offer-${focused}`, ctx, store, sid: focused }) : null, where && (!where.target || where.differs) ? chat : null, commands(all.filter(r => !r.read || held.includes(r.id))),
      allows.length ? h('div', { className: 'fm-list' }, h(Allows, { ctx, list: allows })) : null,
      body)
  }
  if (elsewhere) {
    return h('div', { className: 'fm' }, h('div', { className: 'fm-empty' },
      h('p', { className: 'fm-empty-title' }, 'Foreman is open in the main area'),
      h('p', { className: 'fm-empty-text' }, 'There, what you open shows beside the list. This pane comes back when you close that tab or go to another one.'),
      h(Button, { size: 'sm', variant: 'outline', onClick: () => void safe(() => closeWide(), null) }, 'Bring it back here')))
  }
  return h('div', { className: 'fm', 'data-motion': reduced ? 'reduce' : 'full', 'data-wide': wide ? 'true' : undefined },
    h('header', { className: 'fm-head' },
      h('div', { className: 'fm-head-row' },
        h('h1', { className: 'fm-title' }, 'Foreman'),
        box ? null : h('p', { className: 'fm-sub', 'aria-live': 'polite' }, !ready ? '' : summaryText({ ...counts, owner: counts.owner + marked }) || 'Nothing on the line'),
        state.error && ready ? h('span', { className: 'fm-stale', title: 'Showing the last answer; reconnecting.' }, 'reconnecting…') : null,
        h('span', { className: 'fm-head-do' },
          !wide && typeof host.openWorkspace === 'function' ? h('button', { type: 'button', className: 'fm-run-show', title: 'Open Foreman in the main area, with the list and a change side by side', onClick: () => openWide(ctx, store, refresh) }, 'Full width') : null,
          canOpenSettings(ctx) ? h('button', { type: 'button', className: 'fm-run-show', onClick: openSettings }, 'Settings') : null)),
      box ? h(FirstLine, { box, read: asker && typeof host.request === 'function' ? waiting : null, again: askAgain }) : null,
      // The first line has the number already: on its tab it is for who looks at another one.
      h(Tabs, { ctx, at, counts: { you: box && view === 'you' ? 0 : forYou, activity: here.filter(r => !r.read && r.state !== 'choose' && r.state !== 'confirm').length } })),
    wide ? h('div', { className: 'fm-sides', 'data-open': change ? 'true' : undefined },
      h('div', { className: 'fm-scroll', role: 'tabpanel', id: `${at}fm-view`, 'aria-labelledby': `${at}fm-tab-${view}` }, shown),
      change ? h('section', { className: 'fm-scroll fm-side', 'aria-label': 'The change' }, change) : null)
      : h('div', { className: 'fm-scroll', role: 'tabpanel', id: 'fm-view', 'aria-labelledby': `fm-tab-${view}` }, shown))
}

// Asked once per profile, while the person saved no choice: Foreman says whether it is still open (foreman/offer.py). It
// counts as nothing that waits, and an answer is the setting itself, saved as the settings page saves it.
function Offer({ ctx, store, sid }) {
  const read = useRead(sid, { what: 'offer' })
  const state = useValue(store)
  const [sent, setSent] = useState(null) // { id, on }
  const [lost, setLost] = useState(false)
  const run = sent && runsOf(state).find(r => r.id === sent.id && r.state !== 'running')
  const saved = Boolean(run) && /^Foreman: automatic review is now /.test(run.headline)
  const working = Boolean(sent) && !run && !lost
  useEffect(() => { // its record may never come: the gateway restarted
    if (!sent) return undefined
    setLost(false)
    const t = setTimeout(() => setLost(true), LOST_MS)
    return () => clearTimeout(t)
  }, [sent])
  useEffect(() => { if (run) { read.again(); markSeen(run.id) } }, [Boolean(run)]) // it is read here
  const [closed, setClosed] = useState(false)
  if (closed || (saved && !sent.on)) return null
  if (saved) {
    return h('section', { className: 'fm-box', 'data-tone': 'merged', 'aria-label': 'The second model’s review' },
      h('p', { className: 'fm-name', role: 'status' }, 'The second model’s review is on'),
      h('p', { className: 'fm-reason-why' }, 'A merge of a change nobody reviewed suggests a review first. Now, who reviews: another model than the one that writes the code finds more.'),
      h('div', { className: 'fm-actions' },
        canOpenSettings(ctx) ? h(Button, { size: 'sm', onClick: () => { setClosed(true); openSettings() } }, 'Choose the reviewer…') : null,
        h(Button, { size: 'sm', variant: 'outline', onClick: () => setClosed(true) }, 'Done')))
  }
  if (!read.data || read.data.ask !== true) return null
  const answer = on => async () => {
    if (working) return
    const id = await perform(ctx, { form: true, quiet: true, command: 'your answer', act: { action: 'set', key: 'auto_review', value: on ? 'merge' : 'off' } }, sid)
    if (id) setSent({ id, on })
  }
  const problem = run ? run.headline : lost ? 'Foreman did not say how it went. Try again.' : ''
  return h('section', { className: 'fm-box', 'data-tone': 'owner', 'aria-label': 'Do you want a second model to review changes too?' },
    h('p', { className: 'fm-name' }, 'Do you want a second model to review changes too?'),
    h('p', { className: 'fm-reason-why' }, 'It reads a change and catches what fixed rules cannot, such as a test loosened until it passes. Each review sends the change’s diff to the model you choose and uses its quota.'),
    h('p', { className: 'fm-reason-why' }, 'Turned on, a merge of a change nobody reviewed suggests a review first. It never starts one by itself, and a merge never waits for one.'),
    problem ? h('p', { className: 'fm-confirm-warn', role: 'alert' }, problem) : null,
    h('div', { className: 'fm-actions' },
      h(Button, { size: 'sm', ...hold(working, false), onClick: answer(true) }, 'Turn it on'),
      h(Button, { size: 'sm', variant: 'outline', ...hold(working, false), onClick: answer(false) }, 'Leave it off')),
    h('p', { className: 'fm-note' }, 'It is off now, and stays off if you do not answer. Foreman asks this once; you can change it whenever you want in Settings, above.'))
}

let closeWide = null

// The same pane as a tab of the main area. Hermes brings an open one forward instead of opening another.
function openWide(ctx, store, refresh) {
  safe(() => {
    closeWide = host.openWorkspace(WIDE_ID, { title: 'Foreman', minWidth: '30rem', onClose: () => { closeWide = null; $wideOpen.set(false) },
      render: () => jsx(Guard, { children: jsx(Panel, { ctx, store, refresh, wide: true }) }) })
    $wideOpen.set(true)
  }, null)
}

// ─── where: the folder a chat is in and the repository Foreman acts on ─────────────────────────────────────────────

// Bumped when Foreman says something changed (a pin, a command, a change on the line).
const $changed = atom(0)
// Bumped when what GitHub says may be another thing: the agent ended a turn, or the person came back to the window. With
// opening the pane and its Refresh, the only moments GitHub is asked about what waits; Foreman says how often it may be.
let looks = 0
const lookAgain = () => { looks += 1; $changed.set($changed.get() + 1) }
const NOTHING = atom('')
const WHERE_MS = 20000
const FOLDER_MS = 1800000 // session.info also lists the chat's tools, and Hermes says when a chat moves (moved)

// A piece of the app's state that this desktop may lack.
function hostState(name) {
  const a = safe(() => host.state[name], null)
  return a && typeof a.get === 'function' && typeof a.listen === 'function' ? a : NOTHING
}

function whereOf(raw) {
  if (!raw || typeof raw !== 'object' || raw.off) return null
  const here = raw.here && typeof raw.here === 'object' ? raw.here : {}
  const t = raw.target && typeof raw.target === 'object' && str(raw.target.path) ? raw.target : null
  return { here: { path: str(here.path), name: str(here.name), repository: str(here.repository) },
    target: t && { path: str(t.path), name: str(t.name), branch: str(t.branch), why: str(t.why), pinned: t.pinned === true },
    differs: raw.differs === true, allow: Number.isInteger(raw.allow) && raw.allow > 0 ? raw.allow : 0,
    ids: Array.isArray(raw.ids) ? raw.ids.filter(id => typeof id === 'string') : [] }
}

// What Foreman answers for each chat, asked once however many places show it. No answer, or a failed one, is nothing to
// show: an old answer would read as today's.
const $wheres = atom({})
const asks = new Map() // chat id -> { busy, again, tick, at, folder, folderAt }

// The chat's own folder, from Hermes: what the window shows may still be the previous chat's. A messaging chat has none
// here, and there Foreman is not asked.
async function folderOf(sid, ask) {
  if (ask.folderAt && Date.now() - ask.folderAt < FOLDER_MS) return ask.folder // '' too: a chat without one
  const info = await host.request('session.info', { session_id: sid }, 8000)
  ask.folder = str(info && info.cwd)
  ask.folderAt = Date.now()
  return ask.folder
}

// Hermes's own `session.info` event: with a folder when the chat has one, also when it moved to another.
function moved(event) {
  const sid = event && str(event.session_id)
  const cwd = event && event.payload && str(event.payload.cwd)
  const ask = sid && cwd ? asks.get(sid) : null
  if (!ask || ask.folder === cwd) return
  ask.folder = cwd
  ask.folderAt = Date.now()
  ask.tick = null
  if (ask.busy) ask.again = true
  else askWhere(sid)
}

function askWhere(sid) {
  const ask = asks.get(sid) || {}
  asks.set(sid, ask)
  const tick = $changed.get()
  const shown = hostState('cwd').get()
  if (ask.shown !== shown) ask.folderAt = 0 // the window shows another folder: this chat's may have changed too
  ask.shown = shown
  if (ask.busy) {
    ask.again = ask.again || ask.tick !== tick
    return
  }
  if (ask.tick === tick && ask.folderAt && Date.now() - ask.at < WHERE_MS - 1000) return
  ask.busy = true
  ask.tick = tick
  ;(async () => {
    let where = null
    try {
      const cwd = await folderOf(sid, ask)
      if (cwd) where = whereOf(await host.request('plugin.foreman.where', { session_id: sid, cwd }, 8000))
    } catch {
      ask.tick = null // a failure is not an answer: whoever looks next asks again
    }
    $wheres.set({ ...$wheres.get(), [sid]: where })
    ask.busy = false
    ask.at = Date.now()
    if (ask.again) {
      ask.again = false
      askWhere(sid)
    }
  })()
}

function useWhere(sid) {
  const changed = useValue($changed)
  const wheres = useValue($wheres)
  const beat = useNow(WHERE_MS)
  const shown = useValue(hostState('cwd'))
  useEffect(() => {
    if (sid && typeof host.request === 'function' && !(typeof document !== 'undefined' && document.hidden)) askWhere(sid)
  }, [sid, changed, beat, shown])
  return (sid && wheres[sid]) || null
}

// `/foreman use --pin "<path>"`, or nothing for a path that could not be typed that way.
function pointTo(path) {
  // eslint-disable-next-line no-control-regex
  return path && !/["\u0000-\u001f\u007f]/.test(path) ? { command: `/foreman use --pin "${path}"`, act: { action: 'point', root: path } } : null
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

// How many of the chat's repository's changes wait for the person's decision.
const readyIn = (state, where) => countsOf(itemsOf(state).filter(i => i && where.ids.includes(i.id))).owner

// Only of the chat's repository, and it says so: the number of the chip and the pane is of all of them.
function WaitingWords({ state, where }) {
  const ready = readyIn(state, where)
  const only = `Only ${where.target.name}`
  return [ready ? h('span', { key: 'r', className: 'fm-where-wait', title: only }, `${ready} ${ready === 1 ? 'waits' : 'wait'} for you here`) : null,
    where.allow ? h('span', { key: 'a', className: 'fm-where-wait', title: only }, plural(where.allow, 'needs your OK here', 'need your OK here')) : null]
}

// The chat is in one repository and Foreman acts on another: say it, and offer to point Foreman here.
function Differs({ ctx, where, sid, onStay }) {
  const point = pointTo(where.here.repository)
  return h('div', { className: 'fm-differs', role: 'status' },
    h('span', null, 'This chat is in ', h('b', null, where.here.name), ', and Foreman acts on ', h('b', null, where.target.name),
      where.target.pinned ? ' (chosen here with /foreman use)' : ` (${where.target.why})`, '.'),
    point ? h('button', { type: 'button', className: 'fm-run-show', title: point.command,
      onClick: () => void perform(ctx, point, sid) }, `Point to ${where.here.name}`) : null,
    onStay ? h('button', { type: 'button', className: 'fm-run-show fm-run-close', onClick: onStay }, 'Stay') : null)
}

const $stayed = atom([])

function StripWhere({ ctx, state, where, sid }) {
  const stayed = useValue($stayed)
  const pair = `${sid}|${where.here.repository}|${where.target.path}`
  if (where.differs && !stayed.includes(pair)) return h(Differs, { ctx, where, sid, onStay: () => $stayed.set([...stayed, pair].slice(-50)) })
  return h('div', { className: 'fm-where' },
    h('span', { className: 'fm-where-on', title: `${where.target.path} (${where.target.why})` }, 'Foreman → ', h('b', null, where.target.name)),
    where.target.branch ? h('span', { className: 'fm-where-branch', title: where.target.branch }, where.target.branch) : null,
    h(WaitingWords, { state, where }),
    h('button', { type: 'button', className: 'fm-run-show fm-run-close', onClick: () => reveal(ctx) }, 'Show'))
}

// The pane's first box: this chat, before everything else on the line.
function ThisChat({ ctx, state, where, sid }) {
  const { here, target } = where
  return h('section', { className: 'fm-this', 'aria-label': 'This chat' },
    h('h2', { className: 'fm-group-label' }, 'This chat'),
    h('p', { className: 'fm-this-path', title: here.path }, here.path || 'No folder'),
    !target ? h('p', { className: 'fm-this-line' }, 'No repository here: a command asks you which one.')
      : where.differs ? h(Differs, { ctx, where, sid })
        : h('p', { className: 'fm-this-line', 'data-ok': 'true', title: target.path }, 'Foreman acts on ', h('b', null, target.name),
          target.branch ? ` · ${target.branch}` : '', target.pinned && !here.repository ? ' (chosen here)' : ''),
    target ? h('p', { className: 'fm-this-waits' }, h(WaitingWords, { state, where })) : null,
    h(RepoMenu, { ctx, sid, label: target ? 'Another repository' : 'Choose…', scope: target ? target.path : '' }))
}

const lastPart = path => path.split(/[\\/]/).filter(Boolean).pop() || path

// A command that could not tell its repository asks which one. A button answers with the option's number and the
// question it belongs to, for the chat that asked, and Foreman goes on with the command.
function Choose({ ctx, run, sessionId, pane }) {
  const names = run.options.map(lastPart)
  return h('div', { className: 'fm-choose', role: 'group', 'aria-label': `Which repository is ${run.command} for?` },
    h('div', { className: 'fm-run', 'data-state': 'choose' },
      h('span', { className: 'fm-run-dot', 'aria-hidden': true }),
      h('span', { className: 'fm-choose-q' }, 'Which repository is ', h('span', { className: 'fm-run-command' }, run.command), ' for?'),
      pane ? null : h('button', { type: 'button', className: 'fm-run-show fm-run-close', title: 'Dismiss',
        'aria-label': `Dismiss ${run.command}`, onClick: () => markSeen(run.id) }, '×')),
    h('div', { className: 'fm-choose-options' }, run.options.map((path, i) => h('button', { key: String(i), type: 'button',
      className: 'fm-run-show', title: path,
      onClick: () => void perform(ctx, { command: `/foreman use ${i + 1} --for ${run.id}`, act: { action: 'choose', id: run.id, option: i + 1 } }, sessionId) },
    names.filter(n => n === names[i]).length > 1 ? path : names[i]))),
    h('p', { className: 'fm-note' }, 'Foreman goes on with the command and remembers it for this chat. Another one: /foreman use <path>'))
}

// The second step of a merge: exactly what will be merged, and the decision. The buttons answer this card by its id;
// Foreman checks everything again and merges that commit or nothing.
function Confirm({ ctx, run, card, sid }) {
  const answer = what => () => void perform(ctx, { command: `/foreman merge ${card.number} --${what} ${run.id}`,
    act: { action: what, number: card.number, id: run.id } }, sid)
  const passing = card.ci === 'CI passing'
  const review = card.review
  const blocked = Boolean(review) && review.state === 'blocked'
  const slug = SAFE_REPO.test(card.repo) && !card.repo.includes('..') ? ` --repo ${card.repo}` : ''
  const button = (label, onClick, variant, title) => h(Button, { key: label, size: 'sm', ...(variant ? { variant } : {}), ...(title ? { title } : {}), onClick }, label)
  const first = variant => button('Review first', () => void perform(ctx, { command: `/foreman review ${card.number}${slug}`, act: { action: 'review_first', number: card.number, id: run.id } }, sid), variant,
    'A second model reads the change; it spends model tokens. Nothing is merged: its result comes here, and you go on from it.')
  const notes = review ? review.notes : card.notes
  return h('section', { className: 'fm-confirm', 'aria-label': `Merge pull request ${card.number}?` },
    h('div', { className: 'fm-meta' },
      h('span', { className: 'fm-repo', title: card.repo }, card.repo),
      h('span', { className: 'fm-ref', 'data-pr': 'true' }, `#${card.number}`),
      h('span', { className: 'fm-pill', 'data-tone': 'owner' }, 'Your call')),
    h('p', { className: 'fm-name', title: card.title }, card.title),
    h('p', { className: 'fm-confirm-what' }, 'Exactly commit ', h('code', { title: card.head }, card.head.slice(0, 7)),
      card.base ? ` into ${card.base}` : '', ` · ${card.method}`, card.closes.length ? ` · closes ${card.closes.join(', ')}` : '', ' · deletes its branch on GitHub (a fork\'s stays)'),
    review ? h('p', { className: review.state === 'passed' ? 'fm-confirm-what' : 'fm-confirm-warn' }, review.line)
      : card.unreviewed ? h('p', { className: 'fm-confirm-warn' }, `The second-model review could not run (${card.unreviewed}).`) : null,
    blocked && review.findings.length ? h('ul', { className: 'fm-reasons fm-confirm-block', 'aria-label': 'What the review found', tabIndex: 0 }, review.findings.map((f, i) => h(Reason, { key: String(i), tone: 'blocked',
      label: str(f.severity), place: placeOf(f), message: str(f.title), why: str(f.why), fix: str(f.fix) }, str(f.quote) ? h('pre', { className: 'fm-run-output' }, str(f.quote)) : null))) : null,
    blocked && !review.all ? h('p', { className: 'fm-confirm-warn' }, `There is more than this card can show, so it does not offer to merge anyway. Type /foreman review ${card.number} to read it all.`) : null,
    card.late ? h('p', { className: 'fm-confirm-warn' }, card.late) : null,
    card.ci && !passing ? h('p', { className: 'fm-confirm-warn' }, card.ci) : null,
    notes.length ? h('ul', { className: 'fm-confirm-notes', 'aria-label': 'Review notes' }, notes.map((n, i) => h('li', { key: String(i) }, n))) : null,
    h('div', { className: 'fm-actions' },
      ...(blocked ? [
        button('Send back', () => sendBack(ctx, card.number, card.repo), '', 'Shows the comment first: add a note, and close the pull request or not.'),
        review.all ? button('Merge anyway', answer('anyway'), 'outline', `Merges exactly ${card.head.slice(0, 7)} over what the review found. It is recorded.`) : null]
        : review && review.first ? [first(''), button('Merge without review', answer('confirm'), 'outline')]
          : review && review.state === 'unread' ? [button('Merge without review', answer('confirm'))] : [button(!review && card.unreviewed ? 'Merge without review' : `Confirm merge #${card.number}`, answer('confirm')),
            review && review.can && (review.state === 'none' || review.state === 'failed') ? first('outline') : null]),
      button('Cancel', answer('cancel'), 'outline')))
}

// The rejection's own form, in the pane: it shows the comment before anything is posted.
function sendBack(ctx, number, repo) {
  openChange(number, null, repo, true)
  reveal(ctx)
}

// A review of a pull request ended: merge it or send it back, without typing.
function GoOn({ ctx, run, sid }) {
  const { number, path, repo, blocked } = run.then
  const slug = SAFE_REPO.test(repo) && !repo.includes('..') ? ` --repo ${repo}` : ''
  const merge = h(Button, { key: 'merge', size: 'sm', variant: blocked ? 'outline' : 'default', title: 'Foreman checks it with git and GitHub; then you confirm the exact commit.',
    onClick: () => { markSeen(run.id); void perform(ctx, { command: `/foreman merge ${number}${slug}`, act: { action: 'merge', number, repo: path } }, sid) } }, `Merge #${number}`)
  const back = h(Button, { key: 'back', size: 'sm', variant: blocked ? 'default' : 'outline', title: 'Shows the comment first: add a note, and close the pull request or not.',
    onClick: () => { markSeen(run.id); sendBack(ctx, number, path) } }, 'Send back')
  return h('div', { className: 'fm-actions', role: 'group', 'aria-label': `Go on with pull request ${number}` }, blocked ? [back, merge] : [merge, back])
}

// One command: what was typed, then the time it has taken or how it ended. The backend counts the seconds (its clock
// may not be this machine's); between two answers this one only adds the time since the last.
function Run({ ctx, run, at, sessionId, pane }) {
  const [chosen, setOpen] = useState(null)
  const started = useValue($started)
  const open = chosen === null ? started.includes(run.id) : chosen
  const now = useNow(1000)
  const running = run.state === 'running'
  const time = clock(run.elapsed + (running && at ? Math.max(0, now - at) / 1000 : 0))
  const read = { command: `/foreman result ${run.id}`, mode: 'submit' }
  if (run.state === 'choose' && !run.read) return h(Choose, { ctx, run, sessionId: sessionId || run.chats[0], pane })
  if (run.card && !run.read) return h(Confirm, { ctx, run, card: run.card, sid: sessionId || run.chats[0] })
  const row = h('div', { className: 'fm-run', 'data-state': run.state, 'data-read': run.read ? 'true' : 'false' },
    h('span', { className: 'fm-run-dot', 'aria-hidden': true }),
    h('span', { className: 'fm-run-command', title: run.command }, run.command),
    h('span', { className: 'fm-run-word', role: 'status' }, running ? 'working…' : RUN_WORDS[run.state]),
    h('span', { className: 'fm-run-time' }, time),
    running ? null : h('span', { className: 'fm-run-text', title: run.headline }, run.headline),
    running ? null : pane
      ? h('button', { type: 'button', className: 'fm-run-show', 'aria-expanded': open,
        onClick: () => {
          setOpen(!open)
          $reading.set(open ? $reading.get().filter(id => id !== run.id) : [...$reading.get(), run.id])
          markSeen(run.id)
        } }, open ? 'Hide' : 'Show')
      : h('button', { type: 'button', className: 'fm-run-show', title: read.command,
        onClick: () => void sendCommand(ctx, read, sessionId) }, 'Show in chat'),
    running || pane ? null : h('button', { type: 'button', className: 'fm-run-show fm-run-close', title: 'Dismiss (the pane keeps it)',
      'aria-label': `Dismiss ${run.command}`, onClick: () => markSeen(run.id) }, '×'))
  const next = run.then && !run.read ? h(GoOn, { key: 'next', ctx, run, sid: sessionId || run.chats[0] }) : null
  if (!pane || running || !open) return next ? h('div', { className: 'fm-run-item' }, row, next) : row
  return h('div', { className: 'fm-run-item' }, row, run.then ? next || h(GoOn, { key: 'next', ctx, run, sid: sessionId || run.chats[0] }) : null,
    h('pre', { className: 'fm-run-output', tabIndex: 0 }, run.output || 'No output: the command did not finish.'),
    run.cut ? h('p', { className: 'fm-note' }, `Cut here; ${read.command} prints all of it in a chat.`) : null)
}

// ─── reads: what the pane asks Foreman about (plugin.foreman.read) ────────────────────────────────────────────────

const READ_MS = 60000
const PENDING_MS = 3000 // Foreman says when an answer lands; this is for a word that got lost
const MAX_READS = 40
const SHOWN = atom(true) // where the desktop cannot say
const HIDDEN = atom(false)
// The full-width tab was opened in this run: Hermes remembers its place after a restart, with nothing in it.
const $wideOpen = atom(false)
function useWideShown() {
  const shown = useValue(paneAtom(WIDE_KEY) || HIDDEN) === true
  return useValue($wideOpen) && shown
}
// What was answered to each question, asked once however many places show it: { data, pending, failed }.
const $reads = atom({})
const reading = new Map() // question -> { busy, looking, again, fresh, look }

// `look`: Foreman asks GitHub first; without it, it answers from what it keeps.
function askRead(key, sid, params, fresh, look = false) {
  const r = reading.get(key) || {}
  reading.set(key, r)
  if (r.busy) {
    if (!fresh && !(look && !r.looking) && r.tick === $changed.get()) return // the other view asked the same
    r.again = true
    r.fresh = r.fresh || fresh
    r.look = r.look || look
    return
  }
  r.busy = true
  r.looking = look
  r.tick = $changed.get()
  ;(async () => {
    let answer = null
    try {
      const ask = asks.get(sid) || {}
      asks.set(sid, ask)
      const cwd = await folderOf(sid, ask).catch(() => '')
      answer = await host.request(`plugin.${ID}.read`, { ...params, session_id: sid, cwd, ...(fresh ? { fresh: true } : {}), ...(look ? { look: true } : {}) }, 8000)
    } catch {
      answer = null
    }
    const last = ($reads.get()[key] || {}).data || null
    const ok = answer && typeof answer === 'object' && !answer.off && !answer.refused
    const next = !ok ? { data: last, pending: false, failed: true, why: (answer && str(answer.refused)) || '' }
      : answer.pending ? { data: last, pending: true, failed: false }
        : { data: answer, pending: false, failed: false }
    const all = { ...$reads.get() }
    delete all[key] // the newest goes last, so what is cut is what nobody asked for in a while
    all[key] = next
    for (const old of Object.keys(all).slice(0, Math.max(0, Object.keys(all).length - MAX_READS))) delete all[old]
    r.busy = false
    $reads.set(all)
    if (r.again) {
      const again = r.fresh === true
      const lookToo = r.look === true
      r.again = r.fresh = r.look = false
      askRead(key, sid, params, again, lookToo)
    }
  })()
}

// The answer to a question, asked again when Foreman says that something changed. `scope`: what the answer depends on
// that the question does not say (the repository the chat acts on). `look`: it asks GitHub when it comes on screen and
// when `looks` says so, never on the beat.
function useRead(sid, params, scope = '', inPane = true, look = false) {
  const reads = useValue($reads)
  const changed = useValue($changed)
  const key = sid && params && typeof host.request === 'function' ? JSON.stringify([sid, scope, params]) : ''
  const got = (key && reads[key]) || null
  const beat = useNow(got && got.pending ? PENDING_MS : READ_MS)
  const narrow = useValue((inPane && paneAtom()) || SHOWN) !== false // Hermes keeps a hidden pane alive: it asks when it is back
  const visible = useWideShown() || narrow
  const looked = useRef(null)
  useEffect(() => {
    if (!key || !visible) looked.current = null
    else if (!(typeof document !== 'undefined' && document.hidden)) {
      const due = look && looked.current !== looks
      looked.current = looks
      if (!due || !got || !got.data) askRead(key, sid, params, false) // what is known does not wait for GitHub
      if (due) askRead(key, sid, params, false, true)
    }
  }, [key, changed, beat, visible])
  return { ...(got || { data: null, pending: Boolean(key), failed: false }), again: () => key && askRead(key, sid, params, true, look) }
}

const listOf = v => (Array.isArray(v) ? v.filter(x => x && typeof x === 'object') : [])
const whole = n => (Number.isInteger(n) && n > 0 ? n : null)
// How a question names a repository: its folder, which two clones do not share; an action names it owner/name.
const slugOf = slug => (SAFE_REPO.test(str(slug)) && !str(slug).includes('..') && !str(slug).startsWith('local/') ? str(slug) : undefined)
const repoOf = (slug, path) => str(path) || slugOf(slug) || null
const capital = text => text.charAt(0).toUpperCase() + text.slice(1)

// ─── the views ────────────────────────────────────────────────────────────────────────────────────────────────────

const VIEWS = [['you', 'For you'], ['repository', 'Repository'], ['activity', 'Activity']]
const $view = atom('you')
// The change open inside the pane, or null: { number | branch, repo, reject: its form is open too, from: where it was
// pressed, the pane ('') or the full-width tab }.
const $open = atom(null)
const openChange = (number, branch, repo, reject = false) => $open.set({ sid: str(hostState('focusedSessionId').get()), repo, ...(whole(number) ? { number } : { branch: str(branch) }), ...(reject ? { reject } : {}),
  from: safe(() => (document.activeElement.closest('.fm[data-wide]') ? 'wide-' : ''), '') })
// Focus follows the person: inside the view they are in, or, when what they pressed is gone, in the one they pressed it in.
const focusHere = (el, open, at) => safe(() => {
  const now = document.activeElement
  if (el.closest('.fm').contains(now) || ((!now || now === document.body) && (open.from || '') === at)) el.focus({ preventScroll: true })
}, undefined)
const canRead = () => typeof host.request === 'function' && Boolean(str(hostState('focusedSessionId').get()))

const tabs = {} // their elements, to give the focus back

function Tabs({ ctx, counts, at }) {
  const view = useValue($view)
  const pick = id => {
    if (!at) $open.set(null) // side by side, the change stays
    $view.set(id)
    safe(() => ctx.storage.set('view', id), null)
  }
  const move = e => {
    const step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0
    if (!step) return
    const next = VIEWS[(VIEWS.findIndex(([id]) => id === view) + step + VIEWS.length) % VIEWS.length][0]
    pick(next)
    safe(() => tabs[at + next].focus(), null)
  }
  return h('div', { className: 'fm-tabs', role: 'tablist', 'aria-label': 'Foreman', onKeyDown: move },
    VIEWS.map(([id, label]) => h('button', { key: id, type: 'button', role: 'tab', id: `${at}fm-tab-${id}`, 'aria-controls': `${at}fm-view`, ref: el => { tabs[at + id] = el }, className: 'fm-tab', 'aria-selected': view === id,
      tabIndex: view === id ? 0 : -1, onClick: () => pick(id) }, label, counts[id] ? h('span', { className: 'fm-tab-n' }, String(counts[id])) : null)))
}

const Pill = ({ tone, children }) => h('span', { className: 'fm-pill', 'data-tone': tone }, children)
const VERDICT_TONE = { CLEAN: 'merged', BLOCKED: 'blocked', INCOMPLETE: 'bounced', 'NEEDS YOUR OK': 'bounced' }
const VERDICT_WORD = { CLEAN: 'Clean', BLOCKED: 'Blocked', INCOMPLETE: 'Incomplete', 'NEEDS YOUR OK': 'Needs your OK' }
const placeOf = r => (r.file ? `${r.file}${whole(r.line) ? ':' + r.line : ''}` : '')

function Note({ read, what }) {
  const problem = read.data && !read.data.verdict && !read.data.branch ? str(read.data.problem) : ''
  if (read.failed || problem) {
    return h('p', { className: 'fm-refresh', role: 'status' }, read.failed ? read.why || `Foreman did not answer about ${what}.` : problem,
      h('button', { type: 'button', className: 'fm-run-show', onClick: read.again }, 'Try again'))
  }
  if (read.pending && !read.data) return h('p', { className: 'fm-note', role: 'status' }, `Reading ${what}…`)
  return null
}

// One reason, or one finding of the review: where, what, and how to fix it.
function Reason({ tone, label, place, message, why, fix, children }) {
  return h('li', { className: 'fm-reason' },
    h('div', { className: 'fm-meta' }, h('span', { className: 'fm-repo', title: place }, place), h(Pill, { tone }, label)),
    message && message !== label ? h('p', { className: 'fm-reason-what' }, message) : null,
    why ? h('p', { className: 'fm-reason-why' }, why) : null,
    fix ? h('p', { className: 'fm-reason-why' }, h('b', null, 'Fix: '), fix) : null,
    children)
}

const SAFE_ID = /^[0-9a-f]{8}(:[0-9a-f]{1,20})?$/

// The person's yes or no to one finding the agent marked: what a yes covers is said where it is given. ``path``: the
// repository it waits in, since the same finding can wait in two.
function Decide({ ctx, id, path, covers, place, check }) {
  // Without an id nothing recorded yet that it waits for the person: checking the change does.
  if (!id && check) return h('div', { className: 'fm-actions' }, h(Button, { size: 'sm', variant: 'outline', 'aria-label': `Decide, ${place}`, title: 'Foreman checks the change again, and then you can allow this or not.', onClick: check }, 'Decide…'))
  if (!SAFE_ID.test(str(id)) || !str(path)) return null
  const say = (action, option) => () => void perform(ctx, { command: `/foreman allow ${option}${id}`, act: { action, id, path }, quiet: true })
  return [
    h('p', { key: 'covers', className: 'fm-reason-why' }, `Your OK lasts 24 hours. ${str(covers)}`),
    h('div', { key: 'actions', className: 'fm-actions' },
      h(Button, { size: 'sm', variant: 'outline', 'aria-label': `Allow for 24 hours, ${place}`, onClick: say('allow', '') }, 'Allow for 24 hours'),
      h(Button, { size: 'sm', variant: 'outline', 'aria-label': `Do not allow, ${place}`, title: 'The agent is told to fix it, and you are not asked again while the line stays the same.',
        onClick: say('deny', '--deny ') }, 'Do not allow'))]
}

function Reasons({ ctx, reasons, more, path, check }) {
  const list = listOf(reasons)
  if (!list.length) return null
  return h('ul', { className: 'fm-reasons' },
    // By its id: a row that took the place of the one just decided would keep the focus on its button.
    list.map((r, i) => h(Reason, { key: (r.marked && str(r.id)) || String(i), tone: r.marked ? 'bounced' : 'blocked', label: capital(str(r.label)), place: placeOf(r), message: capital(str(r.message)),
      fix: str(r.fix) }, r.marked ? h(Decide, { ctx, id: r.id, path, covers: r.covers, place: placeOf(r), check }) : null)),
    whole(more) ? h('li', { key: 'more', className: 'fm-note' }, `and ${more} more`) : null)
}

// ── the repository ──

function prState(pr, card) {
  if (pr.draft) return ['rejected', 'Draft']
  if (pr.mergeable === 'CONFLICTING') return ['blocked', 'Conflicts']
  if (!pr.line || pr.line.stale) return ['rejected', pr.line ? 'New commits' : 'Not checked yet']
  const item = shapeOf({ ...pr.line, ...placeFrom(card) }, 0)
  const st = stationsOf(item)
  return [toneOf(item, groupOf(item, st)), pillText(item, st)]
}

function RepositoryView({ ctx, sid, scope, items }) {
  const read = useRead(sid, { what: 'repository', repo: scope })
  const d = read.data
  const branch = d && d.branch && typeof d.branch === 'object' ? d.branch : null
  if (!branch) return h(Note, { read, what: 'the repository' })
  const repo = repoOf(d.slug, d.path)
  const commits = whole(branch.commits)
  const files = whole(branch.uncommitted)
  const prs = listOf(d.prs).filter(p => whole(p.number))
  const issues = listOf(d.issues).filter(i => whole(i.number))
  const forTrials = d.trials === true
  return h('div', { className: 'fm-view' },
    typeof d.trials === 'boolean' && str(d.path) ? h('section', { className: 'fm-box fm-set-trials', 'aria-label': 'For trials' },
      h('label', { className: 'fm-check' }, h('input', { type: 'checkbox', role: 'switch', checked: forTrials,
        onChange: () => void perform(ctx, { command: `/foreman trials ${forTrials ? 'off' : 'on'}`, act: { action: 'trials', on: !forTrials, repo: str(d.path) }, quiet: true }, sid) }),
      h('b', null, 'This repository is for trials')),
      h('p', { className: 'fm-hint' }, 'Its changes are listed apart, under Trials: they are not counted and tell you nothing. The gate blocks as always.')) : null,
    h('section', { className: 'fm-box', 'aria-label': 'Your branch' },
      h('div', { className: 'fm-meta' },
        h('span', { className: 'fm-box-title', title: str(branch.name) }, str(branch.name) || 'No branch'),
        branch.verdict ? h(Pill, { tone: VERDICT_TONE[branch.verdict] || 'rejected' }, VERDICT_WORD[branch.verdict] || str(branch.verdict)) : null),
      h('p', { className: 'fm-reason-why' }, [commits ? plural(commits, 'commit', 'commits') + (branch.base ? ` over ${str(branch.base)}` : '') : branch.commits === 0 ? 'No commits of its own' : '',
        files ? plural(files, 'uncommitted file', 'uncommitted files') : ''].filter(Boolean).join(' · ')),
      branch.verdict ? null : h('p', { className: 'fm-reason-why' }, str(branch.problem) || 'No verdict.'),
      h(Reasons, { ctx, reasons: branch.reasons, more: branch.more, path: d.path,
        check: () => void perform(ctx, { command: '/foreman verdict', act: { action: 'verdict', repo: slugOf(d.slug) }, quiet: true }, sid) }),
      h('div', { className: 'fm-actions' },
        h(Button, { size: 'sm', variant: 'outline', title: 'A second model reads this branch; it spends model tokens.',
          onClick: () => void perform(ctx, { command: '/foreman review', act: { action: 'review', repo: slugOf(d.slug) } }, sid) }, 'Review'),
        h('span', { className: 'fm-hint' }, 'Spends model tokens'))),
    d.github ? h('p', { className: 'fm-note', role: 'status' }, `Pull requests and issues: ${str(d.github)}.`) : [
      h('h2', { key: 'p', className: 'fm-group-label' }, `Pull requests · ${prs.length}`),
      prs.length ? h('ul', { key: 'pl', className: 'fm-rows' }, prs.map(pr => {
        const [tone, word] = prState(pr, cardOn(items, d.slug, pr.number))
        return h('li', { key: String(pr.number) }, h('button', { type: 'button', className: 'fm-row', onClick: () => openChange(pr.number, '', repo) },
          h('span', { className: 'fm-meta' }, h('span', { className: 'fm-ref', 'data-pr': 'true' }, `#${pr.number}`), h('span', { className: 'fm-row-title', title: str(pr.title) }, str(pr.title)), h(Pill, { tone }, word)),
          h('span', { className: 'fm-row-sub' }, [str(pr.ci), Array.isArray(pr.closes) && pr.closes.length ? `closes ${pr.closes.map(str).join(', ')}` : ''].filter(Boolean).join(' · '))))
      })) : h('p', { key: 'pn', className: 'fm-note' }, 'None open.'),
      h('h2', { key: 'i', className: 'fm-group-label' }, `Issues without a pull request · ${issues.length}`),
      issues.length ? h('ul', { key: 'il', className: 'fm-rows' }, issues.map(issue => h('li', { key: String(issue.number) },
        h('button', { type: 'button', className: 'fm-row', title: 'Open in the browser', disabled: !str(issue.url),
          onClick: () => void Promise.resolve(safe(() => ctx.os.openExternal(issue.url), null)).catch(() => null) },
        h('span', { className: 'fm-meta' }, h('span', { className: 'fm-ref', 'data-pr': 'true' }, `#${issue.number}`), h('span', { className: 'fm-row-title' }, str(issue.title))))))) : null],
    h(Refresh, { read, at: d.read_at }))
}

function Refresh({ read, at }) {
  const now = useNow(30000)
  const held = hold(read.pending, false)
  return h('p', { className: 'fm-refresh', role: 'status' }, read.failed ? 'Showing the last answer. ' : read.pending ? 'Reading again… ' : `Read ${ago(at, now) || 'just now'} `,
    h('button', { type: 'button', ...held, className: `fm-run-show ${held.className || ''}`.trim(), onClick: () => { if (!read.pending) read.again() } }, 'Refresh'))
}

// ── one change ──

function ChangeView({ ctx, at, sid, open, scope, current, items }) {
  const read = useRead(sid, { what: 'change', ...(open.number ? { number: open.number } : { branch: open.branch }), ...(open.repo ? { repo: open.repo } : {}) }, scope)
  const now = useNow(30000)
  const back = useRef(null)
  useEffect(() => focusHere(back.current, open, at), []) // never from where the person is typing: a pane that comes back draws this again
  const d = read.data
  const named = open.number ? `#${open.number}` : open.branch
  const url = d && str(d.url)
  const head = h('div', { className: 'fm-crumb' },
    h('button', { type: 'button', className: 'fm-run-show fm-run-close', 'aria-label': 'Back', ref: back, onClick: () => {
      $open.set(null)
      safe(() => tabs[at + $view.get()].focus(), null) // what was pressed to open it is drawn again
    } }, '‹ Back'),
    h('span', { className: 'fm-box-title', title: named }, `${open.repo ? lastPart(open.repo) + ' ' : ''}${named}`),
    url ? h('button', { type: 'button', className: 'fm-run-show fm-run-close', title: url,
      onClick: () => void Promise.resolve(safe(() => ctx.os.openExternal(url), null)).catch(() => null) }, 'GitHub ↗') : null)
  if (!d || !('verdict' in d)) return h('div', { className: 'fm-view' }, head, h(Note, { read, what: named }))
  const line = d.line && typeof d.line === 'object' ? d.line : null
  const card = cardOn(items, d.slug, d.number)
  const item = shapeOf({ ...(line || { stage: 'gate' }), ...(line && !line.stale ? placeFrom(card) : {}), id: 'open', repo: d.slug, target: { kind: d.number ? 'pr' : 'branch', number: d.number, branch: d.branch, title: d.title, url: d.url } }, 0)
  const st = stationsOf(item)
  const tone = toneOf(item, groupOf(item, st))
  const review = d.review && typeof d.review === 'object' ? d.review : null
  const findings = review ? listOf(review.findings) : []
  const live = d.state !== 'MERGED' && d.state !== 'CLOSED'
  const repo = slugOf(d.slug)
  const where = repo ? ` --repo ${repo}` : ''
  const waits = listOf(d.waits).filter(x => x.kind !== 'verdict') // the gate above says that one
  const unpushed = waits.some(x => x.kind === 'unpushed')
  // A pull request is the same in every clone, so its repository's name is enough. A branch is this clone's own: only
  // when the chat acts on this very folder. Without a name, the action is the chat's repository's: the same condition.
  const here = str(d.path) === scope
  // The folder that is open, not its name: a name could be another clone's, a fork's while the pull request is its
  // parent's, or one Foreman was never pointed at.
  const target = str(d.path) || repo
  const asPr = whole(d.number) && (repo || here) ? { number: d.number } : null
  // The branch the chat is on goes without its name: by name only its commits would be read, not what is uncommitted.
  const asBranch = !here ? null : d.branch && d.branch === current ? {} : argOf({ target: { kind: 'branch', branch: d.branch } }) ? { branch: d.branch } : null
  // What is shown is what is reviewed: the branch as it is here, not the pull request without it.
  const toReview = unpushed ? asBranch : asPr || asBranch
  // Not where the pull request lacks what is here: the verdict above is not about what a merge would take. A review that
  // blocks does not take it away: the merge's card shows what it found, and asks.
  const mergeable = asPr && d.verdict === 'CLEAN' && !d.draft && d.mergeable !== 'CONFLICTING' && !unpushed
  const reviewed = review && review.stale === false
  const rejecting = open.reject === true
  // "Not now" and "Put back", as on its card and held to the same commit: only while that is the one this view shows.
  const puts = card && str(card.head) === str(d.head) ? sortItems([card]).flatMap(r => actionsOf(r.item, r.st, r.group, false).filter(a => 'puts' in a).map(a => ({ ...a, item: r.item }))) : []
  return h('div', { className: 'fm-view' }, head,
    h('h2', { className: 'fm-open-title' }, str(d.title) || str(d.branch) || named),
    h('p', { className: 'fm-this-path' }, `${str(d.branch)}${d.base ? ` → ${str(d.base)}` : ''}`),
    line ? h(Line, { item, st, tone }) : null,
    line && line.stale ? h('p', { className: 'fm-note' }, 'The line above is about an earlier commit.') : null,
    h('section', { className: 'fm-part', 'aria-label': 'Gate' },
      h('div', { className: 'fm-meta' }, h('span', { className: 'fm-box-title' }, 'Gate'),
        d.verdict ? h(Pill, { tone: VERDICT_TONE[d.verdict] || 'rejected' }, VERDICT_WORD[d.verdict] || str(d.verdict)) : h(Pill, { tone: 'rejected' }, 'No verdict')),
      d.verdict === 'CLEAN' ? h('p', { className: 'fm-reason-why' }, 'No skipped, deleted or moved tests, no change to the check, no secrets.') : null,
      d.verdict ? null : h('p', { className: 'fm-reason-why' }, str(d.problem) || 'Foreman could not compute one.'),
      h(Reasons, { ctx, reasons: d.reasons, more: d.more, path: d.path, check: toReview && live
        ? () => void perform(ctx, { command: `/foreman verdict ${toReview.number || toReview.branch || ''}${where}`, act: { action: 'verdict', ...toReview, repo: target }, quiet: true }, sid) : null })),
    h('section', { className: 'fm-part', 'aria-label': 'Review' },
      h('div', { className: 'fm-meta' }, h('span', { className: 'fm-box-title' }, 'Review'),
        h(Pill, { tone: !review || review.stale !== false ? 'rejected' : review.error ? 'bounced' : review.verdict === 'BLOCKED' ? 'blocked' : 'merged' },
          !review ? 'Not reviewed' : review.stale ? 'Of an earlier version' : review.stale !== false ? 'Not known if current' : review.error ? 'Could not run' : str(review.verdict))),
      review ? h('p', { className: 'fm-reason-why' }, [str(review.model), ago(review.at, now), review.same_model === true ? 'the same model that wrote it' : '', str(review.error)].filter(Boolean).join(' · ')) : null,
      findings.length ? h('ul', { className: 'fm-reasons' }, findings.map((f, i) => h(Reason, { key: String(i), tone: str(f.severity) === 'BLOCKING' ? 'blocked' : 'rejected', label: str(f.severity),
        place: placeOf(f), message: str(f.title), why: str(f.why), fix: str(f.fix) })), whole(review.more) ? h('li', { key: 'more', className: 'fm-note' }, `and ${review.more} more`) : null) : null),
    whole(d.number) ? h('section', { className: 'fm-part', 'aria-label': 'GitHub' },
      h('div', { className: 'fm-meta' }, h('span', { className: 'fm-box-title' }, 'GitHub'),
        h(Pill, { tone: !live ? 'merged' : d.draft || d.mergeable !== 'MERGEABLE' ? 'rejected' : 'merged' }, !live ? (d.state === 'MERGED' ? 'Merged' : 'Closed') : d.draft ? 'Draft' : d.mergeable === 'MERGEABLE' ? 'No conflicts' : d.mergeable === 'CONFLICTING' ? 'Conflicts' : 'Not known')),
      h('p', { className: 'fm-reason-why' }, [str(d.ci), Array.isArray(d.closes) && d.closes.length ? `closes ${d.closes.map(str).join(', ')}` : ''].filter(Boolean).join(' · '))) : null,
    waits.length ? h('section', { className: 'fm-part', 'aria-label': 'Before it can merge' }, h('span', { className: 'fm-box-title' }, 'Before it can merge'),
      h('ul', { className: 'fm-waits' }, waits.map((x, i) => h('li', { key: String(i) }, capital(str(x.text)))))) : null,
    h(Timeline, { events: item.events, now }),
    live && (asPr || toReview) ? h('div', { className: 'fm-actions' },
      mergeable ? h(Button, { size: 'sm', title: 'Foreman checks it with git and GitHub; then you confirm the exact commit.',
        onClick: () => void perform(ctx, { command: `/foreman merge ${d.number}${where}`, act: { action: 'merge', number: d.number, repo: target } }, sid) }, `Merge #${d.number}`) : null,
      asPr ? h(Button, { size: 'sm', variant: 'outline', title: 'Shows the comment first: add a note, and close the pull request or not.', 'aria-expanded': rejecting,
        onClick: () => $open.set({ ...open, reject: !rejecting }) }, 'Reject…') : null,
      puts.map(a => h(Button, { key: a.id, size: 'sm', variant: 'outline', title: a.hint, onClick: () => void putOff(ctx, a, a.item) }, a.label)),
      toReview ? h(Button, { size: 'sm', variant: 'outline', title: 'A second model reads the change; it spends model tokens.',
        onClick: () => void perform(ctx, { command: `/foreman review ${toReview.number || toReview.branch || ''}${reviewed ? ' --fresh' : ''}${where}`, act: { action: 'review', ...toReview, repo: target, ...(reviewed ? { fresh: true } : {}) } }, sid) },
      reviewed ? 'Review again' : 'Review') : null) : null,
    live && asPr && rejecting ? h(RejectForm, { ctx, open, at, already: Boolean(line) && line.stage === 'rejected' && line.stale === false, sid, number: d.number, repo: target || str(d.path), slug: repo,
      // An answer may come when the person has gone elsewhere.
      close: () => { if ($open.get() === open) $open.set({ ...open, reject: false }) } }) : null,
    h(Refresh, { read, at: d.read_at }))
}

const MAX_NOTE = 4000 // what Foreman takes
// What is being written, by change ({ note, closing, seen }): another tab, the other view, or a rejection that did not go
// out, loses nothing.
const $drafts = atom({})

// A rejection posts in public, so its comment is read before it is sent, and it is held to the commit it was read for.
function RejectForm({ ctx, open, at, sid, number, repo, slug, close, already }) {
  const read = useRead(sid, { what: 'rejection', number, repo })
  const key = `${repo}#${number}`
  const { note = '', closing = false, seen = '' } = useValue($drafts)[key] || {}
  const keep = part => $drafts.set({ ...$drafts.get(), [key]: { ...$drafts.get()[key], ...part } })
  const leave = () => { keep({ closing: false, seen: '' }); close() } // the note stays: what was sent may still fail
  const [sending, setSending] = useState(false)
  const box = useRef(null)
  const d = read.data
  const head = d ? str(d.head) : ''
  const digest = d ? str(d.digest) : ''
  const shown = head && `${head} ${digest}`
  useEffect(() => { read.again() }, []) // not what was read a minute ago
  useEffect(() => { if (shown && !seen) keep({ seen: shown }) }, [shown])
  useEffect(() => { if (head) focusHere(box.current, open, at) }, [Boolean(head)])
  const command = `/foreman reject ${number}${slug ? ` --repo ${slug}` : ''}`
  if (!head) {
    return h('section', { className: 'fm-part', 'aria-label': `Reject #${number}` }, h(Note, { read, what: 'the comment' }),
      read.failed ? h('div', { className: 'fm-actions' }, h(Button, { size: 'sm', variant: 'outline', onClick: () => void sendCommand(ctx, { command, mode: 'draft' }) }, 'Type it in the chat')) : null)
  }
  const moved = Boolean(seen) && shown !== seen
  const missing = d.needs_note === true && !note.trim()
  const post = async () => {
    setSending(true)
    const started = await perform(ctx, { form: true, command: `${command}${closing ? ' --close' : ''}`, act: { action: 'reject', number, repo: slug, note, close: closing, head, digest } }, sid)
    setSending(false)
    if (started) leave()
  }
  return h('section', { className: 'fm-part', 'aria-label': `Reject #${number}` },
    h('span', { className: 'fm-box-title' }, `Reject #${number}`),
    already ? h('p', { className: 'fm-reason-why', role: 'note' }, h('b', null, 'You already posted a rejection for this commit. '), 'This posts another comment. To only close the pull request, open it in GitHub.') : null,
    h('label', { className: 'fm-reason-why fm-label' }, d.needs_note === true ? 'Foreman found nothing to post by itself. Say why you reject it:' : 'Your note (optional):',
    h('textarea', { ref: box, className: 'fm-input fm-textarea', rows: 4, maxLength: MAX_NOTE, value: note,
      onChange: e => keep({ note: e.target.value }) })),
    h('span', { className: 'fm-reason-why' }, `The comment on GitHub, for ${head.slice(0, 7)}:`),
    h('pre', { className: 'fm-run-output', tabIndex: 0, 'aria-label': 'The comment' }, `${str(d.before)}${note.trim() ? str(d.note_heading) + note.trim() : ''}${str(d.after)}`),
    h('label', { className: 'fm-check' }, h('input', { type: 'checkbox', checked: closing, onChange: e => keep({ closing: e.target.checked }) }), 'Also close the pull request'),
    moved ? h('p', { className: 'fm-reason-why', role: 'status' }, 'The comment changed while you were here: another commit, or a new review. Read it again. ',
      h('button', { type: 'button', className: 'fm-run-show', onClick: () => keep({ seen: shown }) }, 'I have read it')) : null,
    h('div', { className: 'fm-actions' },
      h(Button, { size: 'sm', disabled: moved || missing || sending, onClick: () => void post() }, closing ? 'Post and close' : 'Post the comment'),
      h(Button, { size: 'sm', variant: 'outline', onClick: leave }, 'Cancel')))
}

// ── what waits for the person: the findings the agent marked, and the changes of other repositories ──

function Allows({ ctx, list, now }) {
  return list.map(a => h('article', { key: `${str(a.path)}|${str(a.id)}`, className: 'fm-box', 'data-tone': 'bounced' },
    h('div', { className: 'fm-meta' }, h('span', { className: 'fm-repo' }, str(a.repository)), h(Pill, { tone: 'bounced' }, 'Asks for your OK')),
    h('p', { className: 'fm-name' }, capital(str(a.label))),
    h('p', { className: 'fm-this-path' }, placeOf(a)),
    a.marked_line ? h('pre', { className: 'fm-run-output' }, str(a.marked_line)) : null,
    h(Decide, { ctx, id: a.id, path: a.path, covers: a.covers, place: placeOf(a) })))
}

// ── the repository's menu ──

function RepoMenu({ ctx, sid, label, scope }) {
  const [open, setOpen] = useState(false)
  const [typed, setTyped] = useState('')
  const read = useRead(open ? sid : null, { what: 'repositories' }, scope)
  const list = listOf(read.data && read.data.repositories)
  const found = typed.trim().toLowerCase()
  const shown = found ? list.filter(r => `${str(r.name)} ${str(r.path)}`.toLowerCase().includes(found)) : list
  const isPath = /^(~|\/|[A-Za-z]:[\\/])/.test(typed.trim())
  const button = useRef(null)
  const close = () => {
    setOpen(false)
    setTyped('')
    safe(() => button.current.focus(), null)
  }
  const use = path => {
    close()
    void perform(ctx, { command: `/foreman use ${path}`, act: { action: 'use', path }, quiet: true }, sid)
  }
  return h('div', { className: 'fm-menu-wrap', onKeyDown: e => { if (e.key === 'Escape') close() } },
    h('button', { type: 'button', ref: button, className: 'fm-run-show fm-menu-button', 'aria-expanded': open, 'aria-label': 'Choose the repository of this chat', onClick: () => setOpen(!open) },
      label, h('span', { className: 'fm-caret', 'data-open': open ? 'true' : 'false', 'aria-hidden': true }, '›')),
    open ? h('div', { className: 'fm-menu' },
      h('input', { className: 'fm-input', type: 'text', value: typed, placeholder: 'Search, or paste a path…', 'aria-label': 'Search a repository, or type its path', autoFocus: true, spellCheck: false,
        onChange: e => setTyped(e.target.value), onKeyDown: e => { if (e.key === 'Enter' && (isPath || shown.length === 1)) use(isPath ? typed.trim() : str(shown[0].path)) } }),
      shown.map(r => h('button', { key: str(r.path), type: 'button', className: 'fm-row', 'aria-current': r.current === true ? 'true' : undefined, title: str(r.why), onClick: () => use(str(r.path)) },
        h('span', { className: 'fm-meta' }, h('span', { className: 'fm-row-title' }, str(r.name)), r.current ? h('span', { className: 'fm-pill', 'data-tone': 'owner' }, 'This one') : r.trials === true ? h(Pill, { tone: 'rejected' }, 'For trials') : whole(r.waiting) ? h(Pill, { tone: 'owner' }, `${r.waiting} waiting`) : null),
        h('span', { className: 'fm-row-sub' }, str(r.path)))),
      isPath ? h('button', { type: 'button', className: 'fm-row', onClick: () => use(typed.trim()) }, h('span', { className: 'fm-row-title' }, `Use ${typed.trim()}`)) : null,
      !shown.length && !isPath ? (read.data ? h('p', { className: 'fm-note' }, 'None found. Paste its path.') : h(Note, { read, what: 'your repositories' })) : null,
      h('p', { className: 'fm-note' }, 'It counts for this chat; other chats keep theirs.')) : null)
}

// Above a chat box (composer.top), for that chat only: tiled chats each get their own.
function Strip({ ctx, store }) {
  const state = useValue(store)
  const session = sdk.useComposerSession() || {}
  const ids = [session.sessionId, session.storedSessionId].filter(id => typeof id === 'string' && id)
  const seen = useValue($seen)
  const chat = ids[0] || ''
  useEffect(() => { // while it is on screen, its commands are asked for
    if (!chat) return undefined
    $strips.set([...$strips.get(), chat])
    return () => { const all = [...$strips.get()]; all.splice(all.indexOf(chat), 1); $strips.set(all) }
  }, [chat])
  const runs = runsOf(state, seen).filter(r => !r.read && r.chats.some(s => ids.includes(s))).slice(0, 3)
  const where = useWhere(ids[0] || null)
  const target = where && where.target
  useEffect(() => { if (where) learnChat(session.storedSessionId, session.sessionId, where) }, [where, session.storedSessionId])
  if (!runs.length && !target) return null
  return h('div', { className: 'fm-strip', role: 'group', 'aria-label': 'Foreman' },
    target ? h(StripWhere, { ctx, state, where, sid: ids[0] }) : null,
    runs.map(run => h(Run, { key: run.id, ctx, run, at: run.at, sessionId: session.sessionId || session.storedSessionId })))
}

// ─── the chat list: what waits in each chat, and that Foreman works there ─────────────────────────────────────────

const MAX_CHATS = 200
// chat's lasting id -> { path, name, ids, live }: which repository Foreman acts on there, learned as chats are visited
// (Hermes gives a row its chat's id and nothing else). A chat not visited yet shows nothing.
const $chats = atom({})

function learnChat(stored, live, where) {
  if (!str(stored)) return
  const all = $chats.get()
  const next = where.target ? { path: where.target.path, name: where.target.name, ids: where.ids.slice(0, 50), live: str(live) } : null
  if (JSON.stringify(all[stored] || null) === JSON.stringify(next)) return
  const chats = { ...all }
  delete chats[stored] // the newest goes last
  if (next) chats[stored] = next
  for (const old of Object.keys(chats).slice(0, Math.max(0, Object.keys(chats).length - MAX_CHATS))) delete chats[old]
  $chats.set(chats)
}

// The marked findings that wait for the person's yes or no.
const asksOf = state => listOf(state.snapshot && state.snapshot.asks).filter(a => str(a.id))

const yoursOf = items => sortItems(items).filter(r => r.group === 'owner').map(r => r.item)
// The change that a merge question is about, among those that wait: the two are one thing to decide.
const askedOf = (yours, run) => (run.card ? cardOn(yours, run.card.repo, run.card.number) : null)
// A question that still waits: Foreman does not count one about a change that is in its history already.
const openQuestion = (items, run) => isQuestion(run) && (askedOf(items, run) || {}).view !== 'history'

function ChatBadge({ store, sessionId }) {
  const state = useValue(store)
  const chat = useValue($chats)[sessionId]
  const seen = useValue($seen)
  const own = [sessionId, chat && chat.live].filter(Boolean)
  const runs = runsOf(state, openSeen(state, seen)).filter(r => !r.read && r.chats.some(s => own.includes(s))) // of a chat on screen only
  const yours = chat ? yoursOf(itemsOf(state).filter(i => i && (chat.ids.includes(i.id) || str(i.root) === chat.path))) : []
  const waits = yours.length + runs.filter(r => openQuestion(itemsOf(state), r) && !askedOf(yours, r)).length +
    (chat ? asksOf(state).filter(a => str(a.root) === chat.path).length : 0)
  if (waits) {
    const words = `Foreman: ${waits} ${waits === 1 ? 'waits' : 'wait'} for you${chat ? ` in ${chat.name}` : ''}`
    return h('span', { className: 'fm-badge', title: words, role: 'img', 'aria-label': words }, String(waits))
  }
  return runs.some(r => r.state === 'running') ? h('span', { className: 'fm-badge-dot', title: 'Foreman is working', role: 'img', 'aria-label': 'Foreman is working' }) : null
}

// ─── notices of this computer ─────────────────────────────────────────────────────────────────────────────────────

const $notices = atom(false) // off until the person turns it on, on this computer

// What waits, { id, what: the thing to decide } each, and of a change { change, head, repo, old, off }; null when it is not
// known. `old`: a pull request that was already open when Foreman first asked GitHub about its repository, and that nobody
// asks about; and a question in the first answer of a chat (none of its chats is in `heard`): it waited there already, and
// opening a chat, or coming back to it, is not news. `off`: put off.
function waitingNow(state, heard) {
  if (!state.snapshot || PROBLEMS[state.snapshot.problem] || (boxOf(state) || {}).problem) return null
  const items = itemsOf(state)
  const yours = yoursOf(items)
  return [...sortItems(items).filter(r => r.group === 'owner' || r.group === 'later').map(({ item: i, group }) => ({ change: true, id: i.id, what: i.id, repo: i.repo,
    head: i.target.kind === 'pr' ? str(i.head) : '', old: i.baseline === true && i.why === 'ready', off: group === 'later' })),
  ...runsOf(state).filter(r => openQuestion(items, r) && !r.read).map(r => ({ id: r.id, what: (askedOf(yours, r) || r).id, old: !r.chats.some(chat => heard.includes(chat)) })),
  ...asksOf(state).map(a => ({ id: str(a.id), what: str(a.id) }))]
}

const MAX_TOLD = 1000

// One notice when something new waits. It names nothing: it may show on a locked screen. Hermes shows it only while the
// person is away from it, and only if its own setting for plugins' notices is on.
function watchNotices(ctx, store) {
  let known = null // { ids, counted: Foreman counts by itself, unasked: the repositories GitHub was never asked about }
  // The changes that were in the list once, by id, with its commit: one that leaves it and comes back (put off and put
  // back, for one) is news again only with another commit. A question or an exception asked again is a new one.
  const told = new Map()
  let heard = [] // the chats on screen that had answered about their commands
  const look = state => {
    const now = waitingNow(state, heard)
    if (!now) return
    const box = boxOf(state)
    // The first list is where it starts from: nothing of it is news. Neither is the first one of a Foreman that was
    // updated meanwhile and counts another way, nor what was already open when GitHub is first asked.
    const before = known && known.counted === Boolean(box) ? known : null
    const isNew = x => !x.off && !x.old && !(x.repo && before.unasked.includes(x.repo)) && (x.change ? !told.has(x.id) || Boolean(x.head && told.get(x.id) && told.get(x.id) !== x.head) : !before.ids.includes(x.id))
    const news = before ? new Set(now.filter(isNew).map(x => x.what)).size : 0
    for (const x of now.filter(y => y.change)) {
      const head = x.head || told.get(x.id) || ''
      told.delete(x.id) // the newest goes last
      told.set(x.id, head)
    }
    for (const id of [...told.keys()].slice(0, Math.max(0, told.size - MAX_TOLD))) told.delete(id)
    known = { ids: now.map(x => x.id), counted: Boolean(box), unasked: box ? box.unchecked.filter(u => u.why === 'not asked yet').map(u => u.repo) : [] }
    heard = Object.keys(state.runs || {}).filter(chat => !state.runs[chat].failed)
    if (!news || ctx.storage.get('notices', false) !== true) return // asked again: another window may have turned them off
    safe(() => ctx.os.notify({ title: 'Foreman', body: news === 1 ? 'Something waits for your decision.' : `${news} things wait for your decision.`,
      onActivate: () => { $open.set(null); $view.set('you'); reveal(ctx) } }), null)
  }
  const watch = state => safe(() => look(state), null) // a bad snapshot is the pane's to say
  watch(store.get())
  ctx.onDispose(store.listen(watch))
}

// A review started from this window ended: it is said once, wherever the person is in Hermes by then. Its result waits above
// the chat box of the chat it was asked from.
function watchReviews(ctx, store) {
  const told = new Set()
  const look = state => {
    for (const run of runsOf(state)) {
      if (told.has(run.id) || run.state === 'running' || !$started.get().includes(run.id) || !run.command.startsWith('/foreman review')) continue
      told.add(run.id)
      notify(`${run.command} ${RUN_WORDS[run.state]}. ${run.headline}`.trim())
    }
  }
  ctx.onDispose(store.listen(state => safe(() => look(state), null)))
}

// ─── the settings page ────────────────────────────────────────────────────────────────────────────────────────────

const canOpenSettings = ctx => typeof ctx.registerSettingsPage === 'function' && typeof host.navigate === 'function' && typeof sdk.pluginSettingsHref === 'function'
const openSettings = () => void safe(() => host.navigate(sdk.pluginSettingsHref(ID)), null)

const LOST_MS = 20000
const LEVELS = [['off', 'When I ask'], ['merge', 'Suggest before a merge'], ['finish', 'Every turn']]
const LEVEL_SAYS = {
  off: 'A review runs only when you ask for one. This is how it comes installed.',
  merge: 'A merge without a review of that change suggests to review it first.',
  finish: 'Every coding turn of the agent is reviewed, and a merge without a review suggests one first.' }

// Hermes's own settings row where this desktop has it, so the page lines up with the others.
function Row({ title, description, action }) {
  if (sdk.ListRow) return h(sdk.ListRow, { title, description, action })
  return h('div', { className: 'fm-set' }, h('div', null, h('p', { className: 'fm-set-title' }, title), h('div', { className: 'fm-reason-why' }, description)), h('div', { className: 'fm-actions' }, action))
}

function Toggle({ label, checked, onChange, disabled }) {
  if (sdk.Switch) return h(sdk.Switch, { 'aria-label': label, checked, disabled, onCheckedChange: onChange })
  return h('input', { type: 'checkbox', 'aria-label': label, checked, disabled, onChange: e => onChange(e.target.checked) })
}

// Hermes's own model menu, the one of the chat box: it lists what is configured, and a choice is Foreman's to save.
const MENU = ['DropdownMenu', 'DropdownMenuTrigger', 'DropdownMenuContent', 'ModelCatalogMenu', 'ModelMenuCloseContext']
const hasModelMenu = () => MENU.every(name => sdk[name])

function ReviewerMenu({ sid, profile, who, off, disabled, onPick }) {
  const [open, setOpen] = useState(false)
  const shell = typeof sdk.usePortalShell === 'function' ? sdk.usePortalShell() : false
  const controller = {
    allowSpeed: false,
    // Hermes's menu does nothing on the row it marks: its own pick is not marked, so that it can be chosen here too.
    current: { effort: '', fast: false, model: who.source === 'setting' ? str(who.model) : '', provider: who.source === 'setting' ? str(who.provider) : '' },
    presetFor: () => ({}),
    applyPreset: () => {},
    select: (model, provider) => { onPick(str(provider), str(model)) },
    setOptions: () => notify('Foreman’s review has no effort of its own: only the model is chosen here.')
  }
  return h(sdk.DropdownMenu, { modal: !shell, open, onOpenChange: next => setOpen(next && !off) },
    h(sdk.DropdownMenuTrigger, { asChild: true }, h(Button, { size: 'sm', variant: 'outline', ...hold(off, disabled) }, 'Choose a model…')),
    h(sdk.DropdownMenuContent, { align: 'end', className: 'w-72 p-0' },
      h(sdk.ModelMenuCloseContext.Provider, { value: () => setOpen(false) },
        h(sdk.ModelCatalogMenu, { controller, request: (method, params) => host.request(method, params), sessionId: sid, ...(profile ? { profile } : {}) }))))
}

function SettingsPage({ ctx, store }) {
  const sid = useValue(hostState('focusedSessionId')) || null
  const read = useRead(sid, { what: 'settings' }, '', false)
  const state = useValue(store)
  const notices = useValue($notices)
  const [last, setLast] = useState('')
  const run = last && runsOf(state).find(r => r.id === last)
  const [lost, setLost] = useState('')
  const working = Boolean(last) && last !== lost && (!run || run.state === 'running')
  const done = run && run.state !== 'running' ? run.headline : last && last === lost ? 'Foreman did not say how it went. What you see is what is saved now.' : ''
  useEffect(() => { // its record may never come: the gateway restarted, or the chat on screen is another profile's
    if (!last) return undefined
    const t = setTimeout(() => { setLost(last); read.again() }, LOST_MS)
    return () => clearTimeout(t)
  }, [last])
  useEffect(() => { if (done) { read.again(); markSeen(last) } }, [done]) // it is read here
  const local = h(Row, { key: 'here', title: 'Notify me on this computer',
    description: 'A system notice when something waits for your decision and you are not looking at Hermes. It never names the repository. Hermes’s own setting for plugin notices has to be on too.',
    action: h(Toggle, { label: 'Notify me on this computer', checked: notices, onChange: on => { $notices.set(on); safe(() => ctx.storage.set('notices', on), null) } }) })
  const d = read.data && read.data.auto_review ? read.data : null
  if (!d) {
    return h('div', { className: 'fm fm-page' }, local,
      sid ? h(Note, { read: read.data && !read.data.problem ? { ...read, failed: true, why: 'This Foreman does not have a settings page yet: update it.' } : read, what: 'its settings' })
        : h('p', { className: 'fm-note' }, 'Open a chat to see the settings of its profile.'))
  }
  const fixed = !d.can_save || read.failed === true // what is shown may not be what is saved
  const off = fixed || working
  const profile = str(hostState('profile').get())
  const start = async (command, act) => {
    if (working) return
    const id = await perform(ctx, { form: true, quiet: true, command, act }, sid)
    if (id) setLast(id)
  }
  const set = (key, value) => start(`the change of ${key}`, { action: 'set', key, value })
  const b = d.max_bounces
  const minutes = d.review_minutes && Number.isFinite(d.review_minutes.value) ? d.review_minutes.value : 0 // not there: an older Foreman
  const minutesChosen = minutes ? d.review_minutes.chosen : 0 // 0: Hermes's own limit counts
  const who = d.reviewer
  const n = d.notify
  const pick = who.pick || {} // not there: a Foreman from before it could be chosen here
  const choose = Boolean(pick.model && hasModelMenu())
  const inHermes = 'Settings → Models → Auxiliary → Foreman review'
  const how = choose ? (who.source === 'setting' ? 'Chosen here.' : `Hermes’s own pick, from ${inHermes}.`)
    : pick.model === false && hasModelMenu() ? `Choose it in ${inHermes}. To choose it here, let Foreman use another model: hermes plugins enable foreman, in a terminal.`
      : `Choose it with Hermes’s other models: ${inHermes}.`
  const setReviewer = (provider, model) => start('the change of the reviewer', { action: 'reviewer', provider, model })
  const reviewer = !who.name ? 'There is none now.' : `Now: ${who.name}${who.same_model === true ? ', the same model that writes the code: another one finds more' : who.same_model === false ? ', not the one that writes the code' : ''}.`
  return h('div', { className: 'fm fm-page' },
    h('p', { className: 'fm-note' }, `These are the settings of the profile of the chat you have open${profile ? `: ${profile}` : ''}.`),
    read.failed ? h(Note, { read, what: 'its settings' }) : null,
    h(Row, { title: 'When a second model reviews', description: `${LEVEL_SAYS[d.auto_review.value] || ''} A merge never waits for a model. Each review spends tokens of the reviewer; the same change is not paid twice.`.trim(),
      action: h('div', { className: 'fm-actions', role: 'group', 'aria-label': 'When a second model reviews' }, LEVELS.map(([id, label]) => h(Button, { key: id, size: 'sm', ...hold(off, fixed),
        variant: d.auto_review.value === id ? 'default' : 'outline', 'aria-pressed': d.auto_review.value === id, onClick: () => { if (d.auto_review.value !== id) void set('auto_review', id) } }, label))) }),
    h(Row, { title: 'Times a change goes back to the agent', description: `With a review every turn: how many times before it is handed to you.${b.hermes && b.used < b.value ? ` Hermes stops at ${b.hermes}, so that is what counts.` : ''}`,
      action: h('div', { className: 'fm-actions', role: 'group', 'aria-label': 'Times a change goes back to the agent' },
        h(Button, { size: 'sm', variant: 'outline', 'aria-label': 'One less', ...hold(off, fixed || b.value <= b.min), onClick: () => { if (b.value > b.min) void set('max_bounces', Math.min(b.value - 1, b.max)) } }, '−'),
        h('span', { className: 'fm-count', 'aria-live': 'polite' }, String(b.value)),
        h(Button, { size: 'sm', variant: 'outline', 'aria-label': 'One more', ...hold(off, fixed || b.value >= b.max), onClick: () => void set('max_bounces', b.value + 1) }, '+')) }),
    minutes ? h(Row, { title: 'Minutes for the reviewer', description: `How long a review may take, all its tries together. Now: ${minutes === 1 ? '1 minute' : `${minutes} minutes`}${minutesChosen ? '' : ', from Hermes’s own limit for Foreman review'}. A slow or reasoning model may need more on a large change. After it Foreman cancels the call; a Hermes that runs its plugins apart may still finish the tries it began.${d.auto_review.value === 'finish' ? ' With a review every turn, Hermes also stops the agent’s tool at 7 minutes in all, unless you raise its timeouts.tools.sequential_call.' : ''}`,
      action: h('div', { className: 'fm-actions', role: 'group', 'aria-label': 'Minutes for the reviewer' }, [0, 3, 5, 10, 20, 30].map(m => h(Button, { key: m, size: 'sm', ...hold(off, fixed),
        variant: minutesChosen === m ? 'default' : 'outline', 'aria-pressed': minutesChosen === m, 'aria-label': m ? `${m} minutes` : 'Hermes’s limit', onClick: () => { if (minutesChosen !== m) void set('review_minutes', m) } }, m ? String(m) : 'Hermes’s'))) }) : null,
    h(Row, { title: 'Reviewer', description: [reviewer, ...listOfText(who.notes), how].join(' '),
      action: choose || pick.chosen ? h('div', { className: 'fm-actions' },
        pick.chosen ? h(Button, { size: 'sm', variant: 'outline', ...hold(off, fixed), onClick: () => void setReviewer('', '') }, 'Use Hermes’s pick') : null,
        choose ? h(ReviewerMenu, { sid, profile, who, off, disabled: fixed, onPick: (provider, model) => void setReviewer(provider, model) }) : null) : undefined }),
    local,
    h(Row, { title: 'Notify me on my phone', description: [n.valid ? `A message from your Hermes bot to ${n.destination} when a pull request waits for you, is merged or is rejected.`
      : 'A message from your Hermes bot. First say where: type /foreman notify on telegram in a chat, or fill in “Notify where” in this plugin’s agent settings.',
    n.last ? `Last one: ${n.last.sent ? 'sent' : `not sent (${str(n.last.why_not)})`}, ${agoSeconds(n.last.age)}.` : ''].filter(Boolean).join(' '),
    action: h('div', { className: 'fm-actions' },
      n.valid ? h(Button, { size: 'sm', variant: 'outline', ...hold(working, false), onClick: () => void start('the test notice', { action: 'notify_test' }) }, 'Send a test') : null,
      h(Toggle, { label: 'Notify me on my phone', checked: n.on === true, disabled: fixed || (!n.valid && !n.on), onChange: on => void set('notify', on ? 'on' : 'off') })) }),
    h('p', { className: 'fm-note', role: 'status' }, working ? 'Working…' : done || (d.can_save ? '' : 'This Hermes cannot save a plugin’s settings from here: use its own form, in this plugin’s agent settings.')))
}

// While it works a button only looks off: one that is disabled loses the keyboard's focus, and it is pressed again.
const hold = (off, disabled) => ({ disabled, 'aria-disabled': off || undefined, className: off && !disabled ? 'fm-held' : undefined })
const listOfText = v => (Array.isArray(v) ? v.map(str).filter(Boolean) : [])
const agoSeconds = s => ago(new Date(Date.now() - (Number.isFinite(s) ? s : 0) * 1000).toISOString(), Date.now()) || 'just now'

function Chip({ ctx, store }) {
  const state = useValue(store)
  const box = boxOf(state)
  const c = box ? box.counts : countsOf(itemsOf(state))
  if (!box) c.owner += asksOf(state).length // a finding to allow or not is the person's turn too
  const tone = c.owner ? 'owner' : c.blocked ? 'blocked' : c.moving ? 'moving' : 'idle'
  const runs = runsOf(state, useValue($seen))
  const working = runs.filter(r => r.state === 'running').length
  const asking = box ? 0 : runs.filter(r => isQuestion(r) && !r.read).length // Foreman's number has them
  const unread = runs.filter(r => r.state !== 'running' && r.state !== 'choose' && r.state !== 'confirm' && !r.read).length
  const line = c.owner ? `${c.owner} waiting for you` : c.blocked ? `${c.blocked} blocked` : c.moving ? `${c.moving} in progress` : ''
  const text = [asking ? plural(asking, 'needs an answer', 'need an answer') : '', working ? `${working} working` : '', unread ? `${unread} to read` : '', line].filter(Boolean).join(' · ')
  return h('button', { type: 'button', className: 'fm-chip', 'data-tone': tone, onClick: () => reveal(ctx),
    title: box ? `Foreman: ${text ? `${text}. ` : ''}${box.sentence}` : text ? `Foreman: ${text}` : 'Foreman: nothing on the line',
    'aria-label': text || box ? `Foreman: ${text || box.sentence}. Show the line.` : 'Foreman. Show the line.' },
  h('span', { className: 'fm-chip-dot', 'aria-hidden': true }),
  h('span', null, 'Foreman'),
  text ? h('span', { className: 'fm-chip-text' }, `· ${text}`) : null)
}

// The blast wall inside our own contributions: a render error in the panel or the chip shows a small card with a
// Reload button (a fresh render from the current data) instead of reaching the host's boundary.
class Guard extends Component {
  constructor(props) {
    super(props)
    this.state = { failed: false }
  }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidCatch(error) {
    safe(() => console.warn('[foreman] the panel hit an error and shows its reload card', error), null)
  }

  render() {
    if (!this.state.failed) return this.props.children
    if (this.props.quiet) return null // the strip: nothing above the chat box rather than a card in its way
    const reload = () => this.setState({ failed: false })
    if (this.props.chip) {
      return h('button', { type: 'button', className: 'fm-chip', 'data-tone': 'idle', onClick: reload,
        title: 'Foreman hit an error. Click to reload.', 'aria-label': 'Foreman hit an error. Reload.' },
      h('span', { className: 'fm-chip-dot', 'aria-hidden': true }), h('span', null, 'Foreman · reload'))
    }
    return h('div', { className: 'fm' },
      h('div', { className: 'fm-empty', role: 'alert' },
        h('p', { className: 'fm-empty-title' }, 'Foreman panel hit an error'),
        h('p', { className: 'fm-empty-text' }, 'Nothing on the line changed; only this view failed to draw.'),
        h('button', { type: 'button', className: 'fm-group-toggle', onClick: reload }, 'Reload')))
  }
}

// ─── styles: theme variables only, so every theme and both modes repaint it ───────────────────────────────────────

const CSS = `
.fm,.fm-chip,.fm-strip{--fm-ok:var(--ui-green);--fm-bad:var(--ui-red);--fm-warn:var(--ui-yellow);--fm-err:var(--ui-orange);--fm-act:var(--ui-accent)}
.fm{container-type:inline-size;display:flex;flex-direction:column;height:100%;min-height:0;color:var(--ui-text-secondary);font-size:12px;line-height:1.45}
.fm *{box-sizing:border-box}
.fm [data-tone=owner],.fm-chip[data-tone=owner],.fm [data-tone=moving],.fm-chip[data-tone=moving]{--fm-tone:var(--fm-act)}
.fm [data-tone=blocked],.fm-chip[data-tone=blocked]{--fm-tone:var(--fm-bad)}
.fm [data-tone=bounced]{--fm-tone:var(--fm-warn)}
.fm [data-tone=merged]{--fm-tone:var(--fm-ok)}
.fm [data-tone=rejected],.fm-chip[data-tone=idle]{--fm-tone:var(--ui-text-quaternary)}
.fm-head{display:flex;flex-direction:column;gap:6px;padding:11px 14px 10px;border-bottom:1px solid var(--ui-stroke-tertiary)}
.fm-head-do{display:flex;flex-shrink:0;gap:6px;margin-left:auto}
.fm-head-do .fm-run-show{margin-left:0}
.fm-label{display:flex;flex-direction:column;gap:6px}
.fm-sides{flex:1;min-height:0;display:flex;flex-direction:column;overflow-y:auto}
.fm-sides>.fm-scroll{flex:none;overflow:visible}
.fm-sides>.fm-side{order:-1}
@container (min-width: 720px){
.fm-sides>.fm-scroll{width:100%;max-width:760px;margin:0 auto;box-sizing:border-box}
.fm-sides[data-open]{display:grid;grid-template-columns:minmax(300px,2fr) minmax(0,3fr);overflow:hidden}
.fm-sides[data-open]>.fm-scroll{max-width:none;margin:0;overflow-y:auto;overflow-x:hidden}
.fm-sides>.fm-side{order:0;border-left:1px solid var(--ui-stroke-tertiary)}
.fm-side>.fm-view{max-width:760px}
}
.fm-head-row{display:flex;align-items:baseline;gap:8px;min-width:0}
.fm-title{margin:0;font-size:13px;font-weight:600;line-height:1.2;color:var(--ui-text-primary)}
.fm-sub{min-width:0;margin:0;overflow:hidden;text-overflow:ellipsis;font-size:10.5px;color:var(--ui-text-quaternary);white-space:nowrap}
.fm-stale{margin-left:auto;font-size:10.5px;color:var(--ui-text-quaternary);white-space:nowrap}
.fm-first{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 8px}
.fm-first p{margin:0}
.fm-first-line{flex:1 1 100%;min-width:0;font-size:15px;font-weight:600;line-height:1.3;color:var(--ui-text-primary);overflow-wrap:anywhere}
.fm-first-detail{flex:1 1 220px;min-width:0;font-size:11.5px;color:var(--ui-text-tertiary);overflow-wrap:anywhere}
.fm-waits-why{display:flex;flex-direction:column;gap:2px;margin-top:4px}
.fm-waits-why p{margin:0}
.fm-counts{display:flex;flex-wrap:wrap;gap:3px 12px;margin:0;padding:0;list-style:none}
.fm-counts:empty{display:none}
.fm-count{display:inline-flex;align-items:center;gap:5px;font-size:11px;color:var(--ui-text-secondary);white-space:nowrap}
.fm-count::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--fm-tone)}
.fm-scroll{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;padding:4px 12px 18px;display:flex;flex-direction:column}
.fm-list{display:flex;flex-direction:column;gap:8px}
.fm-group-label{margin:10px 2px 0;font-size:10.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--ui-text-quaternary)}
.fm-group-toggle{align-self:flex-start;display:flex;align-items:center;gap:6px;margin:0;padding:2px;background:none;border:0;border-radius:4px;font:inherit;font-size:10.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--ui-text-quaternary);cursor:pointer;text-align:left}
.fm-group-toggle:hover{color:var(--ui-text-secondary)}
.fm-group-toggle:focus-visible,.fm-st:focus-visible,.fm-chip:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}
.fm-caret{display:inline-block;font-size:13px;line-height:1;transition:transform .2s ease}
.fm-caret[data-open=true]{transform:rotate(90deg)}
.fm-cards{display:flex;flex-direction:column;gap:8px}
.fm-card{position:relative;padding:10px 12px 12px;border:1px solid var(--ui-stroke-tertiary);border-radius:8px;background:var(--ui-bg-quinary);animation:fm-enter .26s ease-out both}
.fm-card[data-tone=owner]{border-color:color-mix(in srgb,var(--fm-act) 42%,var(--ui-stroke-tertiary));box-shadow:0 0 0 3px color-mix(in srgb,var(--fm-act) 9%,transparent)}
.fm-card[data-tone=blocked]{border-color:color-mix(in srgb,var(--fm-bad) 38%,var(--ui-stroke-tertiary))}
.fm-card[data-tone=bounced]{border-color:color-mix(in srgb,var(--fm-warn) 42%,var(--ui-stroke-tertiary))}
.fm-card[data-compact=true]{padding:8px 12px 6px;background:transparent}
.fm-card[data-compact=true] .fm-name{font-size:12px;-webkit-line-clamp:1}
.fm-meta{display:flex;align-items:center;gap:6px;min-width:0;font-size:11px;color:var(--ui-text-tertiary)}
.fm-repo{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:10.5px}
.fm-ref{flex:0 1 auto;min-width:0;max-width:45%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:10.5px;color:var(--ui-text-secondary)}
.fm-pill{flex-shrink:0;margin-left:auto;padding:1px 8px;border-radius:999px;font-size:10.5px;font-weight:600;line-height:16px;white-space:nowrap;color:var(--fm-tone);background:color-mix(in srgb,var(--fm-tone) 12%,transparent);border:1px solid color-mix(in srgb,var(--fm-tone) 28%,transparent);animation:fm-pop .45s ease-out both}
.fm-ci{flex-shrink:0;margin-left:auto;font-size:11px;color:var(--ui-text-tertiary)}
.fm-ref[data-pr=true]{flex-shrink:0;max-width:none}
.fm-name{margin:4px 0 0;font-size:13px;font-weight:500;line-height:1.35;color:var(--ui-text-primary);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.fm-line{position:relative;margin:10px -4px 0;padding-top:24px}
.fm-track,.fm-seg{position:absolute;top:36px;height:2px;border-radius:2px}
.fm-track{left:10%;right:10%;background:var(--ui-stroke-secondary)}
.fm-seg{width:20%;transition:background-color .35s ease}
.fm-seg[data-s=done]{background:color-mix(in srgb,var(--fm-ok) 75%,transparent)}
.fm-seg[data-s=bounce]{background-image:repeating-linear-gradient(90deg,var(--fm-warn) 0 6px,transparent 6px 10px);background-size:20px 2px;animation:fm-flow-back .9s linear infinite}
.fm-stations{position:relative;z-index:1;display:grid;grid-template-columns:repeat(5,minmax(0,1fr))}
.fm-st{--fm-c:var(--ui-text-quaternary);display:flex;flex-direction:column;align-items:center;gap:2px;min-width:0;padding:0 1px 2px;border-radius:6px;outline:none}
.fm-st[data-kind=ok]{--fm-c:var(--fm-ok)}
.fm-st[data-kind=bad]{--fm-c:var(--fm-bad)}
.fm-st[data-kind=warn]{--fm-c:var(--fm-warn)}
.fm-st[data-kind=error]{--fm-c:var(--fm-err)}
.fm-st[data-kind=active]{--fm-c:var(--fm-act)}
.fm-st[data-kind=idle]{--fm-c:var(--ui-text-tertiary)}
.fm-dot{position:relative;display:grid;place-items:center;width:26px;height:26px;border-radius:50%;color:var(--fm-c);border:1.5px solid var(--fm-c);background:color-mix(in srgb,var(--fm-c) 14%,var(--ui-bg-editor))}
.fm-st[data-kind=idle] .fm-dot{border-color:var(--ui-stroke-primary);background:var(--ui-bg-editor)}
.fm-st[data-kind=skip] .fm-dot,.fm-st[data-kind=unknown] .fm-dot{border-style:dashed;background:var(--ui-bg-editor)}
.fm-st[data-active=true] .fm-dot::after{content:"";position:absolute;inset:-5px;border-radius:50%;border:2px solid var(--fm-c);opacity:0;animation:fm-pulse 1.9s ease-out infinite}
.fm-st-name{margin-top:2px;font-size:11px;font-weight:600;line-height:1.2;color:var(--ui-text-secondary);white-space:nowrap}
.fm-st-word{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:10px;line-height:1.2;color:var(--ui-text-tertiary)}
.fm-st[data-kind=ok] .fm-st-word,.fm-st[data-kind=bad] .fm-st-word,.fm-st[data-kind=active] .fm-st-word,.fm-st[data-kind=error] .fm-st-word{color:color-mix(in srgb,var(--fm-c) 82%,var(--ui-text-primary));font-weight:600}
.fm-st[data-kind=warn] .fm-st-word{color:color-mix(in srgb,var(--fm-c) 70%,var(--ui-text-primary));font-weight:600}
.fm-token{position:absolute;z-index:2;top:0;left:calc(10% + var(--fm-pos) * 20%);display:flex;flex-direction:column;align-items:center;transform:translateX(-50%);pointer-events:none;transition:left .5s cubic-bezier(.3,.7,.2,1)}
.fm-token[data-dir=back]{transition-duration:.75s;transition-timing-function:cubic-bezier(.5,0,.2,1)}
.fm-token-chip{max-width:76px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:0 7px;border-radius:999px;font-size:10px;font-weight:700;line-height:16px;color:var(--fm-tone);background:color-mix(in srgb,var(--fm-tone) 16%,var(--ui-bg-editor));border:1px solid color-mix(in srgb,var(--fm-tone) 55%,transparent)}
.fm-token-tip{width:0;height:0;margin-top:-1px;border-left:4px solid transparent;border-right:4px solid transparent;border-top:4px solid color-mix(in srgb,var(--fm-tone) 55%,transparent)}
.fm-events{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:4px}
.fm-events{padding-left:8px;border-left:1px solid var(--ui-stroke-tertiary)}
.fm-event{display:flex;gap:8px;font-size:11px;line-height:1.4;color:var(--ui-text-tertiary)}
.fm-event-at{flex-shrink:0;width:52px;color:var(--ui-text-quaternary);font-variant-numeric:tabular-nums}
.fm-event-text{min-width:0;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow-wrap:anywhere}
.fm-actions-wrap{margin-top:10px}
.fm-actions{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.fm-hint{margin:6px 0 0;font-size:10.5px;color:var(--ui-text-quaternary)}
.fm-empty{display:flex;flex-direction:column;align-items:center;gap:8px;margin:auto;padding:28px 12px;max-width:340px;text-align:center}
.fm-empty-title{margin:4px 0 0;font-size:13px;font-weight:600;color:var(--ui-text-primary)}
.fm-empty-text{margin:0 0 6px;font-size:11.5px;line-height:1.5;color:var(--ui-text-tertiary)}
.fm-note{margin:6px 0 0;font-size:10.5px;color:var(--ui-text-quaternary)}
.fm-mini{display:flex;align-items:center;color:var(--ui-text-quaternary)}
.fm-mini-st{display:flex;align-items:center}
.fm-mini-dot{display:grid;place-items:center;width:24px;height:24px;border-radius:50%;border:1.5px solid var(--ui-stroke-primary)}
.fm-mini-st:first-child .fm-mini-dot{color:var(--fm-act);border-color:var(--fm-act);animation:fm-glow 2.4s ease-in-out infinite}
.fm-mini-bar{width:22px;height:2px;background:var(--ui-stroke-secondary)}
.fm-loading{display:flex;flex-direction:column;gap:8px}
.fm-skel{display:flex;flex-direction:column;gap:8px;padding:12px;border:1px solid var(--ui-stroke-tertiary);border-radius:8px}
.fm-skel-bar,.fm-skel-line{display:block;height:9px;border-radius:4px;background:linear-gradient(90deg,var(--ui-bg-quaternary),var(--ui-bg-secondary),var(--ui-bg-quaternary));background-size:200% 100%;animation:fm-shimmer 1.4s linear infinite}
.fm-skel-short{width:45%}
.fm-skel-line{height:26px;margin-top:6px;border-radius:13px}
.fm-chip{display:inline-flex;align-items:center;gap:5px;height:100%;padding:0 6px;border:0;border-radius:4px;background:none;font:inherit;font-size:11px;line-height:1;color:var(--ui-text-tertiary);cursor:pointer;white-space:nowrap}
.fm-chip:hover{color:var(--ui-text-secondary);background:var(--ui-control-hover-background)}
.fm-chip-dot{width:6px;height:6px;border-radius:50%;background:var(--fm-tone,var(--ui-text-quaternary))}
.fm-chip[data-tone=owner] .fm-chip-text{color:var(--ui-text-secondary)}
.fm-chip[data-tone=owner] .fm-chip-dot{animation:fm-blink 2.2s ease-in-out infinite}
.fm-strip{display:flex;flex-direction:column;gap:4px;padding:4px 10px;font-size:12px;line-height:1.45;color:var(--ui-text-secondary)}
.fm-where,.fm-differs{display:flex;align-items:center;gap:8px;min-width:0;font-size:11.5px;color:var(--ui-text-tertiary)}
.fm-where b,.fm-differs b,.fm-this-line b{font-weight:600;color:var(--ui-text-primary)}
.fm-where-on{flex-shrink:0}
.fm-where-branch{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:10.5px}
.fm-where-wait{flex-shrink:0;padding:0 7px;border-radius:999px;font-size:10.5px;font-weight:600;line-height:16px;letter-spacing:0;text-transform:none;color:var(--fm-act);background:color-mix(in srgb,var(--fm-act) 12%,transparent)}
.fm-differs{flex-wrap:wrap;padding:7px 10px;border:1px solid color-mix(in srgb,var(--fm-bad) 42%,var(--ui-stroke-tertiary));border-radius:8px;color:var(--ui-text-secondary)}
.fm-differs .fm-run-show{margin-left:0}
.fm-this{display:flex;flex-direction:column;gap:4px;margin:8px 0 4px;padding:8px 12px 10px;border:1px solid var(--ui-stroke-tertiary);border-radius:8px;background:var(--ui-bg-quinary)}
.fm-this .fm-group-label{margin:0}
.fm-this-path{margin:0;overflow-wrap:anywhere;font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:11.5px;color:var(--ui-text-primary)}
.fm-this-line,.fm-this-waits{margin:0;overflow-wrap:anywhere}
.fm-this-line[data-ok=true]{color:color-mix(in srgb,var(--fm-ok) 82%,var(--ui-text-primary))}
.fm-this-waits{display:flex;gap:6px}
.fm-this-waits:empty{display:none}
.fm-tabs{display:flex;gap:2px;padding:2px;border-radius:6px;background:var(--ui-bg-quaternary)}
.fm-tab{flex:1;display:flex;align-items:center;justify-content:center;gap:6px;min-width:0;height:26px;padding:0 8px;border:0;border-radius:4px;background:none;font:inherit;font-size:12px;color:var(--ui-text-secondary);white-space:nowrap;cursor:pointer}
.fm-tab[aria-selected=true]{background:var(--ui-bg-editor);color:var(--ui-text-primary);font-weight:600;box-shadow:0 0 0 1px var(--ui-stroke-tertiary)}
.fm-tab-n{font-size:11px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--fm-act)}
.fm-tab:focus-visible,.fm-row:focus-visible,.fm-name-open:focus-visible,.fm-input:focus-visible{outline:2px solid var(--ui-accent);outline-offset:1px}
.fm-view{display:flex;flex-direction:column;gap:8px;padding-top:6px}
.fm-box{--fm-tone:var(--ui-text-tertiary);display:flex;flex-direction:column;gap:6px;padding:10px 12px;border:1px solid var(--ui-stroke-tertiary);border-radius:8px;background:var(--ui-bg-quinary)}
.fm-box p,.fm-part p{margin:0}
.fm-box .fm-run-output{margin:0}
.fm-box-title{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12.5px;font-weight:600;color:var(--ui-text-primary)}
.fm-part{display:flex;flex-direction:column;gap:6px;padding-top:10px;border-top:1px solid var(--ui-stroke-tertiary)}
.fm-crumb{display:flex;align-items:center;gap:6px;min-width:0}
.fm-crumb .fm-run-show{margin-left:0}
.fm-crumb .fm-box-title{flex:1}
.fm-open-title{margin:0;font-size:15px;font-weight:600;line-height:1.3;color:var(--ui-text-primary);overflow-wrap:anywhere}
.fm-rows,.fm-reasons,.fm-waits{display:flex;flex-direction:column;margin:0;padding:0;list-style:none}
.fm-rows>li+li{border-top:1px solid var(--ui-stroke-tertiary)}
.fm-row{display:flex;flex-direction:column;gap:2px;width:100%;min-width:0;padding:8px 4px;border:0;border-radius:4px;background:none;font:inherit;text-align:left;color:var(--ui-text-secondary);cursor:pointer}
.fm-row:hover:not(:disabled){background:var(--ui-control-hover-background)}
.fm-row:disabled{cursor:default}
.fm-row-title{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12.5px;font-weight:500;color:var(--ui-text-primary)}
.fm-row-sub{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11px;color:var(--ui-text-tertiary)}
.fm-reasons{gap:8px}
.fm-reason{display:flex;flex-direction:column;gap:3px;padding:8px 10px;border-radius:6px;background:var(--ui-bg-quaternary)}
.fm-reason p{margin:0;overflow-wrap:anywhere}
.fm-reason .fm-run-show{align-self:flex-start;margin-left:0}
.fm-reason-what{color:var(--ui-text-primary)}
.fm-reason-why{font-size:11.5px;color:var(--ui-text-secondary);overflow-wrap:anywhere}
.fm-waits{gap:4px;padding-left:16px;list-style:disc;font-size:11.5px;overflow-wrap:anywhere}
.fm-refresh{display:flex;align-items:center;gap:8px;margin:6px 0 0;font-size:11px;color:var(--ui-text-tertiary)}
.fm-refresh .fm-run-show{margin-left:0}
.fm-name-open{padding:0;border:0;border-radius:3px;background:none;font:inherit;color:inherit;text-align:left;cursor:pointer}
.fm-name-open:hover{text-decoration:underline}
.fm-menu-wrap{display:flex;flex-direction:column;align-items:flex-start;gap:6px}
.fm-menu-wrap .fm-menu-button{display:inline-flex;align-items:center;gap:6px;margin-left:0}
.fm-menu{align-self:stretch;display:flex;flex-direction:column;gap:2px;max-height:340px;overflow:auto;padding:6px;border:1px solid var(--ui-stroke-secondary);border-radius:8px;background:var(--ui-bg-editor)}
.fm-menu .fm-note{margin:4px}
.fm-row[aria-current=true]{background:color-mix(in srgb,var(--fm-act) 10%,transparent)}
.fm-input{width:100%;height:28px;padding:0 8px;border:1px solid var(--ui-stroke-secondary);border-radius:4px;background:var(--ui-bg-editor);font:inherit;color:var(--ui-text-primary)}
.fm-textarea{height:auto;min-height:72px;padding:6px 8px;line-height:1.4;resize:vertical}
.fm-check{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--ui-text-primary)}
.fm-part .fm-run-output{margin:0}
.fm-guide{margin:0;padding-left:18px;list-style:decimal;display:flex;flex-direction:column;gap:6px;text-align:left;font-size:12px;color:var(--ui-text-secondary)}
.fm-page{height:auto;gap:4px}
.fm-held{opacity:.55}
.fm-set{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;padding:12px 0;border-top:1px solid var(--ui-stroke-tertiary)}
.fm-set>:first-child{flex:1 1 260px;min-width:0}
.fm-set-title{margin:0 0 2px;font-size:13px;font-weight:500;color:var(--ui-text-primary)}
.fm-count{min-width:20px;text-align:center;font-size:13px;font-variant-numeric:tabular-nums;color:var(--ui-text-primary)}
.fm-badge{display:inline-flex;align-items:center;justify-content:center;min-width:16px;height:16px;padding:0 4px;border-radius:8px;background:color-mix(in srgb,var(--ui-accent) 18%,transparent);font-size:10.5px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--ui-text-primary)}
.fm-badge-dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--ui-accent)}
.fm-folds{display:flex;flex-direction:column;margin-top:6px;border-bottom:1px solid var(--ui-stroke-tertiary)}
.fm-folds:empty{display:none}
.fm-fold{display:flex;align-items:center;gap:6px;width:100%;min-height:34px;padding:0 2px;border:0;border-top:1px solid var(--ui-stroke-tertiary);background:none;font:inherit;font-size:12.5px;font-weight:600;color:var(--ui-text-primary);text-align:left;cursor:pointer}
.fm-fold:hover{background:var(--ui-control-hover-background)}
.fm-fold:focus-visible{outline:2px solid var(--ui-accent);outline-offset:-2px}
.fm-fold-n{font-size:11.5px;font-weight:500;font-variant-numeric:tabular-nums;color:var(--ui-text-tertiary)}
.fm-fold-note{margin-left:auto;font-size:11px;font-weight:400;color:var(--ui-text-tertiary)}
.fm-under{display:flex;flex-direction:column;align-items:flex-start;gap:8px;padding:0 0 10px 14px}
.fm-under>*{align-self:stretch}
.fm-under>.fm-run-show{align-self:flex-start;margin-left:0}
.fm-runs{display:flex;flex-direction:column;gap:6px;margin-bottom:6px}
.fm-run{--fm-c:var(--fm-act);display:flex;align-items:center;gap:8px;min-width:0}
.fm-run[data-state=done]{--fm-c:var(--ui-text-tertiary)}
.fm-run[data-state=choose]{--fm-c:var(--fm-warn)}
.fm-run[data-state=confirm]{--fm-c:var(--fm-act)}
.fm-confirm{--fm-tone:var(--fm-act);display:flex;flex-direction:column;gap:6px;padding:10px 12px;border:1px solid color-mix(in srgb,var(--fm-act) 42%,var(--ui-stroke-tertiary));border-radius:8px;background:var(--ui-bg-quinary)}
.fm-confirm p{margin:0}
.fm-confirm-what{font-size:11.5px;color:var(--ui-text-secondary);overflow-wrap:anywhere}
.fm-confirm-what code{font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);color:var(--ui-text-primary)}
.fm-confirm-warn{font-size:11.5px;color:color-mix(in srgb,var(--fm-warn) 70%,var(--ui-text-primary));overflow-wrap:anywhere}
.fm-confirm-notes{margin:0;padding-left:16px;font-size:11.5px;color:var(--ui-text-secondary);max-height:120px;overflow:auto;overflow-wrap:anywhere}
.fm-confirm-block{margin:0;max-height:260px;overflow:auto}
.fm-choose{display:flex;flex-direction:column;gap:6px;padding:8px 10px;border:1px solid color-mix(in srgb,var(--fm-warn) 42%,var(--ui-stroke-tertiary));border-radius:8px;background:var(--ui-bg-quinary)}
.fm-choose .fm-note{margin:0}
.fm-choose-q{min-width:0;overflow-wrap:anywhere;color:var(--ui-text-primary)}
.fm-choose-options{display:flex;flex-wrap:wrap;gap:6px}
.fm-choose-options .fm-run-show{margin-left:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fm-run[data-state=failed]{--fm-c:var(--fm-bad)}
.fm-run[data-state=interrupted]{--fm-c:var(--fm-warn)}
.fm-run-dot{flex-shrink:0;width:7px;height:7px;border-radius:50%;background:var(--fm-c)}
.fm-run[data-state=running] .fm-run-dot{animation:fm-blink 1.4s ease-in-out infinite}
.fm-run-command{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:11px;color:var(--ui-text-primary)}
.fm-run-word{flex-shrink:0}
.fm-run-time{flex-shrink:0;font-variant-numeric:tabular-nums;color:var(--ui-text-tertiary)}
.fm-run-text{flex:1 1 0;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ui-text-tertiary)}
.fm-run-show{flex-shrink:0;margin-left:auto;padding:1px 8px;border:1px solid var(--ui-stroke-secondary);border-radius:6px;background:none;font:inherit;font-size:11px;color:var(--ui-text-primary);cursor:pointer}
.fm-run-text+.fm-run-show{margin-left:0}
.fm-run-close{border-color:transparent;color:var(--ui-text-tertiary)}
.fm-run[data-read=true]{opacity:.72}
.fm-run-output{max-height:320px;overflow:auto;margin:6px 0 0;padding:8px 10px;border:1px solid var(--ui-stroke-tertiary);border-radius:6px;background:var(--ui-bg-quinary);font-family:var(--font-mono,ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);font-size:11px;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ui-text-secondary)}
.fm-run-show:hover{background:var(--ui-control-hover-background)}
.fm-run-show:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}
@keyframes fm-enter{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
@keyframes fm-pop{0%{transform:scale(.92);opacity:.4}60%{transform:scale(1.04);opacity:1}100%{transform:none}}
@keyframes fm-pulse{0%{transform:scale(.82);opacity:.6}100%{transform:scale(1.32);opacity:0}}
@keyframes fm-flow-back{to{background-position:-20px 0}}
@keyframes fm-shimmer{to{background-position:-200% 0}}
@keyframes fm-blink{0%,100%{opacity:1}50%{opacity:.35}}
@keyframes fm-glow{0%,100%{box-shadow:0 0 0 0 color-mix(in srgb,var(--fm-act) 0%,transparent)}50%{box-shadow:0 0 0 4px color-mix(in srgb,var(--fm-act) 18%,transparent)}}
@container (min-width: 600px){
  .fm-line{width:min(100%,620px);margin-left:auto;margin-right:auto}
}
.fm[data-motion=reduce] *,.fm[data-motion=reduce] *::after{animation:none!important;transition:none!important}
@media (prefers-reduced-motion: reduce){.fm *,.fm *::after,.fm-chip *,.fm-strip *{animation:none!important;transition:none!important}}
`

// ─── registration ─────────────────────────────────────────────────────────────────────────────────────────────────

export default {
  id: ID,
  name: 'Foreman',
  register(ctx) {
    // Idempotent: a reload disposes the previous incarnation first, but a copy left by a module the host could not
    // unload must not stack, so the one style element is found by its id and replaced.
    // Nothing before registerMany may throw: a throw in register() makes the host roll back every contribution, the
    // pane included, and a pane that is not registered is the one thing layout adoption cannot put back.
    safe(() => {
      if (typeof document === 'undefined') return
      document.getElementById(STYLE_ID)?.remove()
      const style = document.createElement('style')
      style.id = STYLE_ID
      style.setAttribute('data-plugin', ID)
      style.textContent = CSS
      document.head.append(style)
      ctx.onDispose(() => style.remove())
    }, null)

    safe(() => { // what was read or dismissed stays so after a reload
      const last = str(ctx.storage.get('view', ''))
      if (VIEWS.some(([id]) => id === last)) $view.set(last)
      const kept = ctx.storage.get('seen', [])
      $seen.set(Array.isArray(kept) ? kept.filter(id => RUN_ID.test(str(id))) : [])
      ctx.onDispose($seen.listen(ids => safe(() => ctx.storage.set('seen', ids), null)))
    }, null)
    safe(() => {
      $notices.set(ctx.storage.get('notices', false) === true)
      const chats = ctx.storage.get('chats', {})
      $chats.set(Object.fromEntries(Object.entries(chats && typeof chats === 'object' ? chats : {}).slice(-MAX_CHATS)
        .filter(([, c]) => c && typeof c === 'object' && str(c.path) && Array.isArray(c.ids))
        .map(([id, c]) => [id, { path: str(c.path), name: str(c.name), ids: c.ids.map(str), live: '' }]))) // a chat's live id is another one after a restart
      ctx.onDispose($chats.listen(all => safe(() => ctx.storage.set('chats', all), null)))
    }, null)

    const store = atom({ phase: 'loading', snapshot: null, error: null })
    let refreshNow = () => Promise.resolve()
    const refresh = () => refreshNow()

    ctx.registerMany([
      {
        id: PANE_ID,
        area: PANES_AREA,
        title: 'Foreman',
        data: { placement: 'right', width: '380px' },
        render: () => jsx(Guard, { children: jsx(Panel, { ctx, store, refresh }) })
      },
      ...(sdk.COMPOSER_AREAS && sdk.COMPOSER_AREAS.top && typeof sdk.useComposerSession === 'function' ? [{
        id: 'strip',
        area: sdk.COMPOSER_AREAS.top,
        render: () => jsx(Guard, { quiet: true, children: jsx(Strip, { ctx, store }) })
      }] : []),
      ...(sdk.SESSION_ROW_AREAS && sdk.SESSION_ROW_AREAS.trailing ? [{
        id: 'chat-badge',
        area: sdk.SESSION_ROW_AREAS.trailing,
        data: { render: ({ sessionId }) => jsx(Guard, { quiet: true, children: jsx(ChatBadge, { store, sessionId }) }) }
      }] : []),
      {
        id: 'chip',
        area: STATUSBAR_AREAS.right,
        order: 140,
        render: () => jsx(Guard, { chip: true, children: jsx(Chip, { ctx, store }) })
      },
      {
        id: 'show',
        area: PALETTE_AREA,
        data: { id: 'foreman.show', label: 'Foreman: show the line', keywords: ['foreman', 'pipeline', 'gate', 'review', 'merge'], run: () => reveal(ctx) }
      }
    ])

    // A remembered dismissal keeps adoption from ever placing the pane again (store.ts adoptContributedPanes skips
    // dismissed ids). For a one-pane plugin the user's own Close turns the plugin off instead of dismissing, so a
    // dismissal of this pane never comes from the user's tab ✕: forget it, so adoption puts the pane back where its
    // placement says, without fronting it or opening a side (host.undismissPane, desktop 0.23).
    safe(() => (typeof host.undismissPane === 'function' ? host.undismissPane(PANE_KEY) : null), null)

    safe(() => (typeof ctx.registerSettingsPage === 'function'
      ? ctx.registerSettingsPage({ id: 'main', title: 'Foreman', icon: 'shield', render: () => jsx(Guard, { children: jsx(SettingsPage, { ctx, store }) }) }) : null), null)
    safe(() => watchNotices(ctx, store), null)
    safe(() => watchReviews(ctx, store), null)
    ctx.onDispose(() => safe(() => closeWide?.(), null))

    const run = safe(() => startData(ctx, store), null)
    if (typeof run === 'function') refreshNow = run

    // The first time the panel is on, it comes forward once: turning it on is asking to see it. After that the person's
    // layout is theirs.
    safe(() => {
      if (ctx.storage.get('shown', false) === true || typeof host.revealPane !== 'function') return
      ctx.setTimeout(() => {
        ctx.storage.set('shown', true)
        safe(() => host.revealPane(PANE_KEY), null)
      }, 400)
    }, null)
  }
}
