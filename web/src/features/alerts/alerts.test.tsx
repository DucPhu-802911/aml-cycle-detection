// @vitest-environment jsdom
import { type ReactNode } from 'react'
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it } from 'vitest'
import { type Alerts } from '@/lib/api'
import { useAppStore } from '@/stores/app-store'
import { Body } from '.'

beforeAll(() => {
  // recharts needs it; jsdom has none
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
})
afterEach(() => {
  cleanup()
  useAppStore.getState().resetAlerts()
})

async function renderInRouter(ui: ReactNode) {
  const router = createRouter({
    routeTree: createRootRoute({ component: () => ui }),
    history: createMemoryHistory(),
  })
  await router.load()
  render(<RouterProvider router={router as never} />)
}

const row = (cycle_id: string, risk_score_pit: number, risk_score_batch: number) => ({
  cycle_id, risk_score_pit, risk_score_batch, origin: '1_A', amount_out: 10, currency_out: 'US Dollar', duration_h: 1,
  start_ts: '2022-09-04 12:53', end_ts: '2022-09-04 12:53',
})
const data = {
  total: 4,
  limit: 2,
  rows: [row('P1', 90, 50), row('P2', 80, 40), row('B1', 10, 95)],
  precision_curve: [{ k: 200, precision_at_k: 0.8, precision_at_k_pit: 0.9, base: 0.2 }],
  bands: [],
  scoring: [],
} as unknown as Alerts

const cases = () => screen.queryAllByRole('link').map((a) => a.textContent).filter((t) => /^[PB]\d$/.test(t ?? ''))

describe('alert queue', () => {
  it('shows the top cases of the selected score, not a re-ranking of the other one', async () => {
    await renderInRouter(<Body d={data} />)
    expect(cases()).toEqual(['P1', 'P2'])
    await userEvent.click(screen.getByRole('button', { name: /whole-period batch/i }))
    expect(cases()).toEqual(['B1', 'P1'])
  })
  it('goes back to all cases when the decisions are reset', async () => {
    useAppStore.getState().setAlertStatus('P1', 'suspicious')
    await renderInRouter(<Body d={data} />)
    await userEvent.click(screen.getByRole('button', { name: /^Suspicious.*click to filter/ }))
    expect(cases()).toEqual(['P1'])
    await userEvent.click(screen.getByRole('button', { name: /reset decisions/i }))
    expect(useAppStore.getState().alertStatus).toEqual({ P1: 'suspicious' }) // it asks first
    await userEvent.click(screen.getByRole('button', { name: 'Reset all' }))
    expect(cases()).toEqual(['P1', 'P2'])
  })
  it('takes one decision back with a second click and keeps the others', async () => {
    useAppStore.getState().setAlertStatus('P2', 'reviewed')
    await renderInRouter(<Body d={data} />)
    const dismiss = () => screen.getAllByRole('button', { name: 'Dismiss' })[0]
    await userEvent.click(dismiss())
    expect(useAppStore.getState().alertStatus).toEqual({ P1: 'dismissed', P2: 'reviewed' })
    expect(dismiss().getAttribute('aria-pressed')).toBe('true')
    await userEvent.click(dismiss())
    expect(useAppStore.getState().alertStatus).toEqual({ P2: 'reviewed' })
  })
  it('shows the closing time that orders equal scores', async () => {
    await renderInRouter(<Body d={data} />)
    expect(screen.getByRole('columnheader', { name: 'Closed' })).toBeTruthy()
    expect(document.body.textContent).toMatch(/then by batch score, then by the time the cycle closed/)
    expect(screen.getAllByTitle(/^Started/)[0].textContent).toBe('2022-09-04 12:53')
  })
})

describe('simulator', () => {
  const sim = (cycle_id: string, rep_pit: number, tx: number[]) => ({
    cycle_id, rep_pit, rep_batch: rep_pit, ach: 0, h3: 0, fast: 0, usd: 1_000_000, laund: tx.length ? 1 : 0, tx,
  })
  // Three laundering cases, all with transaction 0; one more case shares nothing.
  const pool = [sim('A', 1, [0, 1]), sim('B', 1, [0, 2]), sim('C', 1, [0, 1]), sim('D', 0, [3])]
  const money = () => screen.getByText(/USD laundering captured/).previousElementSibling?.textContent

  it('counts a transaction shared by several cases once', async () => {
    const d = { ...data, sim_pool: pool, sim_tx_usd: [1_000_000, 20_000, 3_000, 400_000] }
    await renderInRouter(<Body d={d as unknown as Alerts} />)
    expect(money()).toBe('$1.4M') // 1,423,000; adding up the cases would give $4.0M
  })
  it('shows no amount rather than a wrong one with an API that does not send the transactions', async () => {
    const d = { ...data, sim_pool: pool.map((r) => ({ ...r, tx: undefined })) }
    await renderInRouter(<Body d={d as unknown as Alerts} />)
    expect(money()).toBe('–')
  })
  it('lets the minutes field be cleared and typed again', async () => {
    await renderInRouter(<Body d={{ ...data, sim_pool: pool } as unknown as Alerts} />)
    const field = screen.getByLabelText<HTMLInputElement>('Minutes per case')
    await userEvent.clear(field)
    expect(field.value).toBe('')
    await userEvent.type(field, '30')
    expect(field.value).toBe('30')
    expect(document.body.textContent).toContain('2 hanalyst workload') // 4 cases x 30 min
    await userEvent.clear(field)
    await userEvent.tab()
    expect(field.value).toBe('20')
  })
})
