import { type AlertRow } from './api'

const WORDS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten']
const number = (n: number) => WORDS[n] ?? String(n)
const plural = (n: number, unit: string) => `${number(n)} ${unit}${n === 1 ? '' : 's'}`

/** 6.05 -> "six hours", 0.5 -> "30 minutes", 60 -> "2.5 days" */
export function duration(hours: number) {
  if (hours < 1) return plural(Math.round(hours * 60), 'minute')
  if (hours < 48) return plural(Math.round(hours), 'hour')
  const days = Math.round(hours / 2.4) / 10
  return Number.isInteger(days) ? plural(days, 'day') : `${days} days`
}

/** "Three ACH transfers brought funds back to the starting account in six hours." */
export function cycleSentence(c: { hops: number; payment_formats: string[]; duration_h: number }) {
  const n = number(c.hops)
  const format = c.payment_formats.length === 1 ? `${c.payment_formats[0]} ` : ''
  return `${n[0].toUpperCase()}${n.slice(1)} ${format}transfers brought funds back to the starting account in ${duration(c.duration_h)}.`
}

/** "ACH · 3 hops" */
export const cycleFactors = (c: Pick<AlertRow, 'payment_formats' | 'hops'>) => `${c.payment_formats.join(', ')} · ${c.hops} hops`
