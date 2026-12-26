/** What Foreman's panel keeps for the session (`$.state`), as `adapters/foreman_hosts/panel.py` answers it. */
export type Station = { name: string; status: string | null; detail?: string }
export type Line = { stage: string; text: string; stages?: Station[]; stale: boolean | null } | null
export type Reason = { label: string; file: string | null; line: number | null; message: string; fix: string | null }
export type Finding = { severity: string; file: string; line: number | null; title: string; why: string }
export type PullRequest = { number: number; title: string; branch: string; line: Line; draft: boolean; mergeable: string; ci: string }
export type Repository = {
  problem: string | null
  name: string
  slug: string
  path: string
  branch: { name: string; verdict: string | null; reasons: Reason[]; problem: string | null; uncommitted: number | null }
  prs: PullRequest[]
  issues: { number: number; title: string }[]
  github: string | null
  trials: boolean
}
export type WaitingChange = { number: number | null; branch: string; title: string; stage: string; line: string; path: string; repository: string; current: boolean }
export type Allow = { id: string; label: string; file: string; line: number | null; message: string; marked_line: string | null; covers: string | null; path: string; repository: string; current: boolean }
export type Waiting = { problem: string | null; changes: WaitingChange[]; allows: Allow[] }
export type Change = {
  problem: string | null
  number: number | null
  branch: string
  title: string
  base: string | null
  head: string | null
  url: string | null
  slug: string
  path: string
  ci: string | null
  closes: string[]
  verdict: string | null
  reasons: Reason[]
  line: Line
  waits: { kind: string; text: string }[]
  review: { verdict: string; model: string | null; stale: boolean | null; findings: Finding[]; error: string | null } | null
}
export type Rejection = {
  problem: string | null
  number: number
  title: string
  slug: string
  head: string
  digest: string
  before: string
  note_heading: string
  after: string
  needs_note: boolean
  path: string
}
export type Question = { id: string; question: string; options: { value: string; label: string }[] }
export type Screen =
  | { at: 'home' }
  | { at: 'change'; number?: number; branch?: string; repo: string }
  | { at: 'reject'; number: number; repo: string }
  | { at: 'ask'; args: string; question: Question }
  | { at: 'reviewer' }
export type Job = { id: number; label: string; since: number }
export type Said = { text: string; isBad: boolean } | null

declare module 'claude-code' {
  interface PluginState {
    foreman: {
      screen: Shaped<Screen>
      waiting: Shaped<Waiting | null>
      repository: Shaped<Repository | null>
      change: Shaped<Change | null>
      rejection: Shaped<Rejection | null>
      jobs: Shaped<Job[]>
      said: Shaped<Said>
      trouble: Shaped<Record<string, string>>
      note: string
      isClosing: boolean
      isOpen: boolean
      reviewer: string
      unfolded: string
      tick: number
    }
  }
}
