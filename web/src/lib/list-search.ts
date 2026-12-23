import { create } from 'zustand'

/**
 * Filters, sort and page of the list pages live in the URL, so Back, reload and a shared link show the
 * same list. These functions read the URL: a value the page cannot use is dropped, never sent to the API.
 */

const CYCLE_SORTS = [
  'risk_score_pit',
  'risk_score_batch',
  'start_ts',
  'duration_h',
  'amount_usd',
  'account_cycles_pit',
] as const
export type CycleSort = (typeof CYCLE_SORTS)[number]

export type CyclesSearch = {
  q?: string
  hops?: number
  risk?: number
  format?: string
  currency?: string
  day?: string
  truth?: boolean
  min?: number
  window?: number
  sort?: CycleSort
  order?: 'asc'
  page?: number
}

export type AccountsSearch = { q?: string }

type Raw = Record<string, unknown>

// The router parses URL values as JSON: "123" arrives as a number, "true" as a boolean.
const text = (v: unknown) =>
  typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean'
    ? String(v) || undefined
    : undefined
const oneOf = <T extends string>(v: unknown, options: readonly T[]) =>
  options.find((o) => o === text(v))
const int = (v: unknown, min: number, max: number) => {
  const n = Number(text(v))
  return Number.isInteger(n) && n >= min && n <= max ? n : undefined
}

export function parseCyclesSearch(s: Raw): CyclesSearch {
  const day = text(s.day)
  const min = Number(text(s.min))
  const page = int(s.page, 1, 1_000_000)
  const sort = oneOf(s.sort, CYCLE_SORTS)
  return {
    q: text(s.q),
    hops: int(s.hops, 2, 3),
    risk: [45, 75].find((r) => r === Number(text(s.risk))),
    format: text(s.format),
    currency: text(s.currency),
    day: day && /^\d{4}-\d{2}-\d{2}$/.test(day) ? day : undefined,
    truth: text(s.truth) === 'true' ? true : text(s.truth) === 'false' ? false : undefined,
    min: min > 0 && Number.isFinite(min) ? min : undefined,
    window: int(s.window, 1, 72),
    sort: sort === 'risk_score_pit' ? undefined : sort,
    order: oneOf(s.order, ['asc']),
    page: page === 1 ? undefined : page,
  }
}

export function parseAccountsSearch(s: Raw): AccountsSearch {
  return { q: text(s.q) }
}

/** The last state of each list in this tab, for the "back to the list" links of the detail pages. */
export const useLastSearch = create<{
  cycles: CyclesSearch
  accounts: AccountsSearch
}>()(() => ({ cycles: {}, accounts: {} }))
