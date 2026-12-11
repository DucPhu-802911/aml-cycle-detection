/**
 * Formula-injection safe CSV serialization (OWASP CSV Injection mitigation).
 *
 * Any string cell starting with (optionally after leading whitespace) '=', '+', '-', '@',
 * tab, or carriage return is prefixed with a leading apostrophe so Excel / LibreOffice /
 * Google Sheets treat it strictly as plain text rather than an executable formula.
 */
const FORMULA_PREFIX_RE = /^[\t\r\n ]*[=+\-@\t\r]/

export function sanitizeCsvCell(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'number') {
    return Number.isFinite(value) ? String(value) : ''
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false'
  }
  let text = String(value)
  if (FORMULA_PREFIX_RE.test(text)) {
    text = `'${text}`
  }
  if (/[",\r\n]/.test(text) || text.startsWith("'")) {
    return `"${text.replace(/"/g, '""')}"`
  }
  return text
}

export function buildSafeCsv(
  headers: string[],
  rows: Record<string, unknown>[]
): string {
  const lines = [headers.map((h) => sanitizeCsvCell(h)).join(',')]
  for (const row of rows) {
    lines.push(headers.map((h) => sanitizeCsvCell(row[h])).join(','))
  }
  return `${lines.join('\r\n')}\r\n`
}

export function triggerCsvDownload(filename: string, csvContent: string): void {
  const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(url)
}
