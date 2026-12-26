// Drives the panel that pi and OpenCode share (adapters/shared/panel.ts) with a stand-in for the harness that records
// each dialog and notice and answers them as the scenario says.
// Run by tests/test_hosts_shared_panel.py: `<runtime> tests/shared_panel.mjs <repo> <scenario> [<hook> <python>]`.
// With a hook, Foreman's answers are the real Python side's, through it; without one, the scenario's own.
import { dirname, join } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"

const [repo, scenario, hook, python] = process.argv.slice(2)
const adapters = join(dirname(fileURLToPath(import.meta.url)), "..", "adapters")
const load = (...path) => import(pathToFileURL(join(adapters, ...path)).href)
const { createPanel, plain } = await load("shared", "panel.ts")
const { ask } = await load("opencode", "foreman.ts")

const dialogs = []
const notices = []
const asked = []
let answers = (request, limit) => ask(request, hook, python, limit)
let pick = () => null
let typed = () => undefined
let models = async () => undefined
let front = true
let session = "s1"
let closed = 0
const panel = createPanel({
  where: () => {
    if (session === undefined) throw new Error("ctx is stale") // pi's, once its session was replaced
    return { cwd: repo, session }
  },
  ask: (request, limit) => (asked.push({ ...request }), answers(request, limit)),
  choose: async (title, options) => (dialogs.push([title, options.map((o) => o.value)]), pick(options)),
  write: async (title, value) => (dialogs.push([title, value]), typed()),
  pickModel: () => models(),
  isOpen: () => front,
  isFront: () => front,
  close: () => closed++,
  notice: (text, isBad) => notices.push([text, isBad]),
  changed: () => {},
})
const flat = (lines) => lines.map((l) => l.map((s) => s.text).join(""))
const screen = () => {
  const v = panel.view()
  return { title: v.title, lines: flat(v.lines), selected: v.selected, keys: v.actions.map((a) => a.key),
           blocks: v.blocks.map((b) => ({ id: b.id, heading: b.heading, lines: flat(b.lines), keys: b.actions.map((a) => a.key) })) }
}
/** Unfolds every list and selects what starts so; answers whether it is there. */
const find = (id) => {
  for (const b of panel.view().blocks.filter((b) => b.id?.startsWith("fold:") && b.actions[0].label === "unfold")) {
    panel.select(b.id)
    panel.press("enter")
  }
  const at = panel.view().blocks.find((b) => typeof id === "string" ? b.id?.startsWith(id) : id.test(b.id ?? ""))
  if (at) panel.select(at.id)
  return at !== undefined
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const until = async (what, test) => {
  for (let i = 0; i < 400; i++) {
    if (test()) return
    await sleep(50)
  }
  throw new Error(`never: ${what}\n${JSON.stringify(screen(), null, 1)}`)
}
const has = (text) => JSON.stringify(screen()).includes(text)
const yes = (options) => options.find((o) => o.value !== "cancel").value
const cancel = () => "cancel"
/** A request held until the scenario answers it. */
const held = () => {
  const waiting = []
  answers = (request) => new Promise((resolve, reject) => waiting.push({ request, resolve, reject }))
  return { waiting, next: async (what) => {
    const at = () => waiting.findIndex((w) => what === (w.request.what ?? w.request.args ?? w.request.action))
    await until(`a request for ${what}`, () => at() >= 0)
    return waiting.splice(at(), 1)[0]
  } }
}
const change = (number, more = {}) => ({ number, branch: `b${number}`, title: `T${number}`, stage: "ready", line: "ready", path: "/r", repository: "r", current: true, ...more })
const waits = (...changes) => ({ what: "waiting", problem: null, changes, allows: [] })
const exception = { id: "abcd1234", label: "test skipped", file: "tests/a.py", line: 3, message: "m", marked_line: "  @skip", covers: "one", path: "/r", repository: "r", current: true }

const out = {}
if (scenario === "inbox") {
  const row = change(3, { head: "a".repeat(40), why: "ready", ci: "CI failing" })
  let back = false
  let total = 17
  answers = async (r) => {
    if (r.event === "act") {
      back = r.action === "later"
      return { reply: r.action }
    }
    if (r.what !== "waiting") return { refused: "no repository" }
    return { ...waits(...(back ? [] : [row])), total, sentence: "Decisions: " + total, put_off: back ? [row] : [] }
  }
  front = false
  out.baseline = await panel.sync()
  out.local = asked.splice(0)
  front = true
  total++
  out.increase = await panel.sync()
  out.open = asked.splice(0)
  out.home = screen()
  out.status = panel.status()
  out.brief = flat(panel.brief(4))
  pick = cancel
  panel.press("l")
  await sleep(20)
  out.cancelled = asked.length
  pick = yes
  panel.press("l")
  await until("put off", () => find("later:"))
  panel.press("l")
  await until("put back", () => !has("Put off"))
  out.actions = asked.filter(r => r.event === "act")
  out.dialogs = dialogs
  total = 0
  answers = async () => ({ ...waits(), total, inbox: { certain: false, sentence: "Not checked" } })
  await panel.lookWaiting()
  out.uncertain = [screen().lines[0], panel.status()]
} else if (scenario === "lists") {
  const row = (number, more = {}) => ({ number, branch: `b${number}`, title: `T${number}`, repository: "web", slug: "acme/web", path: "/w", current: false, age: 7200, view: "x", said: "why " + number, ...more })
  answers = async (r) => r.event === "act" ? { reply: "done" } : r.what !== "waiting" ? { refused: "no repository" } : { ...waits(), total: 0,
    inbox: { total: 0, sentence: "x", headline: "Nothing needs your decision", detail: "checked 2 min ago", certain: false, counts: { blocked: 1, moving: 0, history: 200, later: 0, trials: 2 },
      unchecked: [{ repo: "acme/slow", why: "timeout" }, { repo: "acme/gone", why: "no such repository", missing: true }, { repo: "acme/new", why: "not asked yet" }] },
    lists: { blocked: { rows: [row(9)], more: 0 }, moving: { rows: [], more: 0 }, history: { rows: Array.from({ length: 50 }, (_, i) => row(100 + i)), more: 150 },
      trials: { rows: [row(3, { path: "", slug: "acme/demo" })], more: 0, allows: [exception] } } }
  await panel.refresh()
  out.folded = screen()
  pick = yes
  find("repo:")
  panel.press("f")
  await until("left", () => asked.some((r) => r.action === "unfollow"))
  await until("free", () => find("row:blocked") && screen().blocks.find((b) => b.id === panel.view().selected).keys.includes("t"))
  out.unfolded = screen()
  panel.press("t")
  await until("marked", () => asked.some((r) => r.action === "trials"))
  await until("free again", () => find("row:trials") && screen().blocks.find((b) => b.id === panel.view().selected).keys.includes("t"))
  panel.press("t")
  await until("and back", () => asked.filter((r) => r.action === "trials").length === 2)
  out.acts = asked.filter((r) => r.event === "act").map((r) => [r.action, r.repo, r.on ?? null, r.attended])
  await until("free once more", () => find("fold:history"))
  panel.press("enter")
  out.again = screen().blocks.map((b) => b.id).filter((id) => id?.startsWith("row:history"))
} else if (scenario === "news") {
  let now = { total: 0, news: 0 }
  let verdict = "CLEAN"
  answers = async (r) => r.what === "waiting"
    ? { ...waits(...(now.total ? [change(1)] : [])), ...now, sentence: now.total + " things" }
    : { what: "repository", problem: null, name: "r", slug: "a/b", path: "/r", branch: { name: "x", verdict }, prs: [], github: null }
  front = false
  out.told = [await panel.sync()]
  now = { total: 3, news: 0 } // another session's first look brought in what was already there
  out.told.push(await panel.sync())
  out.status = panel.status()
  now = { total: 4, news: 1 }
  out.told.push(await panel.sync())
  now = { total: 6 } // a Foreman that does not say what is news
  out.told.push(await panel.sync())
  front = true
  asked.length = 0
  await panel.sync()
  panel.press("u")
  await until("both looks", () => asked.length === 4)
  await sleep(20)
  out.fresh = asked.filter((r) => r.what === "waiting").map((r) => [r.look, r.fresh ?? null])
  out.inside = flat([panel.where()])
  front = false
  verdict = "BLOCKED"
  out.outside = flat([panel.where()])
  await panel.sync()
  out.outside.push(...flat([panel.where()]))
} else if (scenario === "merge") {
  await panel.refresh()
  out.home = screen()
  find(/#7$/)
  panel.press("enter")
  await until("the change", () => has("CLEAN"))
  out.change = screen()
  pick = cancel
  panel.press("m")
  await until("the cancelled merge", () => has("was not merged"))
  out.cancelled = { dialogs: dialogs.splice(0), screen: screen() }
  panel.press("o")
  out.read = screen().lines
  // the question ended with its "no": nothing waits, and the pull request is in one of the lists
  await until("the list again", () => panel.count() === 0 && find(/#7$/))
  panel.press("enter")
  await until("the change again", () => has("CLEAN"))
  pick = yes
  panel.press("m")
  out.running = screen()
  await until("the merge", () => has("merged PR #7"))
  out.merged = { dialogs: dialogs.splice(0), screen: screen() }
} else if (scenario === "reject") {
  await panel.refresh()
  find(/#7$/)
  panel.press("enter")
  await until("the change", () => has("BLOCKED"))
  out.blocked = screen()
  panel.press("r")
  await until("the comment", () => has("changes requested"))
  typed = () => "say why\nin two lines"
  panel.press("e")
  await until("the note", () => has("in two lines"))
  panel.press("c")
  out.form = screen()
  pick = cancel
  panel.press("p")
  await sleep(50)
  out.kept = screen().title
  pick = yes
  panel.press("p")
  await until("the rejection", () => has("closed PR #7"))
  out.posted = { dialogs: dialogs.splice(0), screen: screen() }
} else if (scenario === "allow") {
  await panel.refresh()
  out.home = screen()
  pick = cancel
  panel.press("a")
  await sleep(50)
  out.stillWaits = panel.count()
  pick = yes
  panel.press("a")
  await until("the allow", () => has("Foreman: allowed"))
  await until("nothing waits", () => panel.count() === 0)
  out.dialogs = dialogs
  out.after = screen()
} else if (scenario === "races") {
  const h = held()
  // a look that lands after a later one of the same view does not replace it
  const first = panel.lookWaiting()
  const early = await h.next("waiting")
  const second = panel.lookWaiting()
  const late = await h.next("waiting")
  late.resolve(waits(change(2), change(3)))
  await second
  early.resolve(waits(change(1)))
  await first
  out.newest = screen().blocks.map((b) => b.id).filter(Boolean)
  // the selection follows what was chosen when the list moves, and a second key does not run beside the first
  panel.move(1)
  const again = panel.lookWaiting()
  ;(await h.next("waiting")).resolve(waits(change(9), change(2), change(3)))
  await again
  out.selected = panel.view().selected
  panel.press("m")
  panel.press("m")
  panel.press("r")
  const merge = await h.next("merge 3 --repo \"/r\"")
  out.beside = { more: h.waiting.map((w) => w.request.args), keys: screen().blocks.find((b) => b.id === out.selected).keys, title: panel.view().title }
  out.exclusive = (await panel.during("other", async () => true)) ?? null
  out.status = panel.status()
  // the question comes when the panel is no longer in front: no dialog opens over what the person is typing
  front = false
  merge.resolve({ question: { id: "q1", question: "Merge PR #3?\nmore", options: [{ value: "merge", label: "Merge" }, { value: "cancel", label: "Cancel" }] } })
  await until("the notice", () => notices.length > 0)
  out.later = { dialogs: dialogs.length, notice: notices.splice(0), status: panel.status(), first: screen().blocks[0] }
  front = true
  pick = () => null
  while (panel.view().selected !== "question") panel.move(-1)
  panel.press("enter")
  await until("the closed question", () => has("Nothing was done"))
  out.dismissed = { sent: h.waiting.filter((w) => w.request.event === "command").length, dialogs: dialogs.splice(0) }
  // stopped half way: it is not told as merged, nor as not merged
  while (panel.view().selected !== "change:/r#3") panel.move(1)
  panel.press("m")
  ;(await h.next("merge 3 --repo \"/r\"")).reject(new Error("no answer within 720 s"))
  await until("the failure", () => has("not known"))
  out.unknown = screen().lines
} else if (scenario === "late") {
  const h = held()
  const looked = panel.lookWaiting()
  ;(await h.next("waiting")).resolve(waits(change(1), change(2)))
  await looked
  // the answer about one change never lands on another's screen
  panel.press("enter")
  const one = await h.next("change")
  panel.press("escape")
  panel.move(1)
  panel.press("r")
  const form = await h.next("rejection")
  one.resolve({ what: "change", problem: null, number: 1, branch: "b1", title: "T1", reasons: [], waits: [], closes: [], line: null, review: null, ci: null, base: null, verdict: "CLEAN", slug: "s", path: "/r" })
  await sleep(20)
  out.title = panel.view().title
  // a view that failed says so, and does not say that nothing waits
  form.resolve({ refused: "no such pull request" })
  await until("the refusal", () => has("no such pull request"))
  panel.press("escape")
  const failed = panel.lookWaiting()
  ;(await h.next("waiting")).reject(new Error("python3 is gone"))
  await failed
  out.failed = screen()
  // another session: what was read for the one before is gone, and its late answer is dropped
  const old = panel.lookWaiting()
  const before = await h.next("waiting")
  session = "s2"
  before.resolve(waits(change(5)))
  await old
  out.moved = { count: panel.count(), blocks: screen().blocks[0] }
  const none = panel.lookWaiting()
  ;(await h.next("waiting")).reject(new Error("python3 is gone"))
  await none
  out.unread = screen().blocks[0]
} else if (scenario === "left") {
  const h = held()
  const look = async (answer) => {
    const looked = panel.lookWaiting()
    const w = await h.next("waiting")
    answer ? w.resolve(answer) : w.reject(new Error("python3 is gone"))
    return looked
  }
  out.arrived = [await look(waits(change(2)))]
  await look(undefined)
  out.arrived.push(await look(waits(change(2), change(1))), await look(undefined))
  panel.press("m")
  const merge = await h.next("merge 2 --repo \"/r\"")
  panel.move(1)
  panel.press("enter")
  merge.resolve({ question: { id: "q", question: "Merge PR #2?", options: [{ value: "merge", label: "Merge" }, { value: "cancel", label: "Cancel" }] } })
  await until("the notice", () => notices.length > 0)
  out.wentOn = { dialogs: dialogs.length, title: panel.view().title, notice: notices.splice(0) }
  const reading = panel.refresh()
  const views = [await h.next("waiting"), await h.next("repository")]
  session = undefined
  views[0].resolve(waits(change(1), change(2), change(3)))
  views[1].reject(new Error("killed"))
  out.gone = await reading
  out.after = await panel.refresh()
} else if (scenario === "pick") {
  answers = async (r) => ({ reply: `reply to ${r.args}` })
  panel.press("s")
  await until("the reviewer", () => has("reply to reviewer"))
  out.page = screen()
  for (const [name, picked] of [["closed", undefined], ["none", ""], ["broken", null], ["picked", "p/big high"]]) {
    models = async () => { if (picked === null) throw new Error("no such call"); return picked }
    panel.press("c")
    await sleep(60)
    out[name] = screen().lines
  }
  out.sent = asked.map((r) => r.args)
  const { pickModel } = await load("opencode", "tui.ts")
  const offered = []
  const tui = (list, ...picks) => ({ data: { location: { model: { list: () => list } } }, ui: { dialog: { select: async (o) => (offered.push(o.options.map((x) => x.value)), picks.shift()) } } })
  const info = (id, more = {}) => ({ id, name: id, providerID: "p", enabled: true, status: "active", variants: [], ...more })
  const list = [info("a"), info("b", { variants: [{ id: "high" }] }), info("old", { status: "deprecated" }), info("off", { enabled: false }), info("a b")]
  out.opencode = [await pickModel(tui(undefined)), await pickModel(tui(list, "p/a")), await pickModel(tui(list, "p/b", "#high")),
                  await pickModel(tui(list, "p/b", "")), await pickModel(tui(list, "p/b", undefined)) ?? null, await pickModel(tui(list, undefined)) ?? null]
  out.offered = offered.slice(0, 3)
} else if (scenario === "words") {
  answers = async (r) => (r.what === "waiting" ? { ...waits(...[1, 2, 3, 4, 5, 6, 7, 8].map((n) => change(n, { title: `T${n}\u001b[31m\u202e` }))), allows: [exception] } : { refused: "not a repository" })
  await panel.refresh()
  out.home = screen()
  out.brief = flat(panel.brief(4))
  out.plain = plain("a\u001b[2J\tb\r\nc\u009b1m")
  panel.press("escape")
  out.closed = closed
  out.unknown = panel.press("z")
}
panel.stop()
process.stdout.write(JSON.stringify({ ...out, notices, attended: asked.filter((r) => r.event !== "view").every((r) => r.attended === true) }))
