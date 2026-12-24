import { fmtInt, fmtPct } from '@/lib/format'

/** Recessive grid and axes shared by every chart. */
export const gridProps = {
  stroke: 'var(--viz-grid)',
  strokeDasharray: '0',
  vertical: false,
} as const

export const axisProps = {
  stroke: 'var(--viz-axis)',
  tick: { fontSize: 11, fill: 'var(--viz-ink-2)' },
  tickLine: false,
  axisLine: false,
} as const

type Row = [key: string, label: string, color: string | null]

type TooltipProps = {
  active?: boolean
  label?: string | number
  payload?: { payload: Record<string, number | string> }[]
  rows: Row[]
  pct?: boolean
  labelPrefix?: string
  labelSuffix?: string
  format?: (key: string, v: number) => string
}

/** Tooltip in text inks; a colored swatch carries identity. */
export function ChartTooltip({
  active,
  label,
  payload,
  rows,
  pct,
  labelPrefix = '',
  labelSuffix = '',
  format,
}: TooltipProps) {
  if (!active || !payload?.length) return null
  const p = payload[0].payload
  return (
    <div className='rounded-xl bg-popover px-3.5 py-2.5 text-xs shadow-xl ring-1 ring-border'>
      <div className='mb-1 font-semibold'>
        {labelPrefix}
        {label}
        {labelSuffix}
      </div>
      {rows.map(([k, l, c]) =>
        p[k] === undefined ? null : (
          <div key={k} className='flex items-center justify-between gap-4'>
            <span className='inline-flex items-center gap-1.5 text-muted-foreground'>
              {c && (
                <span
                  className='inline-block size-2 rounded-full'
                  style={{ background: c }}
                />
              )}
              {l}
            </span>
            <span className='font-medium tabular-nums'>
              {format
                ? format(k, Number(p[k]))
                : pct
                  ? fmtPct(Number(p[k]))
                  : fmtInt(Number(p[k]))}
            </span>
          </div>
        )
      )}
    </div>
  )
}
