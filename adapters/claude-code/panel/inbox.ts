import type { Waiting, WaitingChange } from '../types'

export type Row = WaitingChange & { why?: string; ci?: string | null; head?: string | null; slug?: string }
export type Inbox = Omit<Waiting, 'changes'> & {
  total?: number
  news?: number // what a notice compares: without what was already there when GitHub first answered
  sentence?: string
  inbox?: { total: number; news?: number; sentence: string; certain: boolean; problem?: string | null }
  changes: Row[]
  put_off?: Row[]
}
