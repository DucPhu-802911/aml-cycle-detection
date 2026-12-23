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
    expect(cases()).toEqual(['P1', 'P2'])
  })
})
