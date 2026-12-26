import type { Allow, Waiting, WaitingChange } from '../types'

export type Row = WaitingChange & { why?: string; ci?: string | null; head?: string | null; slug?: string }
/** One that is not the person's turn: `said` is why it is where it is, `age` since when, in seconds. */
export type Listed = {
  number: number | null
  branch: string
  title: string
  repository: string
  slug: string
  path: string
  current: boolean
  age: number | null
  view: string
  said: string
}
export type List = { rows: Listed[]; more: number; allows?: Allow[] }
export type Inbox = Omit<Waiting, 'changes'> & {
  total?: number
  news?: number // what a notice compares: without what was already there when GitHub first answered
  sentence?: string
  inbox?: {
    total: number
    news?: number
    sentence: string
    headline?: string // the sentence in two: what is said big, and what is said small
    detail?: string
    certain: boolean
    problem?: string | null
    counts?: Record<string, number>
    unchecked?: { repo: string; why: string; missing?: boolean }[]
  }
  changes: Row[]
  put_off?: Row[]
  lists?: Partial<Record<'blocked' | 'moving' | 'history' | 'trials', List>>
}
