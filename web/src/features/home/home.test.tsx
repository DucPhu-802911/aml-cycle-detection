// @vitest-environment jsdom
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { type AlertRow, type Step, type WindowMetrics } from '@/lib/api'
import { Ring } from '@/components/ring'
import { Queue } from '.'
import { lineAt } from './window-chart'

afterEach(cleanup)

async function show(ui: React.ReactNode) {
  const router = createRouter({ routeTree: createRootRoute({ component: () => ui }), history: createMemoryHistory() })
  await router.load()
  render(<RouterProvider router={router as never} />)
}

it('a row of the queue opens its cycle and names the risk band', async () => {
  const row = {
    cycle_id: 'C3-00289', risk_score_pit: 100, risk_score_batch: 90, payment_formats: ['ACH'], hops: 3,
    duration_h: 6.05, amount_out: 33900, currency_out: 'Saudi Riyal',
  }
  await show(<Queue rows={[row] as unknown as AlertRow[]} />)
  const link = screen.getByRole('link')
  expect(link.getAttribute('href')).toBe('/cycles/C3-00289')
  expect(link.textContent).toBe('C3-00289100 HighACH · 3 hops6.0 h33,900 SAR')
})

it('the ring shows every transfer of a two-step cycle', async () => {
  const step = (src: string, ts: string, amount_paid: number) => ({
    tx_id: src, src, ts, amount_paid, currency_paid: 'Euro', src_entity: 'X',
  })
  await show(<Ring hours={2} steps={[step('1_A', '2022-09-04 12:53', 500), step('2_B', '2022-09-04 14:53', 480)] as Step[]} />)
  const drawing = screen.getAllByRole('group', { name: 'Money flow' })[0]
  expect(drawing.textContent).toContain('500 EUR12:53')
  expect(drawing.textContent).toContain('480 EUR14:53')
  expect(drawing.querySelectorAll('[role=link]').length).toBe(2)
})

it('the marker sits on the drawn line between two computed windows', () => {
  const rows = [
    { window_hours: 10, precision: 0.2 },
    { window_hours: 20, precision: 0.1 },
  ] as WindowMetrics[]
  expect([5, 10, 15, 20, 72].map((h) => lineAt(rows, h, 'precision'))).toEqual([0.2, 0.2, 0.15000000000000002, 0.1, 0.1])
})
