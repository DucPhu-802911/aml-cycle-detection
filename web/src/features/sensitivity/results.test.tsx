// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { type Overview } from '@/lib/api'
import { QuietDaysNote } from './results'

afterEach(cleanup)

const day = (transactions: number, cycles: number) => ({ day: '2022-09-11', transactions, cycles })

it('says how many cycles the daily chart leaves out', () => {
  const d = { daily: [day(400_000, 80), day(265, 3), day(181, 2), day(8, 0)] }
  render(<QuietDaysNote d={d as unknown as Overview} />)
  expect(document.body.textContent).toBe('Not drawn: 3 days with 1,000 or fewer transactions (5 cycles).')
})
