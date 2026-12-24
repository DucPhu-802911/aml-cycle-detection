import { Area, CartesianGrid, ComposedChart, Line, ReferenceDot, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { type WindowMetrics } from '@/lib/api'
import { fmtInt, fmtPct } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { Card } from '@/components/ui/card'
import { ChartTooltip, gridProps } from '@/components/chart-kit'
import { Loading, More } from '@/components/shared'

/** The value of the drawn line at any hour, between two computed windows. */
export function lineAt(rows: WindowMetrics[], h: number, key: 'precision' | 'recall') {
  const i = rows.findIndex((r) => r.window_hours >= h)
  if (i <= 0) return rows[i === 0 ? 0 : rows.length - 1][key]
  const [a, b] = [rows[i - 1], rows[i]]
  return a[key] + ((b[key] - a[key]) * (h - a.window_hours)) / (b.window_hours - a.window_hours)
}

/** How precision and recall change with the longest gap allowed between two transfers. */
export function WindowChart({ rows, metrics }: { rows?: WindowMetrics[]; metrics: WindowMetrics }) {
  const { windowHours: h, setWindowHours } = useAppStore()
  const waiting = metrics.window_hours !== h
  return (
    <Card className='gap-4 px-4 sm:px-7.5'>
      <div className='flex items-center justify-between gap-3'>
        <div className='space-y-1'>
          <h2 className='text-xl font-bold sm:text-2xl'>Window sensitivity</h2>
          <p className='text-[13px] text-muted-foreground'>Maximum gap between transfers</p>
        </div>
        <output htmlFor='window' className='font-display text-2xl font-bold whitespace-nowrap text-link tabular-nums'>
          {h} h
        </output>
      </div>
      <div className={cn('flex flex-wrap gap-x-3 gap-y-1 text-[13px] text-muted-foreground tabular-nums', waiting && 'opacity-60')}>
        <Key color='bg-viz-method' label='Precision' value={metrics.precision} />
        <Key color='bg-viz-aux' label='Recall' value={metrics.recall} />
      </div>
      {rows?.length ? (
        <ResponsiveContainer width='100%' height={138}>
          <ComposedChart data={rows} margin={{ left: 8, right: 8, top: 8, bottom: 4 }}>
            <defs>
              <linearGradient id='window-fill' x1='0' x2='0' y1='0' y2='1'>
                <stop offset='0' stopColor='var(--viz-method)' stopOpacity={0.2} />
                <stop offset='1' stopColor='var(--viz-method)' stopOpacity={0} />
              </linearGradient>
            </defs>
            <CartesianGrid {...gridProps} horizontal={false} />
            <XAxis hide dataKey='window_hours' type='number' domain={[1, 72]} />
            <YAxis hide domain={[0, 'dataMax']} />
            <Tooltip
              content={
                <ChartTooltip
                  pct
                  labelPrefix='≤ '
                  labelSuffix=' h'
                  rows={[
                    ['precision', 'Precision', 'var(--viz-method)'],
                    ['recall', 'Recall', 'var(--viz-aux)'],
                  ]}
                />
              }
            />
            <Area isAnimationActive={false} dataKey='precision' stroke='var(--viz-method)' strokeWidth={2.5} fill='url(#window-fill)' activeDot={{ r: 4 }} />
            <Line isAnimationActive={false} dataKey='recall' stroke='var(--viz-aux)' strokeWidth={2.5} dot={false} activeDot={{ r: 4 }} />
            <ReferenceDot x={h} y={lineAt(rows, h, 'precision')} r={6} fill='var(--viz-method)' stroke='none' />
            <ReferenceDot x={h} y={lineAt(rows, h, 'recall')} r={6} fill='var(--viz-aux)' stroke='none' />
          </ComposedChart>
        </ResponsiveContainer>
      ) : (
        <Loading />
      )}
      <div>
        <div className='flex justify-between text-[13px] text-muted-foreground'>
          <span>1 h</span>
          <span>72 h</span>
        </div>
        <input
          id='window'
          type='range'
          min={1}
          max={72}
          value={h}
          onChange={(e) => setWindowHours(Number(e.target.value))}
          aria-label='Detection window in hours'
          className='mt-1 block w-full accent-primary'
        />
      </div>
      <div className='mt-auto flex items-center justify-between gap-3 pt-2'>
        <span className={cn('text-[13px] text-muted-foreground tabular-nums', waiting && 'opacity-60')}>{fmtInt(metrics.flagged)} flagged transfers</span>
        <More to='/sensitivity'>All windows</More>
      </div>
    </Card>
  )
}

function Key({ color, label, value }: { color: string; label: string; value: number }) {
  return (
    <span className='inline-flex items-center gap-1.5'>
      <span className={cn('size-2.25 rounded-[0.1875rem]', color)} />
      {label} <b className='font-semibold'>{fmtPct(value)}</b>
    </span>
  )
}
