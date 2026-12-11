import { useQuery, keepPreviousData } from '@tanstack/react-query'

/**
 * Base URL of the FastAPI service. Empty in dev (Vite proxies /api).
 * On Render the blueprint passes the bare host ("xyz.onrender.com"), so a scheme is added.
 */
const RAW_API = (import.meta.env.VITE_API_URL ?? '').trim().replace(/\/$/, '')
function normalizeApiUrl(raw: string): string {
  if (!raw) return ''
  if (/^https?:\/\//.test(raw)) return raw
  // Render Blueprint `fromService.property: host` returns a bare service name without `.onrender.com`
  const host =
    !raw.includes('.') && !raw.startsWith('localhost')
      ? `${raw}.onrender.com`
      : raw
  return `https://${host}`
}
export const API_URL = normalizeApiUrl(RAW_API)

/**
 * Snapshots: the free Render instance sleeps after 15 min idle and needs ~30-60 s to wake up.
 * The most visited views ship as static JSON in the frontend build, so they render instantly
 * while the live API wakes up in the background.
 */
const SNAPSHOTS: Record<string, string> = {
  '/api/overview?window=24': 'overview_24.json',
  '/api/sensitivity': 'sensitivity.json',
  '/api/pipeline': 'pipeline.json',
  '/api/alerts?window=24&limit=300': 'alerts_24.json',
  '/api/cycles/facets': 'facets.json',
  '/api/accounts/top': 'accounts_top.json',
  '/api/patterns/coverage': 'patterns_coverage.json',
  '/api/typologies': 'typologies.json',
  '/api/cycles/C3-00289': 'cycle_C3-00289.json',
  '/api/cycles?window=24&page=1&page_size=20&sort=risk_score_pit&order=desc':
    'cycles_default.json',
}

async function getJson<T>(url: string, timeoutMs = 90_000): Promise<T> {
  const ctrl = new AbortController()
  const t = setTimeout(() => ctrl.abort(), timeoutMs)
  try {
    const r = await fetch(url, { signal: ctrl.signal })
    if (!r.ok) {
      const err = new Error(`${r.status} ${r.statusText}`) as Error & {
        status?: number
      }
      err.status = r.status
      throw err
    }
    return (await r.json()) as T
  } finally {
    clearTimeout(t)
  }
}

export function buildPath(
  path: string,
  params?: Record<string, string | number | boolean | undefined | null>
) {
  if (!params) return path
  const q = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== null && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
    .join('&')
  return q ? `${path}?${q}` : path
}

export function apiUrl(path: string) {
  return `${API_URL}${path}`
}

export function useApi<T>(path: string | null) {
  const snap = path ? SNAPSHOTS[path] : undefined
  const snapshot = useQuery<T>({
    queryKey: ['snapshot', snap],
    queryFn: () => getJson<T>(`/snapshot/${snap}`, 10_000),
    enabled: !!snap,
    staleTime: Infinity,
    retry: false,
  })
  const live = useQuery<T, Error, T>({
    queryKey: ['api', path],
    queryFn: () => getJson<T>(apiUrl(path!)),
    enabled: !!path,
    staleTime: 5 * 60_000,
    retry: (n, e) => (e as { status?: number }).status !== 404 && n < 4,
    retryDelay: 4000,
    // keep the previous result while a slider changes; else fall back to the static snapshot
    placeholderData: ((prev: T | undefined) => prev ?? snapshot.data) as never,
  })
  const usingSnapshot = !!snap && live.isPlaceholderData && !!snapshot.data
  return { ...live, usingSnapshot }
}

export function usePagedApi<T>(path: string) {
  const snap = SNAPSHOTS[path]
  const snapshot = useQuery<T>({
    queryKey: ['snapshot', snap],
    queryFn: () => getJson<T>(`/snapshot/${snap}`, 10_000),
    enabled: !!snap,
    staleTime: Infinity,
    retry: false,
  })
  return useQuery<T, Error, T>({
    queryKey: ['api', path],
    queryFn: () => getJson<T>(apiUrl(path)),
    staleTime: 5 * 60_000,
    retry: 4,
    retryDelay: 4000,
    placeholderData: ((prev: T | undefined) =>
      (snap ? snapshot.data : undefined) ?? keepPreviousData(prev)) as never,
  })
}

/* ---------- API types ---------- */

export type WindowMetrics = {
  window_hours: number
  cycles2: number
  cycles3: number
  laundering2: number
  laundering3: number
  flagged: number
  true_pos: number
  precision: number
  recall: number
  lift: number
  baseline_true_pos: number
  baseline_precision: number
  baseline_recall: number
  vs_baseline: number | null
}

export type Overview = {
  dataset: string
  time_range: [string, string]
  params: {
    window_hours: number
    max_window_hours: number
    hub_threshold: number
    dev_day: string
    hops?: number[]
    fan_out_min_peers?: number
    pass_through_min_in?: number
    pass_through_min_out?: number
  }
  raw_rows: number
  clean_rows: number
  clean_laundering: number
  accounts: number
  base_rate: number
  metrics: WindowMetrics
  daily: {
    day: string
    transactions: number
    laundering: number
    cycles: number
    laundering_cycles: number
  }[]
  payment_formats: {
    payment_format: string
    transactions: number
    laundering: number
  }[]
  laundering_cycle_patterns: { pattern_type: string; cycles: number }[]
  featured_cycle_id?: string | null
  typologies?: TypologySummaryRow[]
  pit_summary?: {
    batch_p200: number
    pit_p200: number
    random_base: number
    usd_flagged: number
    usd_laundering: number
  }
  note?: string
}

export type TypologyCode = 'ROUND_TRIP' | 'FAN_OUT' | 'PASS_THROUGH' | 'COMBINED'

export type TypologySummaryRow = {
  typology: TypologyCode
  name: string
  rule: string
  alerts: number
  flagged_tx: number
  true_pos: number
  precision: number
  recall: number
  lift: number
  amount_usd_flagged: number
  amount_usd_laundering: number
  baseline_precision: number
  vs_baseline: number | null
}

export type TypologyAlertRow = {
  alert_id: string
  typology: 'FAN_OUT' | 'PASS_THROUGH'
  account: string
  day: string
  in_peers: number
  out_peers: number
  tx_count: number
  amount_usd: number
  start_ts: string
  end_ts: string
  laundering_tx: number
  is_laundering: boolean
  precision_tx: number
}

export type TypologiesResponse = {
  summary: TypologySummaryRow[]
  alerts: TypologyAlertRow[]
  params: {
    fan_out_min_peers: number
    pass_through_min_in: number
    pass_through_min_out: number
    dev_day: string
  }
}

export type CycleRow = {
  cycle_id: string
  hops: number
  origin: string
  path: string[]
  start_ts: string
  end_ts: string
  duration_h: number
  max_gap_h: number
  amount_out: number
  currency_out: string
  amount_back: number
  currency_back: string
  return_ratio: number | null
  payment_formats: string[]
  account_cycles_pit: number
  account_cycles_batch: number
  risk_score_pit: number
  risk_score_batch: number
  is_laundering: boolean
  pattern_types: string[]
  amount_usd?: number
  start_day?: string
}

export type CyclePage = {
  total: number
  page: number
  page_size: number
  rows: CycleRow[]
}

export type Step = {
  step: number
  tx_id: string
  src: string
  dst: string
  ts: string
  gap_h: number
  amount_paid: number
  currency_paid: string
  amount_received: number
  currency_received: string
  payment_format: string
  label: number
  src_bank: string
  src_entity: string
  dst_bank: string
  dst_entity: string
}

export type CycleDetail = {
  cycle: CycleRow & {
    pts_repeat_pit: number
    pts_repeat_batch: number
    pts_ach: number
    pts_three_hops: number
    pts_fast: number
    laundering_steps: number
    start_day: string
  }
  steps: Step[]
  related: {
    cycle_id: string
    hops: number
    start_ts: string
    end_ts?: string
    risk_score_pit: number
    risk_score_batch: number
    is_laundering: boolean
    max_gap_h: number
  }[]
}

export type AccountBrief = {
  account: string
  bank_name: string
  entity_name: string
  out_degree?: number
  in_degree?: number
  cycles_24h: number
  max_risk: number | null
  max_risk_pit?: number | null
  max_risk_batch?: number | null
}

export type NetEdge = {
  source: string
  target: string
  transactions: number
  laundering: number
  in_cycle: boolean
}

export type AccountDetail = {
  account: {
    account: string
    bank_name: string
    entity_id: string
    entity_name: string
    out_degree: number
    in_degree: number
  }
  summary: {
    transactions: number
    cycles: number
    cycles_3hop: number
    max_risk: number | null
    max_risk_pit?: number | null
    max_risk_batch?: number | null
    counterparties: number
    laundering_transactions: number
  }
  cycles: {
    cycle_id: string
    hops: number
    path: string[]
    start_ts: string
    end_ts?: string
    duration_h: number
    max_gap_h: number
    amount_out: number
    currency_out: string
    amount_usd?: number
    account_cycles_pit?: number
    account_cycles_batch?: number
    risk_score_pit: number
    risk_score_batch: number
    is_laundering: boolean
    pattern_types: string[]
  }[]
  transactions: {
    tx_id: string
    ts: string
    src: string
    dst: string
    amount_paid: number
    currency_paid: string
    payment_format: string
    label: number
    direction: 'in' | 'out'
  }[]
  network: { nodes: { id: string; focus: boolean }[]; edges: NetEdge[] }
}

export type AlertRow = CycleRow & {
  pts_repeat_pit: number
  pts_repeat_batch: number
  pts_ach: number
  pts_three_hops: number
  pts_fast: number
  amount_usd?: number
}

export type ScoreBand = { band: string; cycles: number; precision: number }

/** One alert-pool cycle with binary rule flags, for client-side what-if re-ranking. */
export type SimPoolRow = {
  cycle_id: string
  rep_batch: number
  rep_pit: number
  ach: number
  h3: number
  fast: number
  usd: number
  laund: number
}

export type Alerts = {
  total: number
  rows: AlertRow[]
  precision_curve: {
    k: number
    precision_at_k: number
    precision_at_k_pit?: number
    base: number
  }[]
  bands: ScoreBand[]
  bands_pit?: ScoreBand[]
  sim_pool?: SimPoolRow[]
  scoring: { key?: string; rule: string; points: number }[]
}

export type Pipeline = {
  funnel: { layer: string; rows: number; laundering: number }[]
  checks: Record<string, boolean>
  orphan_accounts: number
  hubs: { acc: string; out_deg: number; in_deg: number }[]
  cycle_search: { paths2: number; cycles2: number; cycles3: number }
  typology_counts?: Record<string, number>
  dbt_models?: { layer: string; name: string; tests: number; desc: string }[]
  runtime: {
    spark: string
    cores: number
    driver_memory: string
    shuffle_partitions: number
    os: string
    timings_s: Record<string, number>
    total_s: number
  }
  params: Overview['params']
  generated_at: string
  benchmark: {
    cores?: number
    scaling?: {
      subset: string
      transactions: number
      seconds: number
      paths2: number
      cycles2: number
      cycles3: number
    }[]
    caching?: { config: string; seconds: number }[]
    partitions?: { shuffle_partitions: number; seconds: number }[]
  }
}

export type PatternCoverage = {
  pattern_id: number
  pattern_desc: string
  n_tx: number
  complete: boolean
  cycle_id: string | null
  max_gap_h: number | null
}[]
