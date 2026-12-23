/**
 * Single source of truth on the frontend for selecting and labeling
 * Point-in-Time (trailing 7d closed cycles, end_ts <= t) vs Whole-period Batch risk scores.
 */

export type RiskMode = 'pit' | 'batch'

export const DEFAULT_RISK_MODE: RiskMode = 'pit'

export const RISK_MODE_LABEL: Record<RiskMode, string> = {
  pit: 'Point-in-Time (7d closed)',
  batch: 'Whole-period batch (18d)',
}

export type RiskScoredRow = {
  risk_score_pit?: number | null
  risk_score_batch?: number | null
  account_cycles_pit?: number | null
  account_cycles_batch?: number | null
  pts_repeat_pit?: number | null
  pts_repeat_batch?: number | null
}

export function getRiskScore(row: RiskScoredRow, mode: RiskMode = DEFAULT_RISK_MODE): number {
  if (mode === 'batch') {
    return row.risk_score_batch ?? row.risk_score_pit ?? 0
  }
  return row.risk_score_pit ?? row.risk_score_batch ?? 0
}

export function getAccountCycles(row: RiskScoredRow, mode: RiskMode = DEFAULT_RISK_MODE): number {
  if (mode === 'batch') {
    return row.account_cycles_batch ?? row.account_cycles_pit ?? 0
  }
  return row.account_cycles_pit ?? row.account_cycles_batch ?? 0
}

export function getRepeatPoints(row: RiskScoredRow, mode: RiskMode = DEFAULT_RISK_MODE): number {
  if (mode === 'batch') {
    return row.pts_repeat_batch ?? row.pts_repeat_pit ?? 0
  }
  return row.pts_repeat_pit ?? row.pts_repeat_batch ?? 0
}

/**
 * The top `limit` rows of one queue. The API sends the union of the point-in-time and the batch queue in
 * point-in-time order; Array.prototype.sort is stable, so ties keep that order.
 */
export function rankQueue<T extends RiskScoredRow>(rows: T[], mode: RiskMode, limit: number): T[] {
  return [...rows].sort((a, b) => getRiskScore(b, mode) - getRiskScore(a, mode)).slice(0, limit)
}
