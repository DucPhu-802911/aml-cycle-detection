import { type MonitoringAlert } from '@/lib/monitoring-api'

export const STR_DRAFT_NOTICE =
  'DRAFT for the compliance officer. Not the official form of the State Bank of Vietnam; check every field and complete the reporting entity\u2019s details before filing.'

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso) return '–'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const yyyy = d.getUTCFullYear()
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0')
  const dd = String(d.getUTCDate()).padStart(2, '0')
  const hh = String(d.getUTCHours()).padStart(2, '0')
  const mi = String(d.getUTCMinutes()).padStart(2, '0')
  const ss = String(d.getUTCSeconds()).padStart(2, '0')
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}:${ss} UTC`
}

export function formatScore(score: string | number | null | undefined): string {
  if (score === null || score === undefined || score === '') return '–'
  const n = typeof score === 'number' ? score : Number(score)
  if (Number.isNaN(n)) return String(score)
  if (n >= 0 && n <= 1) return n.toFixed(4)
  return n.toFixed(2)
}

export function formatDecimalAmount(
  amount: string | number | null | undefined,
  currency?: string | null
): string {
  if (amount === null || amount === undefined || amount === '') return '–'
  const n = typeof amount === 'number' ? amount : Number(amount)
  const formatted = Number.isNaN(n)
    ? String(amount)
    : new Intl.NumberFormat('en-US', {
        maximumFractionDigits: 4,
        minimumFractionDigits: 0,
      }).format(n)
  return currency ? `${formatted} ${currency}` : formatted
}

/** Reason codes of the sanctions matcher (aml_sanctions/match.py) in plain words. */
const SANCTIONS_REASONS: Record<string, string> = {
  exact_normalized_match: 'Same name',
  fuzzy_match: 'Similar name',
  token_order_invariant: 'Same words in another order',
  alias_match: 'Matched a listed alias',
  primary_name_match: 'Matched the main listed name',
  diacritics_normalized: 'Accents ignored',
  dob_exact_match: 'Same date of birth',
  dob_year_match: 'Same year of birth',
  alias_dob_match: 'Date of birth of the alias',
  alias_quality: 'Alias quality',
  entity_type_filter: 'Entity type',
  token_sort: 'Sorted-words similarity',
  token_set: 'Shared-words similarity',
  jaro_winkler: 'Spelling similarity',
}

export function formatReason(reason: unknown): string {
  if (typeof reason === 'string') {
    const [code, ...value] = reason.split('=')
    const label = SANCTIONS_REASONS[code]
    if (!label) return reason
    return value.length ? `${label}: ${value.join('=')}` : label
  }
  if (reason && typeof reason === 'object') {
    const obj = reason as {
      label?: unknown
      code?: unknown
      detail?: unknown
      rule?: unknown
      message?: unknown
    }
    const head =
      (typeof obj.label === 'string' && obj.label) ||
      (typeof obj.rule === 'string' && obj.rule) ||
      (typeof obj.code === 'string' && obj.code) ||
      (typeof obj.message === 'string' && obj.message)
    if (head) {
      return typeof obj.detail === 'string' && obj.detail
        ? `${head}: ${obj.detail}`
        : head
    }
  }
  try {
    return JSON.stringify(reason)
  } catch {
    return String(reason)
  }
}

const SANCTIONS_LISTS: Record<string, string> = {
  OFAC_SDN: 'OFAC SDN list',
  UN: 'UN Security Council list',
}

/** Who a sanctions alert matched: the list and listed name, and the name that was screened. */
export function sanctionsMatch(
  alert: Pick<MonitoringAlert, 'source' | 'evidence'>
): { listed: string; screened: string | null } | null {
  if (alert.source !== 'sanctions') return null
  const field = (key: string) => {
    const v = alert.evidence?.[key]
    return typeof v === 'string' && v.trim() ? v.trim() : null
  }
  const list = field('list')
  const name = field('listed_name')
  const matched = field('matched_name')
  const entry = field('entry_id')
  const listName = list ? (SANCTIONS_LISTS[list] ?? list) : 'Sanctions list'
  const alias =
    matched && matched !== name
      ? ` (${alert.evidence.is_alias === true ? 'alias' : 'matched name'}: ${matched})`
      : ''
  return {
    listed: `${listName}: ${name ?? 'name not recorded'}${alias}${entry ? ` · entry ${entry}` : ''}`,
    screened: field('screened_name'),
  }
}

export function shortUuid(
  id: string | null | undefined,
  currentUserId?: string | null
): string {
  if (!id) return 'Unassigned'
  const short = id.length > 12 ? `${id.slice(0, 8)}…` : id
  if (currentUserId && id === currentUserId) {
    return `${short} (you)`
  }
  return short
}

export function formatEventLabel(eventType: string): string {
  const labels: Record<string, string> = {
    case_opened: 'Case opened',
    case_assigned: 'Assigned',
    note: 'Note added',
    decision_proposed: 'Decision proposed',
    proposal_returned: 'Proposal returned',
    case_closed: 'Case closed',
  }
  return labels[eventType] ?? eventType.replace(/_/g, ' ')
}

export function triggerFileDownload(
  content: string,
  contentType: string,
  filename: string
) {
  const blob = new Blob([content], { type: contentType })
  const url = URL.createObjectURL(blob)
  try {
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
  } finally {
    // Revoking immediately can cancel the download in WebKit/Firefox before it starts reading.
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}
