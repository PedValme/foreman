/**
 * `foreman_check`, the one tool the agent has of Foreman outside Hermes: the verdict of the branch it works on, before it
 * tries to commit. It asks `../foreman_hosts/panel.py` (`check`), and only reads: nothing a person
 * decides is a tool (docs/rules.md, rule 24). Codex's is `../foreman_hosts/codex_dialog.py`.
 */
export const CHECK = {
  name: "foreman_check",
  title: "Foreman's verdict",
  description:
    "Foreman's verdict for the current branch of a git repository, as JSON: CLEAN, BLOCKED, INCOMPLETE or NEEDS YOUR OK (only the " +
    "user can allow that), with each reason's file, line and fix. It reads; it changes nothing. Call it before you commit or open a pull request.",
  input: {
    type: "object",
    properties: { path: { type: "string", description: "A file or folder in the repository. Default: the session's directory." } },
    additionalProperties: false,
  },
}
export const CHECK_MS = 90_000 // a verdict has 60 seconds, and gh its own time

/** What the agent reads, or an Error with why there is no verdict. */
export function checkAnswer(answer: unknown): string | Error {
  const a = (answer !== null && typeof answer === "object" ? answer : {}) as { what?: unknown; refused?: unknown; problem?: unknown }
  if (typeof a.refused === "string") return new Error(a.refused)
  if (typeof a.problem === "string" && a.problem) return new Error(a.problem)
  return a.what === "change" ? JSON.stringify(a) : new Error("Foreman gave no answer.")
}
