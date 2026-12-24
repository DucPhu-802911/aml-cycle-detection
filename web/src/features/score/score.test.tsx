// @vitest-environment jsdom
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'

const row = (tx_id: string, risk_band: string) => ({
  tx_id, risk_band, row_index: 1, timestamp: '', from_account: 'a', to_account: 'b', amount_paid: 1, amount_received: 1,
  payment_currency: 'US Dollar', receiving_currency: 'US Dollar', payment_format: 'ACH', risk_probability: 0.1,
  risk_score: 10, flagged: false, reasons: [],
})
vi.mock('@/lib/api', async (original) => ({
  ...(await original<object>()),
  scoreCsvUpload: () =>
    Promise.resolve({
      model: { threshold_pct: 1, num_trees: 1, num_features: 1 },
      summary: { scored_rows: 3, history_rows: 0, flagged_alerts: 0, high_risk: 1, medium_risk: 0, low_risk: 2, elapsed_ms: 1 },
      results: [row('T1', 'High'), row('T2', 'Low'), row('T3', 'Low')],
    }),
}))
vi.mock('@/components/shared', () => ({
  Page: ({ actions, children }: { actions: React.ReactNode; children: React.ReactNode }) => <main>{actions}{children}</main>,
  Stat: () => null,
  BandPill: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
}))
const csv = vi.hoisted(() => vi.fn())
vi.mock('@/lib/csv-safe', async (original) => ({ ...(await original<object>()), triggerCsvDownload: csv }))
const { ScoreData } = await import('.')

afterEach(cleanup)

it('the rank stays the place among all rows, and an empty result cannot be exported', async () => {
  render(<ScoreData />)
  await userEvent.click(screen.getByRole('button', { name: 'Try sample CSV' }))
  await userEvent.click(screen.getByRole('button', { name: 'Low' }))
  const ranks = screen.getAllByRole('row').slice(1).map((r) => within(r).getAllByRole('cell')[0].textContent)
  expect(ranks).toEqual(['2', '3'])
  await userEvent.click(screen.getByRole('button', { name: /^Export CSV/ }))
  expect(csv.mock.calls[0][1].split('\r\n').slice(1, 3).map((l: string) => l.split(',')[0])).toEqual(['2', '3'])
  await userEvent.click(screen.getByRole('button', { name: 'Medium' }))
  expect(screen.getByRole<HTMLButtonElement>('button', { name: /^Export CSV/ }).disabled).toBe(true)
})

it('the sample replaces files chosen before', async () => {
  render(<ScoreData />)
  const picker = () => screen.getByLabelText<HTMLInputElement>(/^Transactions CSV/)
  await userEvent.upload(picker(), new File(['x'], 'mine.csv', { type: 'text/csv' }))
  expect(picker().files?.[0]?.name).toBe('mine.csv')
  await userEvent.click(screen.getByRole('button', { name: 'Try sample CSV' }))
  expect(picker().files).toHaveLength(0)
  expect(document.body.textContent).toContain('aml_score_template.csv')
})
