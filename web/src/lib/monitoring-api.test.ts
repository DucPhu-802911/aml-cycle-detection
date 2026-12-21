import { describe, expect, it, vi } from 'vitest'
import {
  MonitoringApiError,
  createMonitoringClient,
  executeCaseMutation,
  shouldRetryMonitoringQuery,
} from './monitoring-api'
import { isSupabaseConfigured } from './supabase'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('isSupabaseConfigured', () => {
  it('returns false when URL or anon key is missing or whitespace', () => {
    expect(isSupabaseConfigured(undefined, undefined)).toBe(false)
    expect(isSupabaseConfigured('', 'anon')).toBe(false)
    expect(isSupabaseConfigured('https://x.supabase.co', '   ')).toBe(false)
    expect(isSupabaseConfigured('https://x.supabase.co', 'anon-key')).toBe(true)
  })
})

describe('createMonitoringClient', () => {
  const tenantId = '11111111-1111-1111-1111-111111111111'
  const caseId = '22222222-2222-2222-2222-222222222222'

  it('attaches Authorization: Bearer <token> to requests', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      jsonResponse({
        user_id: '33333333-3333-3333-3333-333333333333',
        memberships: [
          { tenant_id: tenantId, tenant_name: 'neoviet', role: 'analyst' },
        ],
      })
    )
    const client = createMonitoringClient({
      getAccessToken: () => 'jwt-secret-token',
      baseUrl: 'https://api.example.test',
      fetchFn: fetchMock,
    })

    const me = await client.getMe()
    expect(me.memberships).toHaveLength(1)
    expect(fetchMock).toHaveBeenCalledTimes(1)

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('https://api.example.test/api/v1/me')
    const headers = new Headers(init?.headers)
    expect(headers.get('Authorization')).toBe('Bearer jwt-secret-token')
  })

  it('rejects with 401 without calling fetch when token is missing', async () => {
    const fetchMock = vi.fn<typeof fetch>()
    const client = createMonitoringClient({
      getAccessToken: () => null,
      baseUrl: 'https://api.example.test',
      fetchFn: fetchMock,
    })

    await expect(client.getMe()).rejects.toMatchObject({
      name: 'MonitoringApiError',
      status: 401,
    })
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('handles keyset cursors for alerts (omits on page 1, sends both params on next page)', async () => {
    const nextCursor = {
      before_created_at: '2026-12-21T10:00:00+00:00',
      before_id: '44444444-4444-4444-4444-444444444444',
    }
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse({
          items: [{ id: nextCursor.before_id, status: 'open' }],
          next_cursor: nextCursor,
        })
      )
      .mockResolvedValueOnce(
        jsonResponse({
          items: [{ id: '55555555-5555-5555-5555-555555555555', status: 'open' }],
          next_cursor: null,
        })
      )

    const client = createMonitoringClient({
      getAccessToken: () => 'tok',
      baseUrl: '',
      fetchFn: fetchMock,
    })

    const page1 = await client.listAlerts(tenantId, {
      status: 'open',
      limit: 50,
    })
    expect(page1.next_cursor).toEqual(nextCursor)
    const firstUrl = String(fetchMock.mock.calls[0][0])
    expect(firstUrl).toBe(`/api/v1/tenants/${tenantId}/alerts?status=open&limit=50`)
    expect(firstUrl).not.toContain('before_created_at')
    expect(firstUrl).not.toContain('before_id')

    const page2 = await client.listAlerts(tenantId, {
      status: 'open',
      limit: 50,
      cursor: page1.next_cursor,
    })
    expect(page2.next_cursor).toBeNull()
    const secondUrl = new URL(
      String(fetchMock.mock.calls[1][0]),
      'https://example.invalid'
    )
    expect(secondUrl.pathname).toBe(`/api/v1/tenants/${tenantId}/alerts`)
    expect(secondUrl.searchParams.get('status')).toBe('open')
    expect(secondUrl.searchParams.get('limit')).toBe('50')
    expect(secondUrl.searchParams.get('before_created_at')).toBe(
      nextCursor.before_created_at
    )
    expect(secondUrl.searchParams.get('before_id')).toBe(nextCursor.before_id)
  })

  it('handles keyset cursors and status filter for cases', async () => {
    const cursor = {
      before_created_at: '2026-12-21T09:00:00+00:00',
      before_id: '66666666-6666-6666-6666-666666666666',
    }
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      jsonResponse({ items: [], next_cursor: null })
    )
    const client = createMonitoringClient({
      getAccessToken: () => 'tok-cases',
      baseUrl: '',
      fetchFn: fetchMock,
    })

    await client.listCases(tenantId, {
      status: 'under_review',
      limit: 25,
      cursor,
    })
    const url = new URL(
      String(fetchMock.mock.calls[0][0]),
      'https://example.invalid'
    )
    expect(url.pathname).toBe(`/api/v1/tenants/${tenantId}/cases`)
    expect(url.searchParams.get('status')).toBe('under_review')
    expect(url.searchParams.get('limit')).toBe('25')
    expect(url.searchParams.get('before_created_at')).toBe(
      cursor.before_created_at
    )
    expect(url.searchParams.get('before_id')).toBe(cursor.before_id)
  })

  it('passes expected_revision on case mutations and parses 403/409/422 error detail', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse(
          { detail: 'the reviewer must differ from the analyst who proposed the decision' },
          403
        )
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            detail: [
              {
                loc: ['body', 'reason'],
                msg: 'String should have at least 10 characters',
              },
            ],
          },
          422
        )
      )

    const client = createMonitoringClient({
      getAccessToken: () => 'tok-rev',
      baseUrl: '',
      fetchFn: fetchMock,
    })

    await expect(
      client.reviewCase(tenantId, caseId, {
        action: 'approve',
        reason: 'Self approval attempt',
        expected_revision: 3,
      })
    ).rejects.toMatchObject({
      status: 403,
      detail: 'the reviewer must differ from the analyst who proposed the decision',
    })

    const [, init] = fetchMock.mock.calls[0]
    expect(JSON.parse(String(init?.body))).toEqual({
      action: 'approve',
      reason: 'Self approval attempt',
      expected_revision: 3,
    })

    await expect(
      client.proposeCaseDecision(tenantId, caseId, {
        decision: 'str_filed',
        reason: 'too short',
        expected_revision: 3,
      })
    ).rejects.toMatchObject({
      status: 422,
      detail: 'reason: String should have at least 10 characters',
    })
  })

  it('downloads JSON and Markdown STR drafts with Bearer auth', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse({ notice: 'DRAFT', reporting_tenant: 'neoviet' })
      )
      .mockResolvedValueOnce(
        new Response('# STR draft: Case\n', {
          status: 200,
          headers: { 'Content-Type': 'text/markdown; charset=utf-8' },
        })
      )

    const client = createMonitoringClient({
      getAccessToken: () => 'tok-str',
      baseUrl: '',
      fetchFn: fetchMock,
    })

    const jsonDraft = await client.downloadStrDraft(tenantId, caseId, 'json')
    expect(jsonDraft.filename).toBe(`str-draft-${caseId}.json`)
    expect(jsonDraft.content).toContain('"reporting_tenant": "neoviet"')
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      `/api/v1/tenants/${tenantId}/cases/${caseId}/str-draft`
    )
    expect(
      new Headers(fetchMock.mock.calls[0][1]?.headers).get('Authorization')
    ).toBe('Bearer tok-str')

    const mdDraft = await client.downloadStrDraft(tenantId, caseId, 'md')
    expect(mdDraft.filename).toBe(`str-draft-${caseId}.md`)
    expect(mdDraft.content).toContain('# STR draft')
    expect(String(fetchMock.mock.calls[1][0])).toBe(
      `/api/v1/tenants/${tenantId}/cases/${caseId}/str-draft?format=md`
    )
  })
})

describe('executeCaseMutation (409 reload path)', () => {
  it('reloads the case and triggers onConflict on HTTP 409', async () => {
    const reloadCase = vi.fn().mockResolvedValue(undefined)
    const onConflict = vi.fn()
    const onError = vi.fn()

    const conflictErr = new MonitoringApiError(
      409,
      'case revision is 4 (expected 3)'
    )
    const result = await executeCaseMutation({
      mutate: async () => {
        throw conflictErr
      },
      reloadCase,
      onConflict,
      onError,
    })

    expect(result).toMatchObject({
      ok: false,
      conflict: true,
      message: 'case revision is 4 (expected 3)',
    })
    expect(reloadCase).toHaveBeenCalledTimes(1)
    expect(onConflict).toHaveBeenCalledWith(conflictErr)
    expect(onError).not.toHaveBeenCalled()
  })

  it('does not reload the case on 403 or 422 errors', async () => {
    const reloadCase = vi.fn().mockResolvedValue(undefined)
    const onConflict = vi.fn()
    const onError = vi.fn()

    const forbiddenErr = new MonitoringApiError(
      403,
      'Actor is not a reviewer/admin of this tenant'
    )
    const result = await executeCaseMutation({
      mutate: async () => {
        throw forbiddenErr
      },
      reloadCase,
      onConflict,
      onError,
    })

    expect(result).toMatchObject({
      ok: false,
      conflict: false,
      message: 'Actor is not a reviewer/admin of this tenant',
    })
    expect(reloadCase).not.toHaveBeenCalled()
    expect(onConflict).not.toHaveBeenCalled()
    expect(onError).toHaveBeenCalledWith(forbiddenErr)
  })

  it('returns ok: true with data when the mutation succeeds', async () => {
    const reloadCase = vi.fn().mockResolvedValue(undefined)
    const result = await executeCaseMutation({
      mutate: async () => ({ revision: 5 }),
      reloadCase,
    })

    expect(result).toEqual({ ok: true, data: { revision: 5 } })
    expect(reloadCase).not.toHaveBeenCalled()
  })
})

describe('shouldRetryMonitoringQuery', () => {
  it('never retries answers that will not change', () => {
    for (const status of [401, 403, 404, 409, 422]) {
      expect(shouldRetryMonitoringQuery(0, new MonitoringApiError(status, 'x'))).toBe(false)
    }
    expect(shouldRetryMonitoringQuery(0, new MonitoringApiError(503, 'x'))).toBe(true)
    expect(shouldRetryMonitoringQuery(2, new Error('network'))).toBe(false)
  })
})
