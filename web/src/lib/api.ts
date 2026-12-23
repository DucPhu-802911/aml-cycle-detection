import { useQuery } from '@tanstack/react-query'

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
  '/api/model/eval': 'model_eval.json',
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

/** GET a path of the API as JSON (for lists that load more pages). */
export const fetchApi = <T>(path: string) => getJson<T>(apiUrl(path))

/** An answer that waiting cannot change (404, 422): neither retried nor polled. */
function isFinal(e: Error | null) {
  const s = (e as { status?: number } | null)?.status
  return s !== undefined && s >= 400 && s < 500 && s !== 408 && s !== 429
}

/** Retries cover a server that wakes up; once they fail, the page asks again until the API is back. */
export const livePolicy = {
  staleTime: 5 * 60_000,
  retry: (n: number, e: Error) => !isFinal(e) && n < 4,
  retryDelay: 4000,
  refetchInterval: (q: { state: { status: string; error: Error | null } }) =>
    q.state.status === 'error' && !isFinal(q.state.error) ? 10_000 : false,
} as const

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
    ...livePolicy,
    // keep the previous result while a slider changes; else fall back to the static snapshot
    placeholderData: ((prev: T | undefined) => prev ?? snapshot.data) as never,
  })
  // The snapshot also stays while the API answers with errors.
  const usingSnapshot =
    !!snapshot.data && (live.isPlaceholderData || live.data === undefined)
  return { ...live, data: live.data ?? snapshot.data, usingSnapshot }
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
  const live = useQuery<T, Error, T>({
    queryKey: ['api', path],
    queryFn: () => getJson<T>(apiUrl(path)),
    ...livePolicy,
    placeholderData: ((prev: T | undefined) => snapshot.data ?? prev) as never,
  })
  const usingSnapshot =
    !!snapshot.data && (live.isPlaceholderData || live.data === undefined)
  return {
    ...live,
    data: live.data ?? snapshot.data,
    usingSnapshot,
    /** `data` still answers the previous path: its rows and total must not be shown as this one's. */
    isPrevious: live.isPlaceholderData && !usingSnapshot,
  }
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
    /** cases the precision covers: 200, or all of them when there are fewer (older API: absent) */
    top_k?: number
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
  /** false: the API has no profile page for this account */
  account_published?: boolean
}

export type TypologiesResponse = {
  summary: TypologySummaryRow[]
  /** one page of alerts; `alerts` of each summary row is the full count */
  alerts: TypologyAlertRow[]
  /** absent: an older API that cannot page */
  offset?: number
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
  /** search only: accounts that match in all (older API: absent) */
  total_matches?: number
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
    counterparty_published?: boolean
  }[]
  network: { nodes: { id: string; focus: boolean; published?: boolean }[]; edges: NetEdge[] }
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
  /** first transfer of the case; cases share transfers, so do not add this up */
  usd: number
  laund: number
  /** labelled transactions of the case, as positions in `sim_tx_usd` */
  tx?: number[]
}

export type Alerts = {
  total: number
  /** queue length; `rows` is the union of the top `limit` by each score */
  limit?: number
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
  sim_tx_usd?: number[]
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

export type ScoreReason = {
  code: string
  label: string
  detail: string
  impact: number
}

export type ScoreResultRow = {
  row_index: number
  tx_id: string | null
  timestamp: string
  from_account: string
  to_account: string
  amount_paid: number
  payment_currency: string
  amount_received: number
  receiving_currency: string
  payment_format: string
  risk_probability: number
  risk_score: number
  risk_band: 'High' | 'Medium' | 'Low'
  flagged: boolean
  reasons: ScoreReason[]
}

export type ScoreResponse = {
  model: {
    version: string
    trained_on: string
    threshold: number
    threshold_pct: number
    num_trees: number
    num_features: number
  }
  summary: {
    scored_rows: number
    history_rows: number
    flagged_alerts: number
    high_risk: number
    medium_risk: number
    low_risk: number
    elapsed_ms: number
  }
  results: ScoreResultRow[]
}

export type ScoreRowError = {
  row: number
  section?: string
  field: string
  message: string
}

export type ScoreApiError = Error & {
  status?: number
  totalErrors?: number
  rowErrors?: ScoreRowError[]
}

export async function scoreCsvUpload(
  file: File,
  historyFile?: File | null
): Promise<ScoreResponse> {
  const form = new FormData()
  form.append('file', file)
  if (historyFile) {
    form.append('history_file', historyFile)
  }
  const resp = await fetch(apiUrl('/api/score'), {
    method: 'POST',
    body: form,
  })
  if (!resp.ok) {
    let msg = `${resp.status} ${resp.statusText}`
    let rowErrors: ScoreRowError[] | undefined
    let totalErrors: number | undefined
    try {
      const body = await resp.json()
      const detail = body?.detail
      if (typeof detail === 'string') {
        msg = detail
      } else if (detail && typeof detail === 'object') {
        msg = detail.message || msg
        rowErrors = Array.isArray(detail.errors) ? detail.errors : undefined
        totalErrors = typeof detail.total_errors === 'number' ? detail.total_errors : undefined
      }
    } catch {
      // keep HTTP status text
    }
    const err = new Error(msg) as ScoreApiError
    err.status = resp.status
    err.rowErrors = rowErrors
    err.totalErrors = totalErrors
    throw err
  }
  return (await resp.json()) as ScoreResponse
}

export type EvalSplitMetrics = {
  rows: number
  positives: number
  base_rate: number
  days: string[]
  pr_auc: number
  roc_auc: number
  threshold: number
  at_threshold: {
    tp: number
    predicted: number
    actual: number
    precision: number
    recall: number
    f1: number
    lift: number
  }
  precision_at_k: Record<
    string,
    { k: number; k_effective: number; tp: number; precision: number; recall: number; lift: number }
  >
  daily_alert_budget: Record<
    string,
    { alerts_per_day: number; days: number; total_alerts: number; tp: number; precision: number; recall: number; lift: number }
  >
}

export type ModelEvalResponse = {
  generated_at: string
  model: {
    path: string
    size_bytes: number
    size_mb: number
    num_features: number
    num_trees: number
    threshold_selected_on_validation: number
    serving_parity_max_abs_diff: number
  }
  split_design: {
    description: string
    train_days: string[]
    val_days: string[]
    test_days: string[]
    train_rows: number
    train_positives: number
  }
  hi_small: {
    validation: EvalSplitMetrics
    test_headline: EvalSplitMetrics
    drain_out_tail_days_11_18: EvalSplitMetrics
    drain_out_tail_days_12_18: EvalSplitMetrics
  }
  baselines_on_hi_small_test: {
    cycle_rule_24h: EvalSplitMetrics['at_threshold']
    cycle_rule_24h_pit60: EvalSplitMetrics['at_threshold']
    degree_only_lgbm: EvalSplitMetrics
    degree_only_heuristic_24h: EvalSplitMetrics
    amount_only_usd: EvalSplitMetrics
  }
  feature_importance_top25: { feature: string; gain: number; gain_pct: number; splits: number }[]
  li_small_out_of_sample?: {
    dataset: string
    active_days_1_10: EvalSplitMetrics
    days_9_10_window: EvalSplitMetrics
    drain_out_tail_days_11_17: EvalSplitMetrics
    all_days: EvalSplitMetrics
  } | null
}
