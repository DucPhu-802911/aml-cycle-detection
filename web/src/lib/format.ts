/** Accounts with a profile page: the ones that appear in at least one cycle. The API does not send the number. */
export const PUBLISHED_ACCOUNTS = 3930

const nf = new Intl.NumberFormat('en-US')

/** Compact USD: $950 · $12.3K · $12.3M · $1.52B */
export function fmtUsd(n: number | null | undefined) {
  if (n === null || n === undefined || Number.isNaN(n)) return '–'
  const a = Math.abs(n)
  if (a >= 1e9) return `$${(n / 1e9).toFixed(2)}B`
  if (a >= 1e6) return `$${(n / 1e6).toFixed(1)}M`
  if (a >= 1e3) return `$${(n / 1e3).toFixed(1)}K`
  return `$${n.toFixed(0)}`
}

export const fmtInt = (n: number | null | undefined) =>
  n === null || n === undefined ? '–' : nf.format(Math.round(n))

export const fmtPct = (x: number | null | undefined, digits = 1) =>
  x === null || x === undefined || Number.isNaN(x)
    ? '–'
    : `${(x * 100).toFixed(digits)}%`

export const fmtX = (x: number | null | undefined, digits = 1) =>
  x === null || x === undefined ? '–' : `${x.toFixed(digits)}×`

export function fmtAmount(n: number, currency?: string) {
  const digits = n < 1 ? 4 : n < 100 ? 2 : 0
  const s = new Intl.NumberFormat('en-US', {
    maximumFractionDigits: digits,
    minimumFractionDigits: 0,
  }).format(n)
  return currency ? `${s} ${currencyShort(currency)}` : s
}

const CUR: Record<string, string> = {
  'US Dollar': 'USD',
  Euro: 'EUR',
  'Saudi Riyal': 'SAR',
  Bitcoin: 'BTC',
  Yuan: 'CNY',
  'Swiss Franc': 'CHF',
  Shekel: 'ILS',
  Rupee: 'INR',
  Yen: 'JPY',
  Ruble: 'RUB',
  'Canadian Dollar': 'CAD',
  'UK Pound': 'GBP',
  'Australian Dollar': 'AUD',
  'Mexican Peso': 'MXN',
  'Brazil Real': 'BRL',
}
export const currencyShort = (c: string) => CUR[c] ?? c

export function fmtHours(h: number) {
  if (h < 1) return `${Math.round(h * 60)} min`
  if (h < 48) return `${h.toFixed(h < 10 ? 1 : 0)} h`
  return `${(h / 24).toFixed(1)} d`
}

/** "70_100428660" -> bank "70", account "100428660" */
export function splitAccount(a: string) {
  const i = a.indexOf('_')
  return { bank: a.slice(0, i), number: a.slice(i + 1) }
}

export const shortAccount = (a: string) => {
  const { bank, number } = splitAccount(a)
  return `${number}·${bank}`
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
/** "2022-09-04 12:53" -> "04 Sep 2022" */
export const fmtDay = (ts: string) => `${ts.slice(8, 10)} ${MONTHS[Number(ts.slice(5, 7)) - 1]} ${ts.slice(0, 4)}`
