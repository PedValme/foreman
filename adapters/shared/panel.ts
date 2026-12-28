/**
 * Foreman's panel in a terminal harness whose extension is code (pi, OpenCode's TUI): what is on it, which key does
 * what, and what is running. It draws nothing and decides nothing. Each harness draws `view()` its own way
 * (`../pi/panel.ts`, `../opencode/panel.tsx`), and every answer and action is one run of `adapters/hook.py`
 * (`../foreman_hosts/panel.py`), the code the typed commands run.
 *
 * Every request here says `attended`: the harness calls `press` only for a key or a click of the person in its panel.
 * One letter never merges, posts or allows: that is asked first in the harness's own dialog.
 *
 * No import beyond types, so that every runtime loads it as it is (pi's, OpenCode's, and node's in the tests).
 */
import type { Allow, Change, Question, Reason, Rejection, Repository, Station } from "../claude-code/types/index.d.ts"
import type { Inbox as Waiting, Listed, Row } from "../claude-code/panel/inbox.ts"

export type Tone = "accent" | "dim" | "ok" | "warn" | "bad"
export type Span = { text: string; tone?: Tone; bold?: boolean }
export type Line = Span[]
export type Action = { key: string; label: string; run: () => void }
/** One part of the panel. With an `id` it can be selected, and `actions` are its own. `isPlain`: a line of a list, not a card. */
export type Block = { id?: string; isPlain?: boolean; heading?: { title: string; count?: number }; lines: Line[]; actions: Action[] }
export type View = { title: string; lines: Line[]; blocks: Block[]; actions: Action[]; selected?: string }
export type Where = { cwd: string; session: string; model?: string; effort?: string }

export type Host = {
  where: () => Where
  /** Foreman's answer to one request; rejects when it could not run. */
  ask: (request: Record<string, unknown> & { event: string }, limitMs: number) => Promise<unknown>
  /** The harness's own dialog: the value picked, or null when it was closed without picking. */
  choose: (title: string, options: { value: string; label: string }[]) => Promise<string | null>
  write: (title: string, value: string) => Promise<string | undefined>
  /** One of the person's own models, picked in the harness's dialog, as `/foreman reviewer` takes it (with its effort, where
   * there is one). Undefined when closed without picking, "" when the harness lists none that the command takes. */
  pickModel: () => Promise<string | undefined>
  isOpen: () => boolean
  /** The panel is on screen and has the person's keys: only then may a dialog open over what they are doing. */
  isFront: () => boolean
  close: () => void
  notice: (text: string, isBad: boolean) => void
  changed: () => void
}

type Answer = { reply?: string; refused?: string; problem?: string | null; question?: Question; error?: string }
type Screen =
  | { at: "home" }
  | { at: "change"; number?: number; branch?: string; repo: string }
  | { at: "reject"; number: number; repo: string }
  | { at: "reviewer" }

const VIEW_MS = 90_000 // a verdict has 60 seconds, and gh its own time
const ACT_MS = 720_000 // neutral.py: twelve minutes for a command that can merge, so gh is never stopped half way
const SHOWN = 6
const LISTED = 20 // of a list the person unfolded
const TOLD = 3 // repositories GitHub did not answer for
const MAX_QUESTIONS = 3 // neutral.py: at most three questions for one command
const HOME: Screen = { at: "home" }

/** What is not the person's turn, one folded line each. */
const FOLDS: { id: "later" | "blocked" | "moving" | "history" | "trials"; title: string; note?: string }[] = [
  { id: "later", title: "Put off" },
  { id: "blocked", title: "Blocked", note: "the agent's turn" },
  { id: "moving", title: "In progress" },
  { id: "history", title: "History" },
  { id: "trials", title: "Trials", note: "not counted" },
]

const MARK: Record<string, [string, Tone]> = {
  pass: ["✓", "ok"],
  notes: ["✓", "ok"],
  approved: ["✓", "ok"],
  done: ["✓", "ok"],
  fail: ["✗", "bad"],
  error: ["✗", "bad"],
  rejected: ["✗", "bad"],
  refused: ["✗", "bad"],
}

/** Text of a file, a pull request or a model as it may go to a terminal: no control character but the line break. */
export function plain(text: unknown): string {
  return typeof text === "string" ? text.replace(/\t/g, "  ").replace(/[\u0000-\u0009\u000b-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g, "") : ""
}

const span = (text: string, tone?: Tone, bold?: boolean): Span => ({ text: plain(text), ...(tone ? { tone } : {}), ...(bold ? { bold } : {}) })
const line = (text: string, tone?: Tone, bold?: boolean): Line => [span(text, tone, bold)]
const lines = (text: string, tone?: Tone): Line[] => plain(text).split("\n").map((l) => line(l, tone))
const place = (file: string | null, at: number | null) => (file === null ? "" : at === null ? file : `${file}:${at}`)
/** `repo` as a command takes it: a path in quotes, so one with spaces stays one word. */
const on = (repo: string) => (repo === "" ? "" : ` --repo "${repo.replace(/(["\\])/g, "\\$1")}"`)
const problemOf = (a: Answer) => a.refused ?? (a.error === undefined ? undefined : `Foreman could not run: ${a.error}`)

function stations(list: Station[] | undefined, isStale: boolean): Line[] {
  if (isStale) return [line("New commits since Foreman last looked at it.", "dim")]
  if (!list?.length) return []
  return [list.flatMap((s, i) => {
    const [mark, tone] = MARK[s.status ?? ""] ?? ["○", "dim" as Tone]
    return [...(i ? [span("  ")] : []), span(`${mark} ${s.name === "owner" ? "you" : s.name}`, tone)]
  })]
}

export type Panel = ReturnType<typeof createPanel>

export function createPanel(host: Host) {
  let screen: Screen = HOME
  let waiting: Waiting | null = null
  let repository: Repository | null = null
  let change: Change | null = null
  let rejection: Rejection | null = null
  let reviewer = ""
  let note = ""
  let closes = false
  let selected: string | undefined
  let said: { text: string; isBad: boolean } | null = null
  let job: { label: string; since: number } | null = null
  let isAsking = false // a dialog of this panel is open: its keys are the dialog's
  let pending: { label: string; args: string; question: Question; from: Screen; asked: number } | null = null
  let tick: ReturnType<typeof setInterval> | undefined
  const trouble: Record<string, string> = {} // why a view could not be read, by view: never over an action's answer
  const latest: Record<string, number> = {} // the last look at each view: an older one that lands later is dropped

  let waited: number | undefined // how much news waited when the person was last told; unknown until the first look
  let touches = 0 // the person's keys in the panel: whether they went on to something else

  /** Where the person is, or undefined once the harness has left this session (pi's context then throws). */
  const here = (): string | undefined => {
    try {
      const w = host.where()
      return `${w.session}\n${w.cwd}`
    } catch {
      return undefined
    }
  }
  let place_ = here()

  /** Another session or folder: what was read belongs to the one before. What runs, and its result, stay. */
  function moved(): boolean {
    const now = here()
    if (now === undefined) return true
    if (now === place_) return false
    waited = undefined
    place_ = now
    waiting = repository = change = rejection = null
    screen = HOME
    selected = undefined
    for (const what of Object.keys(trouble)) delete trouble[what]
    return true
  }

  async function ask(request: Record<string, unknown> & { event: string }, limitMs: number): Promise<Answer> {
    try {
      const answer = await host.ask({ ...host.where(), ...request }, limitMs)
      return answer !== null && typeof answer === "object" ? (answer as Answer) : { error: "no answer" }
    } catch (e) {
      return { error: e instanceof Error ? e.message : String(e) }
    }
  }

  async function look(what: string, more: Record<string, unknown> = {}): Promise<Answer | undefined> {
    moved()
    if (here() === undefined) return undefined
    const turn = (latest[what] = (latest[what] ?? 0) + 1)
    const asked = place_
    const answer = await ask({ event: "view", what, ...more }, VIEW_MS)
    if (moved() || asked !== place_ || latest[what] !== turn) return undefined
    const isMine = (answer as { what?: unknown }).what === what // else it has none of the lists a screen draws
    const problem = problemOf(answer) ?? (isMine ? undefined : "Foreman gave no answer.")
    trouble[what] = problem ?? ""
    host.changed()
    return problem === undefined ? answer : undefined
  }

  const count = () => (waiting === null ? 0 : waiting.total ?? waiting.inbox?.total ?? (waiting.changes?.length ?? 0) + (waiting.allows?.length ?? 0))

  /** How many more wait than when the person was last told, without what was already there when GitHub first answered; 0
   * for a look that failed or was dropped. `fresh`: an earlier failure of GitHub's does not make it wait longer. */
  async function lookWaiting(open = false, fresh = false): Promise<number> {
    const answer = await look("waiting", open ? { look: true, ...(fresh ? { fresh } : {}) } : {})
    host.changed()
    if (!answer) return 0
    waiting = answer as unknown as Waiting
    if (waiting.problem || waiting.inbox?.problem) {
      host.changed()
      return 0
    }
    const news = waiting.news ?? waiting.inbox?.news ?? count()
    const more = waited === undefined ? 0 : Math.max(0, news - waited)
    waited = news
    host.changed()
    return more
  }

  async function lookRepository(fresh = false) {
    const answer = await look("repository", { fresh })
    if (answer) repository = answer as unknown as Repository
    host.changed()
  }

  /** Refreshes the open panel. Never rejects; answers as `lookWaiting`. */
  async function refresh(fresh = false): Promise<number> {
    return (await Promise.all([lookWaiting(true, fresh), lookRepository(fresh)]))[0]
  }

  function sync(fresh = false): Promise<number> {
    if (host.isOpen()) return refresh(fresh)
    repository = null // nobody reads it again while the panel is closed: its verdict would be an old one
    return lookWaiting()
  }

  function go(to: Screen) {
    screen = to
    selected = undefined
    host.changed()
  }

  async function openChange(to: { number?: number; branch?: string; repo: string }) {
    const asked: Screen = { at: "change", ...to }
    change = null
    trouble.change = ""
    go(asked)
    const answer = await look("change", to)
    if (answer && screen === asked) change = answer as unknown as Change
    host.changed()
  }

  async function openReject(number: number, repo: string) {
    const asked: Screen = { at: "reject", number, repo }
    rejection = null
    note = ""
    closes = false
    trouble.rejection = ""
    go(asked)
    const answer = await look("rejection", { number, repo })
    if (answer && screen === asked) rejection = answer as unknown as Rejection
    host.changed()
  }

  /** Runs one thing the person asked for, in view from its start to its end (docs/rules.md, rule 28), and one at a
   * time: undefined when another is running. */
  async function during<T>(label: string, work: () => Promise<T>): Promise<T | undefined> {
    if (job !== null) return undefined
    job = { label, since: Date.now() }
    said = null
    tick = setInterval(host.changed, 1000)
    ;(tick as { unref?: () => void }).unref?.()
    host.changed()
    try {
      return await work()
    } finally {
      clearInterval(tick)
      job = null
      host.changed()
    }
  }

  function tell(text: string, isBad: boolean) {
    try {
      host.notice(text, isBad)
    } catch {} // the session was left: `/foreman pipeline` still has it
  }

  /** The result stays in the panel until it is read; where the panel is not in front, the harness's notice says it. */
  function finish(label: string, text: string, isBad: boolean, from: Screen) {
    said = { text, isBad }
    if (screen === from) go(HOME) // not from another screen, where the person may be writing a note
    if (!host.isFront()) tell(isBad ? `${label}: ${text}` : text, isBad)
    host.changed()
    void sync(true)
  }

  async function dialog<T>(open: () => Promise<T>): Promise<T | undefined> {
    if (isAsking) return undefined
    isAsking = true
    try {
      return await open()
    } catch {
      return undefined
    } finally {
      isAsking = false
      host.changed()
    }
  }

  /** A `/foreman` command from the panel. One that has to be confirmed answers with its question. */
  async function run(label: string, args: string, from: Screen = screen, answer?: { id: string; value: string }, asked = 0) {
    const mark = touches
    const got = await during(label, () => ask({ event: "command", args, attended: true, ...(answer ? { answer } : {}) }, ACT_MS))
    if (got === undefined) return
    if (got.question !== undefined) {
      if (asked >= MAX_QUESTIONS) return finish(label, "Nothing was done: the question kept changing.", true, from)
      pending = { label, args, question: got.question, from, asked }
      host.changed()
      // a review takes minutes: its question never opens under a key meant for what the person went on to
      if (host.isFront() && !isAsking && touches === mark) return answerPending()
      return tell(`${label}: Foreman needs your answer, first in its panel (/foreman).`, false)
    }
    const problem = problemOf(got)
    // stopped at the time limit, or lost: gh may have merged before that
    const unknown = got.error !== undefined && args.startsWith("merge") ? " It is not known whether it merged: open the change to see." : ""
    finish(label, problem === undefined ? (got.reply ?? "Foreman gave no reply.") : `${problem}${unknown}`, problem !== undefined, from)
  }

  async function answerPending() {
    const p = pending
    if (p === null || job !== null) return
    // the dialog starts on its first option: doing nothing
    const options = [...p.question.options].sort((a, b) => Number(b.value === "cancel") - Number(a.value === "cancel"))
    const picked = await dialog(() => host.choose(plain(p.question.question), options.map((o) => ({ ...o, label: plain(o.label) }))))
    if (picked === undefined || pending !== p) return
    pending = null
    if (picked === null) return finish(p.label, "Nothing was done: you closed the question.", false, p.from)
    await run(p.label, p.args, p.from, { id: p.question.id, value: picked }, p.asked + 1)
  }

  /** What the panel's forms do, once the person confirmed it in a dialog. Its first option is always to do nothing. */
  async function act(label: string, question: string, yes: string, request: Record<string, unknown>, unknown = "") {
    const from = screen
    if (job !== null) return
    const picked = await dialog(() => host.choose(plain(question), [{ value: "cancel", label: "Cancel" }, { value: "yes", label: yes }]))
    if (picked !== "yes") return
    const got = await during(label, () => ask({ event: "act", attended: true, ...request }, ACT_MS))
    if (got === undefined) return
    const problem = problemOf(got)
    finish(label, problem === undefined ? (got.reply ?? "Foreman gave no reply.") : `${problem}${got.error === undefined ? "" : unknown}`, problem !== undefined, from)
  }

  async function openReviewer() {
    const asked: Screen = { at: "reviewer" }
    reviewer = ""
    go(asked)
    const answer = await ask({ event: "command", args: "reviewer", attended: true }, VIEW_MS)
    if (screen === asked) reviewer = problemOf(answer) ?? answer.reply ?? ""
    host.changed()
  }

  async function setReviewer(args: string, command = "reviewer") {
    const answer = await during("Setting", () => ask({ event: "command", args: `${command} ${args}`, attended: true }, VIEW_MS))
    if (answer) reviewer = problemOf(answer) ?? answer.reply ?? ""
    host.changed()
  }

  // ── what is drawn ──

  const go_ = (work: () => unknown) => () => void Promise.resolve(work()).catch(() => host.changed())
  const more = (n: number): Block[] => (n > SHOWN ? [{ lines: [line(`and ${n - SHOWN} more`, "dim")], actions: [] }] : [])
  const unread = (what: string, reading: string): Line => (trouble[what] ? line(trouble[what], "bad") : line(reading, "dim"))
  const seconds = () => (job === null ? 0 : Math.max(0, Math.round((Date.now() - job.since) / 1000)))

  function news(): Line[] {
    const out: Line[] = []
    if (job !== null) out.push(line(`◐ ${job.label} ${seconds()}s`, "accent"))
    // on another screen the last result is one line: whole, it would read as part of that form
    if (said !== null && screen.at === "home") out.push(...lines(said.text, said.isBad ? "bad" : undefined))
    else if (said !== null) out.push(line(said.text.trim().split("\n").pop() ?? "", "dim"))
    return out
  }

  const mergeAction = (number: number, repo: string): Action =>
    ({ key: "m", label: "merge", run: go_(() => run(`Merge #${number}`, `merge ${number}${on(repo)}`)) })
  const rejectAction = (number: number, repo: string): Action => ({ key: "r", label: "reject", run: go_(() => openReject(number, repo)) })

  function reasons(list: Reason[]): Block[] {
    return [...list.slice(0, SHOWN).map((r): Block => ({
      lines: [[span("✗ ", "bad"), span(r.label, undefined, true), span(` ${place(r.file, r.line)}`)], ...lines(r.fix ?? r.message, "dim")],
      actions: [],
    })), ...more(list.length)]
  }

  function decision(c: Row, back: boolean): Action[] {
    const { number, head } = c
    const repo = c.path || c.slug
    if (job !== null || number === null || !repo || !head || c.why !== "ready") return []
    const label = back ? "Put back" : "Not now"
    const question = back ? "Put this pull request back on your list?" : "Put this off until the pull request changes?"
    return [{ key: "l", label, run: go_(() => act(`${label} #${number}`, `${question}\n${repo} #${number} (${head})`, label,
      { action: back ? "now" : "later", number, repo, head })) }]
  }

  const unfolded = new Set<string>()
  function fold(id: string, title: string, count: number, note = ""): Block {
    const isOpen = unfolded.has(id)
    return { id: `fold:${id}`, isPlain: true, lines: [[span(isOpen ? "▾ " : "▸ ", "dim"), span(title, undefined, true), span(` ${count}`, "dim"), ...(note ? [span(` · ${note}`, "dim")] : [])]],
      actions: [{ key: "enter", label: isOpen ? "fold" : "unfold", run: () => { if (!unfolded.delete(id)) unfolded.add(id); host.changed() } }] }
  }

  const ago = (s: number | null) => (s === null ? "" : s < 60 ? " · just now" : s < 3600 ? ` · ${Math.floor(s / 60)} min ago` : s < 86400 ? ` · ${Math.floor(s / 3600)} h ago` : ` · ${Math.floor(s / 86400)} d ago`)

  /** One that is not the person's turn: what it is, why it is there, and its repository as one for trials or not. */
  function listed(c: Listed, of: string): Block {
    const repo = c.path || c.slug
    const on = of !== "trials"
    return { id: `row:${of}:${c.slug}#${c.number ?? c.branch}`, isPlain: true,
      lines: [[span(`  ${c.repository} `, "dim"), span(c.number === null ? c.branch : `#${c.number}`, undefined, true), span(c.title && c.title !== c.branch ? ` ${c.title}` : "")], line(`  ${c.said}${ago(c.age)}`, "dim")],
      actions: [...(repo ? [{ key: "enter", label: "open", run: go_(() => openChange({ repo, ...(c.number === null ? { branch: c.branch } : { number: c.number }) })) }] : []),
        ...(repo && job === null ? [{ key: "t", label: on ? "for trials" : "not for trials", run: go_(() => act(`${on ? "For trials" : "Not for trials"}: ${c.repository}`,
          on ? `Is ${c.slug} a repository for trials?\nIts changes go apart, count nowhere and tell you nothing. The gate blocks there as always.` : `Count what waits for you in ${c.slug} again?`,
          on ? "It is for trials" : "Count it again", { action: "trials", on, repo })) }] : [])] }
  }

  function exception(a: Allow): Block {
    const at = place(a.file, a.line)
    const shown = [`${a.current ? "" : `${a.repository} · `}${at} ${a.label}`, a.marked_line?.trim(), a.covers].filter(Boolean).join("\n")
    const decide = (action: "allow" | "deny", question: string, yes: string, label: string) =>
      go_(() => act(label, `${question}\n${shown}`, yes, { action, id: a.id, path: a.path }))
    return {
      id: `allow:${a.path}#${a.id}`,
      lines: [line("An exception the agent asked for", "warn"), [span(`${a.current ? "" : `${a.repository} · `}${at} `), span(a.label, "dim")],
        ...(a.marked_line ? [line(a.marked_line.trim(), "dim")] : []), ...(a.covers ? [line(a.covers, "dim")] : [])],
      actions: job === null ? [{ key: "a", label: "allow for 24 h", run: decide("allow", "Allow this for 24 hours?", "Allow for 24 h", `Allow ${a.id}`) },
        { key: "n", label: "do not allow", run: decide("deny", "Say no to this exception?", "Do not allow", `Not allow ${a.id}`) }] : [],
    }
  }

  /** The repositories GitHub did not answer for. One it does not find, the person may leave. */
  function unanswered(): Block[] {
    const all = (waiting?.inbox?.unchecked ?? []).filter((u) => u.missing || u.why !== "not asked yet").sort((a, b) => Number(b.missing === true) - Number(a.missing === true))
    return [...all.slice(0, TOLD).map((u): Block => ({
      ...(u.missing ? { id: `repo:${u.repo}` } : {}),
      lines: [[span("? ", "warn"), span(u.repo, undefined, true), span(u.missing ? " not found" : " not checked", "warn")], line(`${u.why}${u.missing ? ": deleted, or out of this login's reach" : ""}`, "dim")],
      actions: u.missing && job === null ? [{ key: "f", label: "stop following", run: go_(() => act(`Stop following ${u.repo}`,
        `Stop following ${u.repo}?\nIts changes go to the history. It is followed again when an agent works there. The gate does not change.`, "Stop following", { action: "unfollow", repo: u.repo })) }] : [],
    })), ...(all.length > TOLD ? [{ lines: [line(`and ${all.length - TOLD} more repositories not checked`, "dim")], actions: [] }] : [])]
  }

  const factsOf = (c: Row): Span[] => [
    ...(c.why ? [span(` · ${c.why}`)] : []),
    ...(c.ci ? [span(` · ${c.ci}`, /fail/i.test(c.ci) ? "warn" : "dim")] : []),
  ]

  function home(): Omit<View, "selected"> {
    const isFree = job === null
    const prs = repository?.prs ?? []
    const blocks: Block[] = []
    if (pending !== null) {
      const p = pending
      blocks.push({ id: "question", lines: [[span("● ", "warn"), span(p.label, undefined, true), span(" needs your answer")], line(p.question.question.split("\n")[0], "dim")],
        actions: isFree ? [{ key: "enter", label: "answer", run: go_(answerPending) }] : [] })
    }
    const head: Block = { heading: { title: "WAITING FOR YOU", ...(waiting === null ? {} : { count: count() }) }, lines: [], actions: [] }
    if (waiting === null || trouble.waiting) head.lines.push(unread("waiting", "Reading…"))
    const sentence = waiting?.problem || waiting?.sentence || waiting?.inbox?.sentence || waiting?.inbox?.problem
    if (!sentence && waiting && !trouble.waiting && count() === 0) head.lines.push(line("Nothing waits for you.", "dim"))
    const big = trouble.waiting || waiting?.problem ? undefined : waiting?.inbox?.headline
    if (!big) blocks.push(head) // else the first line has said it
    for (const c of (waiting?.changes ?? []).slice(0, SHOWN)) {
      const pr = c.path === repository?.path ? prs.find((p) => p.number === c.number) : undefined
      const open = { repo: c.path, ...(c.number === null ? { branch: c.branch } : { number: c.number }) }
      blocks.push({
        id: `change:${c.path}#${c.number ?? c.branch}`,
        lines: [[span("● ", "warn"), span(c.number === null ? c.branch : `#${c.number}`, undefined, true), span(` ${c.title}`), ...factsOf(c)],
          ...(pr?.line ? stations(pr.line.stages, pr.line.stale === true) : []),
          line(`${c.current ? "" : `${c.repository} · `}${c.line}`, "dim")],
        actions: [{ key: "enter", label: "open", run: go_(() => openChange(open)) },
          ...(isFree && c.number !== null ? [mergeAction(c.number, c.path), rejectAction(c.number, c.path)] : []), ...decision(c, false)],
      })
    }
    blocks.push(...(waiting?.allows ?? []).slice(0, SHOWN).map(exception))
    const shown = Math.min(SHOWN, waiting?.changes?.length ?? 0) + Math.min(SHOWN, waiting?.allows?.length ?? 0)
    if (count() > shown) blocks.push({ lines: [line(`and ${count() - shown} more`, "dim")], actions: [] })
    blocks.push(...unanswered())
    const later = waiting?.put_off ?? []
    const rows = Object.values(waiting?.lists ?? {}).flatMap((l) => l?.rows ?? [])
    for (const f of FOLDS) {
      const list = f.id === "later" ? undefined : waiting?.lists?.[f.id]
      const apart = list?.allows ?? []
      const drawn = f.id === "later" ? later.map((c): Block => ({ id: `later:${c.path}#${c.number}`, isPlain: true, lines: [[span(`  ${c.repository} #${c.number} ${c.title}`), ...factsOf(c)]], actions: decision(c, true) }))
        : [...apart.map(exception), ...(list?.rows ?? []).map((c) => listed(c, f.id))]
      const total = Math.max(waiting?.inbox?.counts?.[f.id] ?? 0, drawn.length)
      if (!total) continue
      blocks.push(fold(f.id, f.title, total, f.note))
      if (!unfolded.has(f.id)) continue
      blocks.push(...drawn.slice(0, LISTED))
      if (total > Math.min(LISTED, drawn.length)) blocks.push({ lines: [line(`  and ${total - Math.min(LISTED, drawn.length)} more`, "dim")], actions: [] })
    }
    const mine = new Set([...(waiting?.changes ?? []), ...later, ...rows].map((c) => `${c.path}#${c.number}`))
    const path = repository?.path ?? ""
    const others = prs.filter((p) => !mine.has(`${path}#${p.number}`))
    if (others.length) blocks.push(fold("others", "Other pull requests here", others.length))
    for (const p of unfolded.has("others") ? others.slice(0, LISTED) : []) {
      blocks.push({ id: `pr:${path}#${p.number}`, isPlain: true, lines: [[span(`  #${p.number}`, undefined, true), span(` ${p.title}`)], ...stations(p.line?.stages, p.line?.stale === true)],
        actions: [{ key: "enter", label: "open", run: go_(() => openChange({ repo: path, number: p.number })) }] })
    }
    if (unfolded.has("others") && others.length > LISTED) blocks.push({ lines: [line(`  and ${others.length - LISTED} more`, "dim")], actions: [] })
    if (repository?.github) blocks.push({ lines: [line(`GitHub: ${repository.github}`, "dim")], actions: [] })
    const intro: Line[] = []
    const isSure = waiting?.inbox?.certain !== false
    if (big) intro.push(line(big, !isSure ? "warn" : count() === 0 ? "ok" : undefined, true), ...(waiting?.inbox?.detail ? [line(waiting.inbox.detail, "dim")] : []))
    else if (sentence && !trouble.waiting) intro.push(line(sentence, isSure ? undefined : "warn", true))
    if (repository || trouble.repository || !sentence) intro.push(where_())
    return {
      title: "Foreman",
      lines: [...intro, ...news()],
      blocks,
      actions: [
        ...(said !== null ? [{ key: "o", label: "ok", run: () => { said = null; host.changed() } }] : []),
        ...(path ? [{ key: "b", label: "this branch", run: go_(() => openChange({ repo: path })) }] : []),
        { key: "u", label: "refresh", run: go_(() => refresh(true)) },
        { key: "s", label: "reviewer", run: go_(openReviewer) },
        { key: "escape", label: "close", run: () => host.close() },
      ],
    }
  }

  /** The repository and its branch, or why there is none. */
  function where_(): Line {
    if (repository === null) return unread("repository", waiting ? (waiting.sentence ?? waiting.inbox?.sentence ?? "") : "Reading the repository…")
    if (repository.problem !== null) return line(repository.problem, "dim")
    return [span(repository.slug || repository.name, undefined, true), span(` · ${repository.branch.name} · ${repository.branch.verdict ?? repository.branch.problem ?? ""}`, "dim")]
  }

  /** For what is on screen without the panel: there a verdict is never read again, so what waits is said instead. */
  const where = (): Line => (host.isOpen() ? where_() : unread("waiting", waiting?.sentence ?? waiting?.inbox?.sentence ?? ""))

  const back: Action = { key: "escape", label: "back", run: () => go(HOME) }

  function changeView(at: Extract<Screen, { at: "change" }>): Omit<View, "selected"> {
    const c = change
    if (c === null || c.problem !== null) {
      return { title: at.number === undefined ? (at.branch ?? "This branch") : `#${at.number}`,
        lines: [...news(), c?.problem ? line(c.problem, "bad") : unread("change", "Reading the change…")], blocks: [], actions: [back] }
    }
    const isFree = job === null
    const target = c.number === null ? c.branch : String(c.number)
    const blocks: Block[] = [{ heading: { title: c.verdict ?? "NO VERDICT", ...(c.reasons.length ? { count: c.reasons.length } : {}) }, lines: [], actions: [] }, ...reasons(c.reasons)]
    if (c.review !== null) {
      blocks.push({ heading: { title: `REVIEW: ${c.review.verdict}${c.review.stale === true ? " (of an earlier version)" : ""}` }, lines: [], actions: [] })
      for (const f of c.review.findings.slice(0, SHOWN)) {
        blocks.push({ lines: [[span(f.severity, undefined, true), span(` ${place(f.file, f.line)} ${f.title}`)], ...lines(f.why, "dim")], actions: [] })
      }
      blocks.push(...more(c.review.findings.length))
    }
    const facts = [c.ci === null ? "" : `CI: ${c.ci} (shown, never decides)`, c.closes.length ? `Closes ${c.closes.join(", ")}` : ""].filter(Boolean)
    if (facts.length) blocks.push({ lines: facts.map((f) => line(f, "dim")), actions: [] })
    if (c.waits.length) blocks.push({ heading: { title: "BEFORE IT CAN MERGE" }, lines: c.waits.map((w) => line(w.text)), actions: [] })
    return {
      title: c.number === null ? c.branch : `#${c.number} ${c.title}`,
      lines: [line(`${c.slug} · ${c.branch}${c.base === null ? "" : ` → ${c.base}`}`, "dim"), ...stations(c.line?.stages, c.line?.stale === true), ...news()],
      blocks,
      actions: [
        // a review that blocks does not take the merge away: its question shows what was found
        ...(isFree && c.number !== null && c.waits.every((w) => w.kind === "review") ? [mergeAction(c.number, c.path)] : []),
        ...(isFree ? [{ key: "v", label: "review", run: go_(() => run(`Review ${target}`, `review ${target}${on(c.path)}`)) }] : []),
        ...(isFree && c.number !== null ? [rejectAction(c.number, c.path)] : []),
        back,
      ],
    }
  }

  function rejectView(at: Extract<Screen, { at: "reject" }>): Omit<View, "selected"> {
    const r = rejection
    if (r === null || r.problem !== null) {
      return { title: `Reject #${at.number}`, lines: [...news(), r?.problem ? line(r.problem, "bad") : unread("rejection", "Reading the change…")], blocks: [], actions: [back] }
    }
    const written = note.trim() !== ""
    const comment = `${r.before}${written ? `${r.note_heading}${note}` : ""}${r.after}`
    const canPost = job === null && (!r.needs_note || written)
    return {
      title: `Reject #${r.number}`,
      lines: [[span(r.slug, undefined, true), span(` ${r.title}`)], line("Posted on GitHub as your comment:", "dim"), ...news()],
      blocks: [{ lines: lines(comment), actions: [] },
        ...(r.needs_note && !written ? [{ lines: [line("Foreman found nothing to give as a reason: write a note.", "warn")], actions: [] }] : [])],
      actions: [
        { key: "e", label: written ? "change your note" : "add a note", run: go_(async () => {
          const text = await dialog(() => host.write(`Your note on #${r.number}`, note))
          if (text !== undefined && rejection === r) note = text
          host.changed()
        }) },
        { key: "c", label: closes ? "☑ close it too" : "☐ close it too", run: () => { closes = !closes; host.changed() } },
        ...(canPost ? [{ key: "p", label: "post", run: go_(() => act(`Reject #${r.number}`,
          `Post the comment ${closes ? "and close" : "on"} PR #${r.number} of ${r.slug}?\n${r.title}`,closes ? "Post and close" : "Post",
          { action: "reject", number: r.number, repo: r.path, note, close: closes, head: r.head, digest: r.digest },
          " It is not known whether it was posted: look at the pull request.")) }] : []),
        back,
      ],
    }
  }

  function reviewerView(): Omit<View, "selected"> {
    const isFree = job === null
    return {
      title: "Who reviews",
      lines: [...news(), ...(reviewer === "" ? [line("Reading…", "dim")] : lines(reviewer))],
      blocks: [],
      actions: [...(isFree ? [
        { key: "c", label: "choose from your models", run: go_(async () => {
          const picked = await dialog(() => host.pickModel().catch(() => ""))
          if (picked) await setReviewer(picked)
          else if (picked === "") reviewer = "Foreman: your models could not be listed here. Type one."
          host.changed()
        }) },
        { key: "e", label: "type one", run: go_(async () => {
          const text = await dialog(() => host.write("Reviewer: model [effort]", ""))
          if (text?.trim()) await setReviewer(text.trim())
        }) },
        { key: "t", label: "review every turn", run: go_(() => setReviewer("every-turn on")) },
        { key: "f", label: "only when I ask", run: go_(() => setReviewer("every-turn off")) },
        { key: "d", label: "the default", run: go_(() => setReviewer("default")) },
        { key: "n", label: "notices on this computer, on or off", run: go_(() => setReviewer("switch", "notify")) },
      ] : []), back],
    }
  }

  function view(): View {
    const v = screen.at === "change" ? changeView(screen) : screen.at === "reject" ? rejectView(screen) : screen.at === "reviewer" ? reviewerView() : home()
    // kept by id, not by position: a list that moved under the person does not move what they chose
    const ids = v.blocks.flatMap((b) => (b.id === undefined ? [] : [b.id]))
    const chosen = selected !== undefined && ids.includes(selected) ? selected : ids[0]
    if (waiting !== null) selected = chosen // until then the first one is only the first to arrive
    return { ...v, selected: chosen }
  }

  /** A key the person pressed in the panel, by its name. False when it does nothing here. */
  function press(key: string): boolean {
    if (isAsking) return false
    touches++
    const v = view()
    const own = v.blocks.find((b) => b.id !== undefined && b.id === v.selected)?.actions ?? []
    const action = [...own, ...v.actions].find((a) => a.key === key)
    action?.run()
    return action !== undefined
  }

  /** Selects the next or the previous one. False where nothing can be selected: the harness scrolls instead. */
  function move(by: 1 | -1): boolean {
    touches++
    const v = view()
    const ids = v.blocks.flatMap((b) => (b.id === undefined ? [] : [b.id]))
    if (ids.length === 0) return false
    selected = ids[Math.max(0, Math.min(ids.length - 1, ids.indexOf(v.selected ?? "") + by))]
    host.changed()
    return true
  }

  function select(id: string) {
    touches++
    selected = id
    host.changed()
  }

  /** What waits, one line each, for the part of the screen that is always there. */
  function brief(most: number): Line[] {
    const all: Line[] = [
      ...(waiting?.changes ?? []).map((c): Line => [span("● ", "warn"), span(c.number === null ? c.branch : `#${c.number}`, undefined, true), span(` ${c.title}`), ...factsOf(c), span(` · ${c.current ? "" : `${c.repository} · `}${c.line}`, "dim")]),
      ...(waiting?.allows ?? []).map((a): Line => [span("● ", "warn"), span(place(a.file, a.line)), span(` · ${a.current ? "" : `${a.repository} · `}the agent asks for an exception`, "dim")]),
    ]
    const shown = all.slice(0, most)
    return count() > shown.length ? [...shown, line(`and ${count() - shown.length} more`, "dim")] : shown
  }

  /** The line that says what waits or what is running; "" when there is neither. */
  function status(): string {
    if (job !== null) return `Foreman: ${job.label} ${seconds()}s`
    if (pending !== null) return "Foreman: needs your answer"
    if (trouble.waiting || waiting?.problem || waiting?.inbox?.problem) return "Foreman: inbox unavailable"
    if (count() === 0 && waiting?.inbox?.certain === false) return "Foreman: inbox incomplete"
    return count() === 0 ? "" : `Foreman: ${count()} waiting for you`
  }

  /** Something new waits: a notice of the computer's own too, where the person turned it on. Never rejects. */
  const arrived = () => void ask({ event: "notify", count: count() }, VIEW_MS)

  function stop() {
    clearInterval(tick)
  }

  return { view, press, move, select, refresh, sync, lookWaiting, during, count, arrived, brief, status, stop, where, moved, home: () => go(HOME) }
}
