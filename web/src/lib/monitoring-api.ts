import { API_URL, buildPath } from '@/lib/api'

/* ---------------- Types matching api/aml_service/cases.py & supabase/schema.sql ---------------- */

export type TenantRole = 'analyst' | 'reviewer' | 'admin'

export type TenantMembership = {
  tenant_id: string
  tenant_name: string
  role: TenantRole
}

export type MeResponse = {
  user_id: string
  memberships: TenantMembership[]
}

export type KeysetCursor = {
  before_created_at: string
  before_id: string
}

export type PagedResponse<T> = {
  items: T[]
  next_cursor: KeysetCursor | null
}

export type AlertSource = 'tx_model' | 'typology' | 'sanctions'
export type AlertSeverity = 'low' | 'medium' | 'high'
export type MonitoringAlertStatus = 'open' | 'in_case' | 'closed'

export type MonitoringAlert = {
  id: string
  tenant_id: string
  source: AlertSource
  dedupe_key: string
  account: string | null
  tx_external_ids: string[]
  score: string | number | null
  severity: AlertSeverity
  reasons: unknown[]
  evidence: Record<string, unknown>
  as_of: string
  status: MonitoringAlertStatus
  created_at: string
}

export type CaseStatus = 'open' | 'under_review' | 'closed'
export type CaseDecision = 'str_filed' | 'no_action'
export type ReviewAction = 'approve' | 'return'

export type MonitoringCase = {
  id: string
  tenant_id: string
  title: string
  status: CaseStatus
  opened_by: string
  assigned_to: string | null
  proposed_decision: CaseDecision | null
  proposed_by: string | null
  proposal_reason: string | null
  decision: CaseDecision | null
  decided_by: string | null
  decision_reason: string | null
  revision: number
  created_at: string
  closed_at: string | null
}

export type CaseTransaction = {
  external_id: string
  ts: string
  from_account: string
  to_account: string
  amount: string | number
  currency: string
  amount_received: string | number | null
  currency_received: string | null
  payment_format: string | null
  counterparty_name: string | null
  counterparty_country: string | null
  received_at: string
}

export type CaseEvent = {
  id: number
  tenant_id: string
  case_id: string
  actor_id: string
  actor_role: TenantRole | string
  event_type: string
  payload: Record<string, unknown>
  created_at: string
}

export type CaseDetailResponse = {
  case: MonitoringCase
  alerts: MonitoringAlert[]
  events: CaseEvent[]
  transactions: CaseTransaction[]
}

export type StrDraftDownload = {
  content: string
  contentType: string
  filename: string
}

export type ListAlertsParams = {
  status?: MonitoringAlertStatus
  limit?: number
  cursor?: KeysetCursor | null
}

export type ListCasesParams = {
  status?: CaseStatus
  limit?: number
  cursor?: KeysetCursor | null
}

/* ---------------- Errors ---------------- */

export class MonitoringApiError extends Error {
  readonly status: number
  readonly detail: string

  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'MonitoringApiError'
    this.status = status
    this.detail = detail
  }

  get isUnauthorized(): boolean {
    return this.status === 401
  }

  get isForbidden(): boolean {
    return this.status === 403
  }

  get isConflict(): boolean {
    return this.status === 409
  }

  get isValidation(): boolean {
    return this.status === 422
  }
}

export function isMonitoringApiError(err: unknown): err is MonitoringApiError {
  return err instanceof MonitoringApiError
}

/** TanStack Query retry policy: never retry answers that will not change (401/403/404/409/422). */
export function shouldRetryMonitoringQuery(
  failureCount: number,
  error: unknown
): boolean {
  if (
    isMonitoringApiError(error) &&
    [401, 403, 404, 409, 422].includes(error.status)
  ) {
    return false
  }
  return failureCount < 2
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (!body || typeof body !== 'object') return fallback
  const detail = (body as { detail?: unknown }).detail
  if (typeof detail === 'string' && detail.trim()) {
    return detail.trim()
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const parts = detail
      .map((item) => {
        if (typeof item === 'string') return item
        if (item && typeof item === 'object') {
          const obj = item as { loc?: unknown; msg?: unknown }
          const loc = Array.isArray(obj.loc)
            ? obj.loc.filter((p) => p !== 'body').join('.')
            : ''
          const msg = typeof obj.msg === 'string' ? obj.msg : ''
          if (loc && msg) return `${loc}: ${msg}`
          if (msg) return msg
        }
        return ''
      })
      .filter(Boolean)
    if (parts.length > 0) return parts.join('; ')
  }
  return fallback
}

async function parseErrorResponse(resp: Response): Promise<MonitoringApiError> {
  const fallback = `${resp.status} ${resp.statusText}`.trim()
  try {
    const text = await resp.text()
    if (!text) return new MonitoringApiError(resp.status, fallback)
    try {
      const parsed: unknown = JSON.parse(text)
      return new MonitoringApiError(
        resp.status,
        extractErrorDetail(parsed, fallback)
      )
    } catch {
      return new MonitoringApiError(resp.status, text.trim() || fallback)
    }
  } catch {
    return new MonitoringApiError(resp.status, fallback)
  }
}

/* ---------------- Client factory ---------------- */

export type MonitoringClientOptions = {
  getAccessToken: () => string | null | Promise<string | null>
  baseUrl?: string
  fetchFn?: typeof fetch
}

export function createMonitoringClient(options: MonitoringClientOptions) {
  const baseUrl = (options.baseUrl ?? API_URL).replace(/\/$/, '')
  const fetchFn = options.fetchFn ?? fetch

  async function request(
    path: string,
    init: RequestInit = {}
  ): Promise<Response> {
    const token = await options.getAccessToken()
    if (!token) {
      throw new MonitoringApiError(
        401,
        'Sign in first (Authorization: Bearer <access token>).'
      )
    }
    const headers = new Headers(init.headers)
    headers.set('Authorization', `Bearer ${token}`)
    if (init.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json')
    }
    const resp = await fetchFn(`${baseUrl}${path}`, {
      ...init,
      headers,
    })
    if (!resp.ok) {
      throw await parseErrorResponse(resp)
    }
    return resp
  }

  async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
    const resp = await request(path, init)
    return (await resp.json()) as T
  }

  function cursorParams(cursor?: KeysetCursor | null) {
    if (!cursor) return {}
    return {
      before_created_at: cursor.before_created_at,
      before_id: cursor.before_id,
    }
  }

  return {
    getMe(): Promise<MeResponse> {
      return requestJson<MeResponse>('/api/v1/me')
    },

    listAlerts(
      tenantId: string,
      params: ListAlertsParams = {}
    ): Promise<PagedResponse<MonitoringAlert>> {
      const path = buildPath(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/alerts`,
        {
          status: params.status,
          limit: params.limit,
          ...cursorParams(params.cursor),
        }
      )
      return requestJson<PagedResponse<MonitoringAlert>>(path)
    },

    listCases(
      tenantId: string,
      params: ListCasesParams = {}
    ): Promise<PagedResponse<MonitoringCase>> {
      const path = buildPath(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases`,
        {
          status: params.status,
          limit: params.limit,
          ...cursorParams(params.cursor),
        }
      )
      return requestJson<PagedResponse<MonitoringCase>>(path)
    },

    openCase(
      tenantId: string,
      body: { alert_ids: string[]; title: string }
    ): Promise<{ case_id: string }> {
      return requestJson<{ case_id: string }>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        }
      )
    },

    getCase(tenantId: string, caseId: string): Promise<CaseDetailResponse> {
      return requestJson<CaseDetailResponse>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}`
      )
    },

    assignCase(
      tenantId: string,
      caseId: string,
      body: { assignee: string; expected_revision: number }
    ): Promise<{ revision: number }> {
      return requestJson<{ revision: number }>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}/assign`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        }
      )
    },

    addCaseNote(
      tenantId: string,
      caseId: string,
      body: { note: string; expected_revision: number }
    ): Promise<{ revision: number }> {
      return requestJson<{ revision: number }>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}/notes`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        }
      )
    },

    proposeCaseDecision(
      tenantId: string,
      caseId: string,
      body: {
        decision: CaseDecision
        reason: string
        expected_revision: number
      }
    ): Promise<{ revision: number }> {
      return requestJson<{ revision: number }>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}/propose`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        }
      )
    },

    reviewCase(
      tenantId: string,
      caseId: string,
      body: { action: ReviewAction; reason: string; expected_revision: number }
    ): Promise<{ revision: number }> {
      return requestJson<{ revision: number }>(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}/review`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        }
      )
    },

    async downloadStrDraft(
      tenantId: string,
      caseId: string,
      format: 'json' | 'md'
    ): Promise<StrDraftDownload> {
      const path = buildPath(
        `/api/v1/tenants/${encodeURIComponent(tenantId)}/cases/${encodeURIComponent(caseId)}/str-draft`,
        format === 'md' ? { format: 'md' } : undefined
      )
      const resp = await request(path)
      if (format === 'md') {
        return {
          content: await resp.text(),
          contentType: 'text/markdown; charset=utf-8',
          filename: `str-draft-${caseId}.md`,
        }
      }
      const data: unknown = await resp.json()
      return {
        content: `${JSON.stringify(data, null, 2)}\n`,
        contentType: 'application/json; charset=utf-8',
        filename: `str-draft-${caseId}.json`,
      }
    },
  }
}

export type MonitoringClient = ReturnType<typeof createMonitoringClient>

/* ---------------- Optimistic concurrency helper (409 reload path) ---------------- */

export type CaseMutationResult<T> =
  | { ok: true; data: T }
  | { ok: false; conflict: boolean; error: Error; message: string }

/**
 * Runs a revision-checked case mutation. On HTTP 409 Conflict, reloads the case
 * so the caller gets the latest revision and surfaces a clear conflict notice.
 */
export async function executeCaseMutation<T>(params: {
  mutate: () => Promise<T>
  reloadCase: () => Promise<unknown>
  onConflict?: (error: MonitoringApiError) => void
  onError?: (error: Error) => void
}): Promise<CaseMutationResult<T>> {
  try {
    const data = await params.mutate()
    return { ok: true, data }
  } catch (err) {
    if (isMonitoringApiError(err) && err.isConflict) {
      await params.reloadCase()
      params.onConflict?.(err)
      return {
        ok: false,
        conflict: true,
        error: err,
        message: err.detail,
      }
    }
    const error =
      err instanceof Error ? err : new Error(String(err ?? 'Request failed'))
    params.onError?.(error)
    return {
      ok: false,
      conflict: false,
      error,
      message: isMonitoringApiError(error) ? error.detail : error.message,
    }
  }
}
