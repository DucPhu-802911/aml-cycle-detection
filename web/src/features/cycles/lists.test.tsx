// @vitest-environment jsdom
import { type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Outlet, RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from '@tanstack/react-router'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { parseAccountsSearch, parseCyclesSearch } from '@/lib/list-search'
import { useAppStore } from '@/stores/app-store'
import { Accounts } from '../accounts'
import { Cycles } from '.'
import { CycleDetail } from './detail'

vi.mock('@/components/shared', async (original) => ({
  ...(await original<object>()),
  Page: ({ title, actions, children }: { title: ReactNode; actions?: ReactNode; children: ReactNode }) => (
    <main>{title}{actions}{children}</main>
  ),
}))

beforeAll(() => {
  window.scrollTo = () => undefined
  const proto = window.HTMLElement.prototype as unknown as Record<string, unknown>
  proto.hasPointerCapture ??= () => false
  proto.scrollIntoView ??= () => undefined
})

const cycle = (cycle_id: string) => ({
  cycle_id, path: ['1_A', '2_B'], payment_formats: ['ACH'], pattern_types: [], return_ratio: null, risk_score_pit: 90,
  risk_score_batch: 90, start_ts: '', end_ts: '', duration_h: 1, amount_out: 1, currency_out: 'US Dollar',
  currency_back: 'US Dollar', account_cycles_pit: 1, is_laundering: false,
})

let asked: URL[] = []
let answers: (u: URL) => Promise<unknown>

beforeEach(() => {
  asked = []
  useAppStore.setState({ windowHours: 24 })
  vi.stubGlobal('fetch', (input: string) => {
    const u = new URL(input, 'http://test')
    if (u.pathname.startsWith('/snapshot/')) return Promise.resolve(new Response('', { status: 404 }))
    asked.push(u)
    return answers(u).then((body) => new Response(JSON.stringify(body)))
  })
  answers = (u) => {
    if (u.pathname === '/api/cycles') {
      const hops = u.searchParams.get('hops')
      return Promise.resolve({ total: hops ? 63 : 1385, rows: [cycle(hops ? 'C2-FILTERED' : 'C3-ALL')] })
    }
    if (u.pathname === '/api/cycles/X') return new Promise(() => {})
    return Promise.resolve(u.pathname.endsWith('/facets') ? { payment_formats: [], currencies: [], days: [] } : [])
  }
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

function open(...entries: string[]) {
  const root = createRootRoute({ component: Outlet })
  const app = createRoute({ getParentRoute: () => root, id: '_app', component: Outlet })
  const child = () => app
  const router = createRouter({
    routeTree: root.addChildren([
      app.addChildren([
        createRoute({ getParentRoute: child, path: '/cycles/', validateSearch: parseCyclesSearch, component: Cycles }),
        createRoute({ getParentRoute: child, path: '/cycles/$cycleId', component: () => <CycleDetail cycleId='X' /> }),
        createRoute({ getParentRoute: child, path: '/accounts/', validateSearch: parseAccountsSearch, component: Accounts }),
      ]),
    ]),
    history: createMemoryHistory({ initialEntries: entries }),
  })
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RouterProvider router={router as never} />
    </QueryClientProvider>
  )
  return router
}
const lastCycles = () => Object.fromEntries(asked.filter((u) => u.pathname === '/api/cycles').slice(-1)[0].searchParams)

describe('cycle explorer', () => {
  it('puts a picked filter in the URL and starts again at page 1', async () => {
    const router = open('/cycles?q=C&page=2&window=24')
    await userEvent.click((await screen.findAllByRole('combobox'))[0])
    await userEvent.click(await screen.findByRole('option', { name: '2 hops' }))
    await waitFor(() => expect(router.state.location.search).toEqual({ window: 24, q: 'C', hops: 2 }))
    await screen.findByText(/63 cycles match/)
    expect(lastCycles()).toMatchObject({ hops: '2', q: 'C', page: '1' })
  })

  it('reads filters, sort and page from the URL', async () => {
    open('/cycles?hops=2&min=500&sort=amount_usd&order=asc&page=3&q=C2&window=12&day=nonsense')
    await screen.findByText('63 cycles match · page 3 of 4')
    expect(lastCycles()).toEqual({
      window: '12', hops: '2', min_amount_usd: '500', q: 'C2', page: '3', page_size: '20', sort: 'amount_usd', order: 'asc',
    })
    expect(useAppStore.getState().windowHours).toBe(12)
  })

  it('writes what the user does to the URL, and Back or the back arrow restores it', async () => {
    const router = open('/cycles')
    await screen.findByText(/1,385 cycles match/)
    await userEvent.type(screen.getByPlaceholderText(/account number/), 'C3-0')
    await userEvent.click(screen.getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(router.state.location.search).toEqual({ window: 24, q: 'C3-0', sort: 'start_ts' }))
    await userEvent.click(await screen.findByRole('button', { name: /Next/ }))
    const list = { window: 24, q: 'C3-0', sort: 'start_ts', page: 2 }
    await waitFor(() => expect(router.state.location.search).toEqual(list))

    await act(() => router.navigate({ to: '/cycles/X' } as never))
    act(() => router.history.back())
    await waitFor(() => expect(router.state.location.search).toEqual(list))
    expect((await screen.findByPlaceholderText<HTMLInputElement>(/account number/)).value).toBe('C3-0')

    await act(() => router.navigate({ to: '/cycles/X' } as never))
    await userEvent.click(await screen.findByRole('link', { name: 'Back to cycles' }))
    await waitFor(() => expect(router.state.location.search).toEqual(list))
  })

  it('Reset clears the filters, the sort and the page', async () => {
    const router = open('/cycles?hops=2&min=5&q=C2&sort=start_ts&order=asc&page=2&window=24')
    await userEvent.click(await screen.findByRole('button', { name: /Reset/ }))
    await waitFor(() => expect(router.state.location.search).toEqual({ window: 24 }))
    expect(screen.getByPlaceholderText<HTMLInputElement>(/account number/).value).toBe('')
    expect(lastCycles()).toMatchObject({ sort: 'risk_score_pit', order: 'desc', page: '1' })
  })

  it('never shows the previous rows and total as the answer to a new filter', async () => {
    const router = open('/cycles')
    await screen.findByText(/1,385 cycles match/)
    answers = () => new Promise(() => {}) // the API sleeps
    await act(() => router.navigate({ to: '/cycles', search: { hops: 2, window: 24 } } as never))
    expect(await screen.findByText('Updating the list…')).toBeTruthy()
    expect(screen.queryByText(/cycles match/)).toBeNull()
    expect(await screen.findByText('Waiting for the API server…', {}, { timeout: 4000 })).toBeTruthy()
    expect(screen.queryByText('C3-ALL')).toBeNull()
  })

  it('shows no total when the API fails, and recovers by itself', { timeout: 60_000 }, async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const ok = answers
    answers = () => Promise.reject(new Error('Failed to fetch'))
    open('/cycles?hops=2&window=24')
    await act(() => vi.advanceTimersByTimeAsync(18_000))
    expect(await screen.findByText(/Could not load data/)).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/cycles match/)
    answers = ok
    await act(() => vi.advanceTimersByTimeAsync(11_000))
    expect(await screen.findByText(/63 cycles match/)).toBeTruthy()
  })
})

describe('account lookup', () => {
  const account = (n: number, total_matches?: number) => ({
    account: `1_${n}`, bank_name: 'Saudi Bank', entity_name: `E${n}`, cycles_24h: 1, max_risk: 1, total_matches,
  })
  const page = (u: URL, total?: number) => {
    const from = Number(u.searchParams.get('offset') ?? 0)
    return Array.from({ length: Math.min(20, 25 - from) }, (_, i) => account(from + i, total))
  }

  it('says how many accounts match and loads the rest', async () => {
    answers = (u) => Promise.resolve(u.pathname.endsWith('/search') ? page(u, 25) : [])
    open('/accounts?q=Saudi')
    expect(await screen.findByText('Showing 20 of 25 accounts')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: 'Show 5 more' }))
    expect(await screen.findByText('Showing 25 of 25 accounts')).toBeTruthy()
    expect(screen.getAllByRole('link')).toHaveLength(25)
    expect(screen.queryByRole('button', { name: /more$/ })).toBeNull()
  })

  it('admits the limit of an older API that sends no total', async () => {
    answers = (u) => Promise.resolve(u.pathname.endsWith('/search') ? page(u) : [])
    open('/accounts?q=Saudi')
    expect(await screen.findByText(/Showing the first 20 matches/)).toBeTruthy()
  })

  it('keeps the search in the URL', async () => {
    const router = open('/accounts')
    await userEvent.type(await screen.findByPlaceholderText(/Account, bank/), 'Saudi')
    await waitFor(() => expect(router.state.location.search).toEqual({ q: 'Saudi' }))
  })
})
