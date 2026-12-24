import { expect, it } from 'vitest'
import { cycleSentence, duration } from './cycle-text'

it('writes durations in words', () => {
  expect([0.5, 1, 6.05, 11.6, 41, 48, 60].map(duration)).toEqual([
    '30 minutes', 'one hour', 'six hours', '12 hours', '41 hours', 'two days', '2.5 days',
  ])
})

it('names the payment format only when there is one', () => {
  expect(cycleSentence({ hops: 3, payment_formats: ['ACH'], duration_h: 6.05 })).toBe(
    'Three ACH transfers brought funds back to the starting account in six hours.'
  )
  expect(cycleSentence({ hops: 2, payment_formats: ['ACH', 'Wire'], duration_h: 1 })).toBe(
    'Two transfers brought funds back to the starting account in one hour.'
  )
})
