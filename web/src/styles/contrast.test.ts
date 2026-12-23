/// <reference types="node" />
import { readFileSync } from 'node:fs'
import { expect, it } from 'vitest'

const css = readFileSync('src/styles/theme.css', 'utf8')

function luminance(hex: string) {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

// Both colours are used for small text (cycle links, the "Laundering" badge) on white cards.
it.each(['--viz-method', '--viz-laundering'])('%s is readable as text in the light theme', (token) => {
  const hex = css.match(new RegExp(`${token}: (#[0-9a-f]{6})`))![1] // first match = :root (light)
  expect(1.05 / (luminance(hex) + 0.05)).toBeGreaterThanOrEqual(4.5)
})
