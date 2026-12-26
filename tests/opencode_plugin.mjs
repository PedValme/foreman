// Drives adapters/opencode/foreman.ts with a stand-in for OpenCode's plugin context, against the real Python side.
// Run by tests/test_hosts_opencode.py with node or bun: `<runtime> tests/opencode_plugin.mjs <repo> <scenario>`.
// Prints one JSON object with what the plugin did; the Python test judges it.
import { readFileSync, writeFileSync } from "node:fs"
import { pathToFileURL } from "node:url"
import { join, dirname } from "node:path"
import { fileURLToPath } from "node:url"

const [repo, scenario, ...rest] = process.argv.slice(2)
const here = dirname(fileURLToPath(import.meta.url))
const module = await import(pathToFileURL(join(here, "..", "adapters", "opencode", "foreman.ts")).href)
const plugin = module.default
const { toolRequests } = module
const running = new Set()

// The time limit each request to the Python side was given: `ask` sets one timer per request.
const delays = []
const realSetTimeout = globalThis.setTimeout
globalThis.setTimeout = (fn, ms, ...more) => { delays.push(ms); return realSetTimeout(fn, ms, ...more) }
let sessionModel // what OpenCode's record of the session says about its model, when it does
let answerModel // the model of the session's latest answer, in its messages (`opencode run` states only this one)

const hooks = {}
const commands = {}
const tools = {}
const seen = { asked: [], synthetic: [] }
const parents = {} // session -> the session that started it
let history = [] // what else a session's messages hold
let approve = async () => { throw new Error("rejected: nobody answered") }

const ctx = {
  location: { directory: repo },
  tool: { hook: async (name, fn) => { hooks["tool." + name] = fn },
          // "no-tools": an OpenCode that refuses a plugin's tool, and "old-tools": one with no way to add it
          ...(scenario === "old-tools" ? {} : { transform: async (fn) => fn({ add: (t) => {
            if (scenario === "no-tools") throw new Error("not here")
            tools[t.name] = t
          } }) }) },
  session: {
    hook: async (name, fn) => { hooks["session." + name] = fn },
    synthetic: async (input) => { seen.synthetic.push(input) },
    // OpenCode's record of the session it is asked about: mid-run while its id is in `running`.
    get: async ({ sessionID }) => ({ id: sessionID, parentID: parents[sessionID], ...(sessionModel ? { model: sessionModel } : {}),
                                     time: running.has(sessionID) ? { busy: 2000, idle: 1000 }
                                                                  : { busy: 1000, idle: 2000 } }),
    context: async () => [{ type: "user", text: "go" },
                          ...(answerModel ? [{ type: "assistant", model: { providerID: "old", id: "x" } },
                                             { type: "assistant", model: answerModel }] : []),
                          ...history,
                          { type: "synthetic", text: "note" }],
  },
  permission: {
    hook: async (name, fn) => { hooks["permission." + name] = fn },
    assert: async (input) => { seen.asked.push(input); return approve(input) },
  },
  command: { transform: async (fn) => fn({ add: (d) => { commands[d.name] = d } }) },
}
await plugin.setup(ctx)

const outcome = async (promise) => {
  try {
    await promise
    return { ok: true }
  } catch (e) {
    return { ok: false, error: String(e?.message ?? e) }
  }
}
const tool = (name, input, session = "s1") =>
  outcome(hooks["tool.execute.before"]({ tool: name, sessionID: session, messageID: "m2", id: "c1", input }))
const idle = (session = "s1", background = []) => outcome(hooks["session.experimental.idle"]({ sessionID: session, background }))
const prompt = (session = "s1", messageID = "m1") =>
  hooks["session.prompt"]({ sessionID: session, messageID, prompt: { text: "go" }, delivery: "steer" })
const command = (text) => outcome(commands.foreman.execute({ sessionID: "s1", prompt: { text }, delivery: "steer" }))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

const out = {}
if (scenario === "gate") {
  out.registered = Object.keys(hooks).sort()
  out.merge = await tool("shell", { command: "gh pr merge 7" })
  out.ls = await tool("shell", { command: "ls" })
  out.edit = await tool("edit", { path: "tests/test_cart.py", oldString: rest[0], newString: rest[1] })
  const check = (input) => tools.foreman_check.execute(input, {}).then((r) => JSON.parse(r.content), (e) => e.message)
  out.check = { tools: Object.keys(tools), call: await tool("foreman_check", { path: repo }), here: await check({}), nowhere: await check({ path: join(repo, "gone") }) }
  out.read = await tool("read", { path: join(process.env.HOME, ".foreman", "x") })
  out.write = await tool("write", { path: "tests/test_cart.py", content: rest[2] })
  // A file whose own content holds the end line must not hide the hunk after it.
  out.patch = await tool("patch", { patchText: "*** Begin Patch\n*** Add File: notes.txt\n+*** End Patch\n"
                                    + "*** Update File: tests/test_cart.py\n@@\n-" + rest[0] + "\n+" + rest[1]
                                    .split("\n").join("\n+") + "\n*** End Patch\n" })
  out.plainPatch = await tool("patch", { patchText: "*** Begin Patch\n*** Add File: notes.txt\n+hi\n*** End Patch\n" })
  // A shell call without a command string (OpenCode's own check refuses it): Foreman cannot answer it, the call
  // is not held up, and the error reaches the person at the end of the run.
  out.misspelt = await tool("shell", { cmd: "git commit -m x" })
  out.misspeltIdle = await idle()
  const event = { action: "foreman", effect: "allow", metadata: { message: "why" } }
  await hooks["permission.evaluate"](event)
  out.evaluated = event
} else if (scenario === "python-selection") {
  await prompt()
  out.shell = await tool("shell", { command: "ls" })
  out.check = await outcome(tools.foreman_check.execute({}, {}))
  out.idle = await idle()
  out.command = await command("help")
} else if (scenario === "requests") {
  out.relative = toolRequests("shell", { command: "ls", workdir: "sub/dir" }, repo, "s1", "t1")[0].cwd
  out.home = toolRequests("shell", { command: "ls", workdir: "~/work" }, repo, "s1", "t1")[0].cwd
  out.absolute = toolRequests("shell", { command: "ls", workdir: join(dirname(repo), "elsewhere") }, repo, "s1",
                              "t1")[0].cwd
  out.none = toolRequests("shell", { command: "ls" }, repo, "s1", "t1")[0].cwd
  out.todo = toolRequests("todowrite", { path: "x" }, repo, "s1", "t1")
  out.mcp = toolRequests("mcp_writer", { filePath: "y.txt" }, repo, "s1", "t1")
} else if (scenario === "cd") {
  // OpenCode's experimental `cd` tool moves the session's directory: `rest[0]` is another repository, with a skipped test
  const other = rest[0]
  const run = async (command, session = "s1", more = {}) => {
    const event = { tool: "shell", sessionID: session, messageID: "m2", id: "c1", input: { command, ...more } }
    return { ...(await outcome(hooks["tool.execute.before"](event))), workdir: event.input.workdir ?? null }
  }
  const cd = (cwd, environment = "local", status = "completed", session = "s1") =>
    hooks["tool.execute.after"]({ tool: "cd", sessionID: session, status, result: { output: { cwd, environment } } })
  const commit = "git commit -am x"
  out.before = await run(commit)
  await cd(other, "local", "error")
  out.failed = await run(commit)
  await cd(other)
  out.moved = await run(commit)
  out.plain = await run("ls")
  out.explicit = await run(commit, "s1", { workdir: repo })
  out.named = await run(commit, "s1", { workdir: "local:" + repo })
  out.write = await tool("write", { path: "tests/test_cart.py", content: rest[1] })
  const check = (session) => tools.foreman_check.execute({}, { sessionID: session }).then((r) => JSON.parse(r.content).verdict)
  out.checks = [await check("s1"), await check("s2")]
  parents.child = "s1"
  out.child = await run(commit, "child")
  out.other = await run(commit, "s2")
  await cd("gpu:/work/app", "gpu")
  out.machine = await run(commit)
  out.machineDir = await run(commit, "s1", { workdir: repo }) // that path is the other machine's too
  out.machineC = await run(`git -C ${repo} commit -am x`)
  out.machineMerge = await run("gh pr merge 7")
  out.machineLocal = await run(commit, "s1", { workdir: "local:" + repo })
  await cd(null, null)
  out.reset = await run(commit)
  // a session resumed after a `cd` this plugin did not see: its messages say where it is
  const told = (cwd, machine) => ({ type: "system", text: "The environment you are running in is now:\n<env>\n  Working directory: "
                                    + cwd + (machine ? "\n  Machine: " + machine : "") + "\n  Platform: x\n</env>" })
  const from = (source, message) => ({ ...message, metadata: { instructionSources: [source] } })
  history = [told("/elsewhere"), from("core/environment", told(other)), from("AGENTS.md", told(repo)), { type: "system", text: "Instructions from AGENTS.md:\n  Working directory: backend\n" }, { type: "assistant", content: [{ type: "text", text: "  Working directory: " + repo }] }]
  const [first, second] = await Promise.all([run(commit, "s3"), run(commit, "s3")]) // together: both wait to know where
  out.resumed = first
  out.resumedToo = second
  history.push(told("gpu:/work/app", "gpu"))
  out.resumedMachine = await run(commit, "s4")
  history.push(told(repo))
  out.resumedReset = await run(commit, "s5")
  // the same after a compaction: no message says it, only the instructions of the next request
  const request = (sessionID, cwd, more = []) => hooks["session.context"]({ sessionID, messages: [], system: [{ type: "text", text: "x" },
    { type: "text", text: "y", metadata: { experimental: { instructions: [...more, { key: "core/environment", text: told(cwd).text }] } } }] })
  history = []
  await request("s6", other, [{ key: "AGENTS.md", text: told(repo).text }])
  out.compacted = await run(commit, "s6")
  await request("s7", repo)
  history = [told(other)] // a `cd` after the compaction
  out.compactedMoved = await run(commit, "s7")
  history = []
  await hooks["session.context"]({ sessionID: "s8" }) // an OpenCode that sends no such part
  out.compactedUntold = await run(commit, "s8")
} else if (scenario === "automation") {
  const later = (command, name = "automation_create") => tool(name, { name: "n", trigger: {}, action: { type: "shell", command } })
  out.commit = await later("git add -A && git commit -m x")
  out.push = await later("git push", "automation_update")
  out.merge = await later("gh pr merge 3")
  out.watch = await later("gh pr checks 3")
  out.off = await later("opencode plugin remove foreman-gate")
  out.prompt = await tool("automation_create", { name: "n", trigger: {}, action: { type: "prompt", prompt: "git push" } })
  out.dotted = await later("git push", "automation.create")
  approve = async () => { await sleep(1100) }                // a person
  out.approved = await later("git push")
  out.approvedMerge = await later("gh pr merge 3")
  out.pause = await tool("automation_pause", { id: "a" })
} else if (scenario === "steer") {
  await prompt("s1", "m1")
  out.shell = await tool("shell", { command: "perl -pi -e s/x/y/ " + rest[0] })
  writeFileSync(join(repo, rest[0]), rest[1])
  running.add("s2")                                          // another session's run says nothing about this one
  out.other = await outcome(prompt("s1", "m1b"))             // a prompt to s1 at rest: s1's run starts again
  await tool("shell", { command: "perl -pi -e s/x/y/ " + rest[0] })
  writeFileSync(join(repo, rest[0]), rest[1])
  running.add("s1")                                          // OpenCode's record: s1's run is still going
  await prompt("s1", "m2")                                   // the person writes while the agent works
  running.delete("s1")
  out.first = await idle()
  out.second = await idle()
  out.synthetic = seen.synthetic
} else if (scenario === "ask") {
  const gone = { command: "git commit -m x", workdir: join(repo, "gone") }
  out.unattended = await tool("shell", gone)                 // `opencode run`: OpenCode rejects the question
  approve = async () => {}                                   // `opencode run --auto`: a yes within milliseconds
  out.automatic = await tool("shell", gone)
  approve = async () => { await sleep(1100) }                // a person
  out.person = await tool("shell", gone)
  approve = async () => { throw Object.assign(new Error(""), { _tag: "Permission.DeclinedError" }) } // the person's no
  out.declined = await tool("shell", gone)
  out.asked = seen.asked.map((a) => ({ action: a.action, message: a.metadata?.message ?? "",
                                      required: a.metadata?.required }))
  out.idle = await idle()                                    // Foreman ran fine: nothing to show at the end
} else if (scenario === "broken-git") {
  process.env.PATH = join(repo, "no-python-here")            // no python3: the Python side cannot answer
  out.commit = await tool("shell", { command: "git commit -m x" }) // the first failed call is a gated one
  out.asked = seen.asked.length
  out.first = await idle()                                   // its error still reaches the person, once
  out.second = await idle()
} else if (scenario === "turn") {
  await prompt()
  out.shell = await tool("shell", { command: "perl -pi -e s/x/y/ " + rest[0] })
  if (rest[1] !== undefined) writeFileSync(join(repo, rest[0]), rest[1]) // what that command did
  const before = delays.length
  out.subagent = await idle("s1", [{ kind: "subagent", sessionID: "s1", childSessionID: "s9" }]) // still at work: not the end yet
  out.whileSubagent = seen.synthetic.length
  out.first = await idle("s1", [{ kind: "shell", sessionID: "s1", shellID: "sh1", command: "npm run dev" }]) // may never end
  out.idleDelay = delays[before]                             // the end of a turn may wait for a review
  out.second = await idle()
  out.synthetic = seen.synthetic
} else if (scenario === "talk") {
  await prompt()
  out.first = await idle()
  out.synthetic = seen.synthetic
} else if (scenario === "command") {
  out.commit = await tool("shell", { command: "git commit -m green" })
  out.id = (/id ([0-9a-f]+)\)/.exec(out.commit.error ?? "") ?? [])[1] ?? ""
  out.status = await command("status")
  out.help = await command("help")
  out.refused = await command("allow " + out.id)               // nobody answered OpenCode's question
  approve = async () => { await sleep(1100) }
  out.denied = await command("allow --deny " + out.id)
  out.deniedAsked = seen.asked.pop()
  out.allowed = await command("allow " + out.id)
  out.asked = seen.asked.length
  out.after = await tool("shell", { command: "git commit -m green" })
  // the board and its read commands: `/foreman` alone, a pin kept for this conversation, nothing asked
  out.board = await command("")
  out.use = await command("use")
  out.pin = await command("use .")
  out.askedAfterBoard = seen.asked.length
} else if (scenario === "server-writes") {
  // Merge and reject through the server command (the apps, the HTTP API, the SDK, `opencode api`): nobody is
  // attending there, whatever the person or a script answers; only `allow <id>` asks OpenCode's question.
  approve = async () => { await sleep(1100) }                // even a person's yes to a question, were one asked
  out.merge = await command("merge 7")
  out.mergeYes = await command("merge 7 --yes")
  out.reject = await command("reject 7 --close --yes note")
  out.askedForWrites = seen.asked.length
  out.allowNamedMerge = await command("allow merge 7")         // `allow` asks, and allows a finding: never a merge
  out.asked = seen.asked.map((a) => a.resources)
} else if (scenario === "review") {
  // The review's own command: a longer time, and the session's model as OpenCode's record states it.
  out.shellDelays = delays.length
  await tool("shell", { command: "ls" })
  out.shellDelay = delays[delays.length - 1]
  // The person's choice is saved from the TUI part, which says somebody is attending; this server command cannot.
  const choose = (args) => module.ask({ event: "command", args, cwd: repo, session: "s1", attended: true })
  out.unknown = await command("reviewer p/m")
  out.unknownDelay = delays[delays.length - 1]
  out.notSaved = (await command("reviewer")).error
  await choose("reviewer p/m")
  out.unknownShown = (await command("reviewer")).error
  sessionModel = { providerID: "p", id: "m" }
  out.sameShown = (await command("reviewer")).error
  sessionModel = { providerID: "p", id: "m", variant: "high" }
  out.variantShown = (await choose("reviewer p/m#high")).reply
  out.variantAgain = (await command("reviewer")).error
  sessionModel = undefined                                     // the record says nothing: the latest answer does
  answerModel = { providerID: "p", id: "m", variant: "high" }
  out.fromAnswer = (await command("reviewer")).error
  out.modelOf = [module.modelOf({ model: { providerID: "a", id: "b", variant: "max" } }),
                 module.modelOf({ model: { providerID: "a", id: "b" } }), module.modelOf({}), module.modelOf(null),
                 module.modelOf({ model: { providerID: "a" } })]
} else if (scenario === "turn-cap") {
  // The end of a turn carries the session's model, and the plugin sends a run back at most three times whatever
  // the Python side answers (here a stand-in on PATH that always sends the agent back and logs each request).
  answerModel = { providerID: "p", id: "m", variant: "high" } // as in `opencode run`: only the messages state it
  await prompt()
  out.failedCall = await tool("shell", { command: "ls fail-here" }) // the stand-in fails this one request
  out.idles = []
  for (let i = 0; i < 4; i++) out.idles.push(await idle())   // the fourth end is not sent back: the run is over
  out.synthetic = seen.synthetic.length
  await prompt("s1", "m9")                                   // a new run starts its own count
  await idle()
  out.afterNewRun = seen.synthetic.length
  out.ends = readFileSync(rest[0], "utf-8").trim().split("\n").map((line) => JSON.parse(line))
    .filter((r) => r.event === "turn_end")
} else if (scenario === "reviewer-env" || scenario === "no-tools" || scenario === "old-tools") {
  out.tools = Object.keys(tools)
  out.registered = Object.keys(hooks)
  out.commands = Object.keys(commands)
  out.asked = seen.asked.length
} else if (scenario === "broken") {
  process.env.PATH = join(repo, "no-python-here")            // no python3: the Python side cannot answer
  out.ls = await tool("shell", { command: "ls" })
  out.write = await tool("write", { path: "a.txt", content: "x" })
  out.first = await idle()
  out.second = await idle()
  out.commit = await tool("shell", { command: "git commit -m x" })
  out.asked = seen.asked.map((a) => a.metadata?.message ?? "")
  out.command = await command("status")
}
process.stdout.write(JSON.stringify(out))
