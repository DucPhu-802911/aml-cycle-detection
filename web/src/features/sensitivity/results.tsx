import { Bar, BarChart, CartesianGrid, LabelList, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { type Overview as OverviewT } from '@/lib/api'
import { fmtInt, fmtPct, fmtX } from '@/lib/format'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { ChartTooltip, axisProps, gridProps } from '@/components/chart-kit'
import { Legend } from '@/components/shared'

/** What the rule finds at the chosen window: when, compared with the amount rule, and in which schemes. */
export function Results({ d }: { d: OverviewT }) {
  return (
    <>
      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-7'>
        <Card className='lg:col-span-4'>
          <CardHeader>
            <CardTitle>Cycles detected per day</CardTitle>
            <CardDescription>
              By start day of the cycle. Red = every step carries the
              (synthetic) laundering label.
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            <Legend
              items={[
                { label: 'Other cycles', color: 'var(--viz-method)' },
                {
                  label: 'Fully-laundering cycles',
                  color: 'var(--viz-laundering)',
                },
              ]}
            />
            <DailyChart d={d} />
            <QuietDaysNote d={d} />
          </CardContent>
        </Card>
        <Card className='lg:col-span-3'>
          <CardHeader>
            <CardTitle>Same alert budget, two methods</CardTitle>
            <CardDescription>
              Transactions flagged by the cycle rule vs. the same number of
              largest transactions (amount ranked within currency).
            </CardDescription>
          </CardHeader>
          <CardContent>
            <PrecisionBars d={d} />
          </CardContent>
        </Card>
      </div>

      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-7'>
        <Card className='lg:col-span-3'>
          <CardHeader>
            <CardTitle>Where laundering hides</CardTitle>
            <CardDescription>
              Share of all clean transactions vs share of laundering
              transactions, by payment format.
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            <Legend
              items={[
                { label: 'All transactions', color: 'var(--viz-method)' },
                { label: 'Laundering', color: 'var(--viz-laundering)' },
              ]}
            />
            <FormatChart d={d} />
          </CardContent>
        </Card>
        <Card className='lg:col-span-4'>
          <CardHeader>
            <CardTitle>Fully-laundering cycles by labelled scheme</CardTitle>
            <CardDescription>
              Most money that comes back is not from the “CYCLE” scheme: it
              appears where the same accounts take part in several laundering
              schemes (one cycle may count under several schemes).
            </CardDescription>
          </CardHeader>
          <CardContent>
            <PatternChart d={d} />
          </CardContent>
        </Card>
      </div>
    </>
  )
}

/** Days with almost no traffic would only stretch the axis; the note keeps the bars and the total consistent. */
const MIN_CHART_TX = 1000

export function QuietDaysNote({ d }: { d: Pick<OverviewT, 'daily'> }) {
  const quiet = d.daily.filter((x) => x.transactions <= MIN_CHART_TX)
  if (!quiet.length) return null
  const cycles = quiet.reduce((n, x) => n + x.cycles, 0)
  return (
    <p className='text-xs text-muted-foreground'>
      Not drawn: {quiet.length} days with {fmtInt(MIN_CHART_TX)} or fewer transactions ({fmtInt(cycles)} cycles).
    </p>
  )
}

function DailyChart({ d }: { d: OverviewT }) {
  const data = d.daily
    .filter((x) => x.transactions > MIN_CHART_TX)
    .map((x) => ({
      day: x.day.slice(5),
      other: x.cycles - x.laundering_cycles,
      laundering: x.laundering_cycles,
      transactions: x.transactions,
    }))
  return (
    <ResponsiveContainer width='100%' height={280}>
      <BarChart data={data} margin={{ left: -10, right: 8, top: 8 }}>
        <CartesianGrid {...gridProps} />
        <XAxis dataKey='day' {...axisProps} />
        <YAxis {...axisProps} />
        <Tooltip
          cursor={{ fill: 'var(--muted)', opacity: 0.5 }}
          content={
            <ChartTooltip
              rows={[
                ['other', 'Other cycles', 'var(--viz-method)'],
                ['laundering', 'Fully-laundering', 'var(--viz-laundering)'],
                ['transactions', 'Transactions that day', null],
              ]}
            />
          }
        />
        <Bar isAnimationActive={false} dataKey='laundering' stackId='a' fill='var(--viz-laundering)' stroke='var(--card)' strokeWidth={2} />
        <Bar isAnimationActive={false} dataKey='other' stackId='a' fill='var(--viz-method)' radius={[4, 4, 0, 0]} stroke='var(--card)' strokeWidth={2} />
      </BarChart>
    </ResponsiveContainer>
  )
}

function PrecisionBars({ d }: { d: OverviewT }) {
  const m = d.metrics
  const rows = [
    { name: 'Cycle rule', precision: m.precision, recall: m.recall, tp: m.true_pos, color: 'var(--viz-method)' },
    { name: 'Largest amounts', precision: m.baseline_precision, recall: m.baseline_recall, tp: m.baseline_true_pos, color: 'var(--viz-baseline)' },
  ]
  const max = Math.max(...rows.map((r) => r.precision), 0.0001)
  return (
    <div className='space-y-6 pt-2'>
      {rows.map((r) => (
        <div key={r.name} className='space-y-1.5'>
          <div className='flex items-baseline justify-between text-sm'>
            <span className='font-medium'>{r.name}</span>
            <span className='tabular-nums'>
              <b className='text-base'>{fmtPct(r.precision)}</b>{' '}
              <span className='text-muted-foreground'>
                precision · {fmtInt(r.tp)} of {fmtInt(m.flagged)}
              </span>
            </span>
          </div>
          <div className='h-3 w-full rounded-full bg-muted'>
            <div
              className='h-3 rounded-full'
              style={{ width: `${Math.max((r.precision / max) * 100, 1)}%`, background: r.color }}
            />
          </div>
        </div>
      ))}
      <div className='grid grid-cols-3 gap-2 rounded-xl bg-muted p-3 text-center'>
        <div>
          <div className='text-xl font-bold'>{fmtX(m.vs_baseline)}</div>
          <div className='text-xs text-muted-foreground'>precision vs baseline</div>
        </div>
        <div>
          <div className='text-xl font-bold'>{fmtPct(d.base_rate, 2)}</div>
          <div className='text-xs text-muted-foreground'>base rate (random)</div>
        </div>
        <div>
          <div className='text-xl font-bold'>{fmtPct(m.recall)}</div>
          <div className='text-xs text-muted-foreground'>recall of cycle rule</div>
        </div>
      </div>
    </div>
  )
}

function FormatChart({ d }: { d: OverviewT }) {
  const totT = d.payment_formats.reduce((s, x) => s + x.transactions, 0)
  const totL = d.payment_formats.reduce((s, x) => s + x.laundering, 0)
  const data = d.payment_formats.map((x) => ({
    name: x.payment_format,
    all: x.transactions / totT,
    laundering: x.laundering / totL,
  }))
  return (
    <ResponsiveContainer width='100%' height={260}>
      <BarChart data={data} layout='vertical' margin={{ left: 10, right: 40 }} barGap={2}>
        <CartesianGrid {...gridProps} horizontal={false} vertical />
        <XAxis type='number' {...axisProps} tickFormatter={(v) => fmtPct(v, 0)} />
        <YAxis type='category' dataKey='name' {...axisProps} width={80} />
        <Tooltip
          cursor={{ fill: 'var(--muted)', opacity: 0.5 }}
          content={
            <ChartTooltip
              pct
              rows={[
                ['all', 'Share of transactions', 'var(--viz-method)'],
                ['laundering', 'Share of laundering', 'var(--viz-laundering)'],
              ]}
            />
          }
        />
        <Bar isAnimationActive={false} dataKey='all' fill='var(--viz-method)' radius={[0, 4, 4, 0]} barSize={9} />
        <Bar isAnimationActive={false} dataKey='laundering' fill='var(--viz-laundering)' radius={[0, 4, 4, 0]} barSize={9}>
          <LabelList dataKey='laundering' position='right' formatter={(v) => (Number(v) > 0.05 ? fmtPct(Number(v), 0) : '')} className='fill-foreground text-[11px]' />
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  )
}

function PatternChart({ d }: { d: OverviewT }) {
  const data = d.laundering_cycle_patterns
  return (
    <ResponsiveContainer width='100%' height={Math.max(200, data.length * 30)}>
      <BarChart data={data} layout='vertical' margin={{ left: 10, right: 36 }}>
        <CartesianGrid {...gridProps} horizontal={false} vertical />
        <XAxis type='number' {...axisProps} />
        <YAxis type='category' dataKey='pattern_type' width={120} {...axisProps} />
        <Tooltip
          cursor={{ fill: 'var(--muted)', opacity: 0.5 }}
          content={<ChartTooltip rows={[['cycles', 'Fully-laundering cycles', 'var(--viz-method)']]} />}
        />
        <Bar isAnimationActive={false} dataKey='cycles' fill='var(--viz-method)' radius={[0, 4, 4, 0]} barSize={16}>
          <LabelList dataKey='cycles' position='right' className='fill-foreground text-[11px]' />
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  )
}
