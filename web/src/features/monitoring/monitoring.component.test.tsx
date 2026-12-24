// @vitest-environment jsdom
import { type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from '@tanstack/react-router'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from 'vitest'
import {
  type CaseDetailResponse,
  type MeResponse,
  type MonitoringCase,
  type TenantRole,
  MonitoringApiError,
} from '@/lib/monitoring-api'
import { MonitoringCaseDetail } from './case-detail'
import { MonitoringShell } from './components/monitoring-shell'
import { MonitoringProvider } from './context'
import { TENANT_STORAGE_KEY, USER_STORAGE_KEY } from './session-cache'

/* ---------------- Mocks: Supabase auth, the monitoring API client, page chrome, toasts ---------------- */

type FakeSession = { access_token: string; user: { id: string; email: string } }
type AuthListener = (event: string, session: FakeSession | null) => void

const auth = vi.hoisted(() => ({
  session: null as FakeSession | null,
  listener: null as AuthListener | null,
  signOutResult: { error: null } as { error: unknown },
  signOut: vi.fn(),
  signInWithPassword: vi.fn(),
}))

vi.mock('@/lib/supabase', () => {
  // One client for the whole app, like the real module: a new object per render would re-run the
  // provider's auth effect and mask what sign-out itself clears.
  const client = {
    auth: {
      getSession: () => Promise.resolve({ data: { session: auth.session } }),
      onAuthStateChange: (cb: AuthListener) => {
        auth.listener = cb
        return { data: { subscription: { unsubscribe: () => undefined } } }
      },
      signOut: auth.signOut,
      signInWithPassword: auth.signInWithPassword,
    },
  }
  return {
    isMonitoringAuthConfigured: true,
    isSupabaseConfigured: () => true,
    getSupabaseClient: () => client,
  }
})

const api = vi.hoisted(() => ({
  getMe: vi.fn(),
  getCase: vi.fn(),
  reviewCase: vi.fn(),
  addCaseNote: vi.fn(),
  assignCase: vi.fn(),
  proposeCaseDecision: vi.fn(),
  downloadStrDraft: vi.fn(),
}))

vi.mock('@/lib/monitoring-api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/monitoring-api')>()),
  createMonitoringClient: () => api,
}))

// The real page chrome (header, search, server status, theme switch) needs app-wide providers and
// calls the research API; the monitoring logic under test does not depend on it.
vi.mock('@/components/shared', () => ({
  Page: ({ title, children }: { title: ReactNode; children: ReactNode }) => (
    <main>
      <h1>{title}</h1>
      {children}
    </main>
  ),
  Loading: ({ label }: { label?: string }) => <p>{label ?? 'Loading…'}</p>,
}))

const toasts = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}))
vi.mock('sonner', () => ({ toast: toasts }))

/* ---------------- Fixtures ---------------- */

const ANALYST_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const REVIEWER_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
const TENANT_ONE = '11111111-1111-4111-8111-111111111111'
const TENANT_TWO = '22222222-2222-4222-8222-222222222222'
const CASE_ID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'

function sessionFor(userId: string): FakeSession {
  return {
    access_token: 'test-placeholder',
    user: { id: userId, email: 'user@example.test' },
  }
}

function meFor(userId: string, role: TenantRole): MeResponse {
  return {
    user_id: userId,
    memberships: [
      { tenant_id: TENANT_ONE, tenant_name: 'Tenant One', role },
      { tenant_id: TENANT_TWO, tenant_name: 'Tenant Two', role },
    ],
  }
}

function caseDetail(
  overrides: Partial<MonitoringCase> = {}
): CaseDetailResponse {
  return {
    case: {
      id: CASE_ID,
      tenant_id: TENANT_ONE,
      title: 'Round-trip transfers',
      status: 'under_review',
      opened_by: ANALYST_ID,
      assigned_to: ANALYST_ID,
      proposed_decision: 'str_filed',
      proposed_by: ANALYST_ID,
      proposal_reason: 'Funds cycle back to the origin within a day.',
      decision: null,
      decided_by: null,
      decision_reason: null,
      revision: 3,
      created_at: '2026-12-01T00:00:00Z',
      closed_at: null,
      ...overrides,
    },
    alerts: [],
    events: [],
    transactions: [],
  }
}

/* ---------------- Harness: a minimal router around the real provider, shell and pages ---------------- */

function CaseListStub() {
  return (
    <MonitoringShell title='Cases'>
      <p>Case list page</p>
    </MonitoringShell>
  )
}

function renderMonitoring(initialPath: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  })
  const rootRoute = createRootRoute({
    component: () => (
      <MonitoringProvider>
        <Outlet />
      </MonitoringProvider>
    ),
  })
  const casesRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/monitoring/cases',
    component: CaseListStub,
  })
  const caseRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/monitoring/cases/$caseId',
    component: function CaseRoute() {
      const { caseId } = caseRoute.useParams()
      return <MonitoringCaseDetail caseId={caseId} />
    },
  })
  const router = createRouter({
    routeTree: rootRoute.addChildren([casesRoute, caseRoute]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  )
  return { queryClient, router, user: userEvent.setup() }
}

function cachedMonitoringData(queryClient: QueryClient) {
  return queryClient
    .getQueryCache()
    .findAll({ queryKey: ['monitoring'] })
    .filter((q) => q.state.data !== undefined)
    .map((q) => q.queryKey)
}

beforeAll(() => {
  // Radix Select relies on pointer capture, scrollIntoView and ResizeObserver, which jsdom lacks.
  const proto = window.HTMLElement.prototype as unknown as Record<
    string,
    unknown
  >
  proto.hasPointerCapture ??= () => false
  proto.setPointerCapture ??= () => undefined
  proto.releasePointerCapture ??= () => undefined
  proto.scrollIntoView ??= () => undefined
  window.scrollTo = () => undefined // the router restores scroll on navigation
  const g = globalThis as unknown as Record<string, unknown>
  g.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
})

beforeEach(() => {
  window.localStorage.clear()
  auth.session = null
  auth.listener = null
  auth.signOutResult = { error: null }
  auth.signOut.mockImplementation(() => Promise.resolve(auth.signOutResult))
  for (const fn of [...Object.values(api), ...Object.values(toasts)])
    fn.mockReset()
})

afterEach(() => {
  cleanup()
})

function signInAs(userId: string, role: TenantRole) {
  auth.session = sessionFor(userId)
  api.getMe.mockResolvedValue(meFor(userId, role))
}

/* ---------------- (a) Four-eyes rule ---------------- */

describe('case detail four-eyes rule', () => {
  it('disables approve and return for the reviewer who proposed the decision, with the reason', async () => {
    signInAs(REVIEWER_ID, 'reviewer')
    api.getCase.mockResolvedValue(caseDetail({ proposed_by: REVIEWER_ID }))
    renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    expect(await screen.findByText('Four-eyes reviewer decision')).toBeTruthy()
    expect(screen.getByText('Four-eyes rule enforced')).toBeTruthy()
    expect(
      screen.getByText(
        'Four-eyes rule: you proposed this decision, so a different reviewer must approve it.'
      )
    ).toBeTruthy()

    const approve = screen.getByRole('button', { name: /Approve & close/ })
    const giveBack = screen.getByRole('button', { name: /Return to analyst/ })
    expect(approve).toHaveProperty('disabled', true)
    expect(giveBack).toHaveProperty('disabled', true)
    expect(approve.getAttribute('title')).toMatch(
      /different reviewer must approve/
    )
    expect(giveBack.getAttribute('title')).toMatch(
      /different reviewer must review/
    )
    expect(screen.getByLabelText(/Review reason/)).toHaveProperty(
      'disabled',
      true
    )
  })

  it('hides the review panel from analysts', async () => {
    signInAs(ANALYST_ID, 'analyst')
    api.getCase.mockResolvedValue(caseDetail())
    renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    expect(await screen.findByText('Round-trip transfers')).toBeTruthy()
    expect(screen.queryByText('Four-eyes reviewer decision')).toBeNull()
    expect(screen.queryByRole('button', { name: /Approve & close/ })).toBeNull()
    expect(
      screen.queryByRole('button', { name: /Return to analyst/ })
    ).toBeNull()
  })

  it('enables review for a different reviewer and sends the expected revision', async () => {
    signInAs(REVIEWER_ID, 'reviewer')
    api.getCase.mockResolvedValue(caseDetail())
    api.reviewCase.mockResolvedValue(
      caseDetail({ status: 'closed', revision: 4 }).case
    )
    const { user } = renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    const approve = await screen.findByRole('button', {
      name: /Approve & close/,
    })
    expect(screen.queryByText('Four-eyes rule enforced')).toBeNull()
    expect(approve).toHaveProperty('disabled', false)
    expect(
      screen.getByRole('button', { name: /Return to analyst/ })
    ).toHaveProperty('disabled', false)

    await user.type(
      screen.getByLabelText(/Review reason/),
      'Evidence is conclusive.'
    )
    await user.click(approve)

    await waitFor(() => expect(api.reviewCase).toHaveBeenCalledTimes(1))
    expect(api.reviewCase).toHaveBeenCalledWith(TENANT_ONE, CASE_ID, {
      action: 'approve',
      reason: 'Evidence is conclusive.',
      expected_revision: 3,
    })
  })
})

/* ---------------- (b) 409 conflict path ---------------- */

describe('case detail 409 conflict', () => {
  it('reloads the case, shows the conflict banner and keeps the typed input', async () => {
    signInAs(REVIEWER_ID, 'reviewer')
    api.getCase
      .mockResolvedValueOnce(caseDetail({ revision: 3 }))
      .mockResolvedValue(caseDetail({ revision: 4 }))
    api.reviewCase
      .mockRejectedValueOnce(
        new MonitoringApiError(409, 'expected revision 3, case is at 4')
      )
      .mockResolvedValueOnce(caseDetail({ status: 'closed', revision: 5 }).case)
    const { user } = renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    const reason = await screen.findByLabelText(/Review reason/)
    await user.type(reason, 'Typed before the conflict.')
    await user.click(screen.getByRole('button', { name: /Approve & close/ }))

    expect(
      await screen.findByText('Case changed — reloaded to latest revision')
    ).toBeTruthy()
    expect(screen.getByText(/expected revision 3, case is at 4/)).toBeTruthy()
    expect(api.getCase).toHaveBeenCalledTimes(2)
    expect(await screen.findByText('rev 4')).toBeTruthy()
    expect(toasts.warning).toHaveBeenCalled()
    expect(toasts.success).not.toHaveBeenCalled()
    // The reviewer's text survives the reload.
    expect(screen.getByLabelText(/Review reason/)).toHaveProperty(
      'value',
      'Typed before the conflict.'
    )

    // Resubmitting now sends the reloaded revision.
    await user.click(screen.getByRole('button', { name: /Approve & close/ }))
    await waitFor(() => expect(api.reviewCase).toHaveBeenCalledTimes(2))
    expect(api.reviewCase).toHaveBeenLastCalledWith(TENANT_ONE, CASE_ID, {
      action: 'approve',
      reason: 'Typed before the conflict.',
      expected_revision: 4,
    })
  })

  it('keeps an unsent note after a 409 on add note', async () => {
    signInAs(ANALYST_ID, 'analyst')
    api.getCase.mockResolvedValue(
      caseDetail({ status: 'open', proposed_by: null })
    )
    api.addCaseNote.mockRejectedValueOnce(
      new MonitoringApiError(409, 'stale revision')
    )
    const { user } = renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    const note = await screen.findByLabelText('Note')
    await user.type(note, 'Called the customer.')
    await user.click(screen.getByRole('button', { name: /Add note/ }))

    expect(
      await screen.findByText('Case changed — reloaded to latest revision')
    ).toBeTruthy()
    expect(api.getCase).toHaveBeenCalledTimes(2)
    expect(screen.getByLabelText('Note')).toHaveProperty(
      'value',
      'Called the customer.'
    )
  })
})

/* ---------------- (c) Tenant switching from a case page ---------------- */

describe('tenant switching on a case page', () => {
  it('navigates to the case list before switching and drops the old tenant data', async () => {
    signInAs(ANALYST_ID, 'analyst')
    api.getCase.mockResolvedValue(
      caseDetail({ status: 'open', proposed_by: null })
    )
    const { queryClient, router, user } = renderMonitoring(
      `/monitoring/cases/${CASE_ID}`
    )

    expect(await screen.findByText('Round-trip transfers')).toBeTruthy()
    expect(api.getCase).toHaveBeenCalledWith(TENANT_ONE, CASE_ID)
    queryClient.setQueryData(['monitoring', 'cases', TENANT_ONE], {
      items: [],
      next_cursor: null,
    })
    queryClient.setQueryData(['monitoring', 'alerts', TENANT_ONE], {
      items: [],
      next_cursor: null,
    })

    await user.click(screen.getByRole('combobox', { name: 'Select tenant' }))
    await user.click(await screen.findByRole('option', { name: /Tenant Two/ }))

    expect(await screen.findByText('Case list page')).toBeTruthy()
    expect(router.state.location.pathname).toBe('/monitoring/cases')
    expect(window.localStorage.getItem(TENANT_STORAGE_KEY)).toBe(TENANT_TWO)
    // The old case id was never requested under the new tenant.
    for (const [tenantId] of api.getCase.mock.calls)
      expect(tenantId).toBe(TENANT_ONE)
    // Tenant-scoped data of the previous tenant is gone; the user's `me` stays.
    expect(cachedMonitoringData(queryClient)).toEqual([
      ['monitoring', 'me', ANALYST_ID],
    ])
    expect(
      screen.getByRole('combobox', { name: 'Select tenant' }).textContent
    ).toMatch(/Tenant Two/)
  })
})

/* ---------------- Demo accounts ---------------- */

describe('demo sign-in', () => {
  afterEach(() => vi.unstubAllEnvs())

  it('signs in as the chosen demo user', async () => {
    vi.stubEnv('VITE_AML_DEMO_PASSWORD', 'demo-pass')
    auth.signInWithPassword.mockResolvedValue({ error: null })
    const { user } = renderMonitoring(`/monitoring/cases/${CASE_ID}`)
    await user.click(
      await screen.findByRole('button', { name: 'Demo reviewer' })
    )
    expect(auth.signInWithPassword).toHaveBeenCalledWith({
      email: 'demo.reviewer@aml-cycle.example',
      password: 'demo-pass',
    })
  })

  it('offers no demo when the build has no demo password', async () => {
    vi.stubEnv('VITE_AML_DEMO_PASSWORD', '')
    renderMonitoring(`/monitoring/cases/${CASE_ID}`)
    expect(await screen.findByText('Sign in to Monitoring')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^Demo/ })).toBeNull()
  })
})

/* ---------------- (d) Sign-out and session end ---------------- */

describe('sign-out', () => {
  it('clears cached monitoring data and the stored tenant', async () => {
    signInAs(ANALYST_ID, 'analyst')
    window.localStorage.setItem(TENANT_STORAGE_KEY, TENANT_ONE)
    api.getCase.mockResolvedValue(
      caseDetail({ status: 'open', proposed_by: null })
    )
    const { queryClient, user } = renderMonitoring(
      `/monitoring/cases/${CASE_ID}`
    )

    expect(await screen.findByText('Round-trip transfers')).toBeTruthy()
    expect(cachedMonitoringData(queryClient).length).toBeGreaterThan(0)

    auth.session = null
    await user.click(screen.getByRole('button', { name: /Sign out/ }))

    expect(await screen.findByText('Sign in to Monitoring')).toBeTruthy()
    // Only this browser: the demo accounts are shared.
    expect(auth.signOut).toHaveBeenCalledExactlyOnceWith({ scope: 'local' })
    expect(cachedMonitoringData(queryClient)).toEqual([])
    expect(window.localStorage.getItem(TENANT_STORAGE_KEY)).toBeNull()
    expect(window.localStorage.getItem(USER_STORAGE_KEY)).toBeNull()
    expect(screen.queryByText('Round-trip transfers')).toBeNull()
    expect(toasts.warning).not.toHaveBeenCalled()
  })

  it('still clears locally and warns when the server sign-out fails', async () => {
    signInAs(ANALYST_ID, 'analyst')
    auth.signOutResult = { error: { message: 'network unreachable' } }
    api.getCase.mockResolvedValue(
      caseDetail({ status: 'open', proposed_by: null })
    )
    const { queryClient, user } = renderMonitoring(
      `/monitoring/cases/${CASE_ID}`
    )

    expect(await screen.findByText('Round-trip transfers')).toBeTruthy()
    auth.session = null
    await user.click(screen.getByRole('button', { name: /Sign out/ }))

    expect(await screen.findByText('Sign in to Monitoring')).toBeTruthy()
    expect(cachedMonitoringData(queryClient)).toEqual([])
    expect(toasts.warning).toHaveBeenCalledWith(
      expect.stringMatching(/network unreachable/)
    )
  })

  it('clears cached data when the session ends elsewhere (expiry or another tab)', async () => {
    signInAs(ANALYST_ID, 'analyst')
    api.getCase.mockResolvedValue(
      caseDetail({ status: 'open', proposed_by: null })
    )
    const { queryClient } = renderMonitoring(`/monitoring/cases/${CASE_ID}`)

    expect(await screen.findByText('Round-trip transfers')).toBeTruthy()
    auth.session = null
    act(() => auth.listener?.('SIGNED_OUT', null))

    expect(await screen.findByText('Sign in to Monitoring')).toBeTruthy()
    expect(cachedMonitoringData(queryClient)).toEqual([])
    expect(window.localStorage.getItem(USER_STORAGE_KEY)).toBeNull()
  })
})
