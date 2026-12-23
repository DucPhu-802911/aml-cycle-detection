// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { type Overview } from '@/lib/api'

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<object>()),
  Link: ({ children }: { children: React.ReactNode }) => <a>{children}</a>,
}))
const { ExecutiveSummary, QuietDaysNote } = await import('.')

afterEach(cleanup)

const day = (transactions: number, cycles: number) => ({ day: '2022-09-11', transactions, cycles })

it('says how many cycles the daily chart leaves out', () => {
  const d = { daily: [day(400_000, 80), day(265, 3), day(181, 2), day(8, 0)] }
  render(<QuietDaysNote d={d as unknown as Overview} />)
  expect(document.body.textContent).toBe(
    'Not drawn: 3 days with 1,000 or fewer transactions (5 cycles).'
  )
})

it('names the number of cases the precision covers when there are fewer than 200', () => {
  const pit = { pit_p200: 0.17, batch_p200: 0.17, random_base: 0.17 }
  const show = (pit_summary: object, metrics: object) => {
    cleanup()
    render(<ExecutiveSummary d={{ metrics, pit_summary } as unknown as Overview} />)
    return document.body.textContent
  }
  expect(show({ ...pit, top_k: 42 }, {})).toMatch(/Precision@42 \(all hold-out cycles/)
  expect(show({ ...pit, top_k: 200 }, {})).toMatch(/Precision@200 with/)
  expect(show(pit, { cycles2: 40, cycles3: 4 })).toMatch(/Precision@44 /) // an older API
})

it('labels the ensemble figures with their fixed 24 h window', () => {
  const t = (typology: string, recall: number) => ({ typology, recall, precision: 0.1, amount_usd_laundering: 1 })
  const d = { metrics: {}, typologies: [t('ROUND_TRIP', 0.051), t('COMBINED', 0.142)] }
  render(<ExecutiveSummary d={d as unknown as Overview} />)
  expect(document.body.textContent).toMatch(/ensemble at the 24 h window \(5\.1% → 14\.2%\)/)
})
