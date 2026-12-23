import { Link } from '@tanstack/react-router'
import {
  ArrowRight,
  Database,
  Gauge,
  Layers,
  Repeat,
  ShieldAlert,
  ShieldCheck,
  Target,
  TrendingUp,
} from 'lucide-react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  LabelList,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { type Overview as OverviewT, buildPath, useApi } from '@/lib/api'
import { fmtInt, fmtPct, fmtUsd, fmtX } from '@/lib/format'
import { useAppStore } from '@/stores/app-store'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import {
  ErrorBox,
  Legend,
  Loading,
  Page,
  SnapshotNote,
  Stat,
  WindowSlider,
  useDebounced,
} from '@/components/shared'
import { ChartTooltip, axisProps, gridProps } from '@/components/chart-kit'
import { FlowGraph } from '@/components/flow-graph'

export function Overview() {
  const { windowHours, setWindowHours } = useAppStore()
  const w = useDebounced(windowHours)
  const q = useApi<OverviewT>(buildPath('/api/overview', { window: w }))
  const d = q.data

  return (
    <Page
      title='Round-trip money detection'
      description={
        <>
          Can we find chains of bank transfers that bring money back to the
          sending account within 2–3 steps — and how many of them are money
          laundering? Batch pipeline on{' '}
          <b className='text-foreground'>5.08 M synthetic transactions</b> (IBM
          AML HI-Small) with PySpark → Parquet → DuckDB → FastAPI → React.
        </>
      }
      actions={<WindowSlider value={windowHours} onChange={setWindowHours} />}
    >
      <SnapshotNote show={q.usingSnapshot} />
      {!d && q.isLoading && <Loading />}
      {!d && q.isError && <ErrorBox error={q.error} />}
      {d && <Body d={d} />}
    </Page>
  )
}

function Body({ d }: { d: OverviewT }) {
  const m = d.metrics
  const cycles = m.cycles2 + m.cycles3
  const laundering = m.laundering2 + m.laundering3
  return (
    <>
      <ExecutiveSummary d={d} />
      <Answer d={d} />

      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Stat
          label='Transactions analysed'
          value={fmtInt(d.raw_rows)}
          hint={`${fmtInt(d.clean_rows)} after 6 cleaning layers · ${fmtInt(d.accounts)} accounts`}
          icon={<Database className='size-4' />}
        />
        <Stat
          label={`Round-trip cycles (≤ ${m.window_hours} h / step)`}
          value={fmtInt(cycles)}
          hint={`${fmtInt(m.cycles2)} two-hop · ${fmtInt(m.cycles3)} three-hop`}
          icon={<Repeat className='size-4' />}
        />
        <Stat
          label='Fully-laundering cycles'
          value={fmtInt(laundering)}
          hint={`${fmtPct(laundering / Math.max(cycles, 1))} of cycles · 3-hop: ${fmtPct(m.laundering3 / Math.max(m.cycles3, 1))}`}
          icon={<ShieldAlert className='size-4' />}
        />
        <Stat
          label='Alert precision vs baseline'
          value={
            <>
              {fmtPct(m.precision)}{' '}
              <span className='text-base font-medium text-muted-foreground'>
                vs {fmtPct(m.baseline_precision)}
              </span>
            </>
          }
          hint={`${fmtX(m.vs_baseline)} better with the same ${fmtInt(m.flagged)} alerts · lift ${fmtInt(m.lift)}× over random`}
          icon={<Target className='size-4' />}
        />
      </div>

      <div className='grid gap-4 lg:grid-cols-7'>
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

      <div className='grid gap-4 lg:grid-cols-7'>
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

      <Card>
        <CardHeader>
          <CardTitle>Explore the results</CardTitle>
        </CardHeader>
        <CardContent className='grid gap-3 sm:grid-cols-2 lg:grid-cols-5'>
          {[
            ['/alerts', 'Alert queue', 'Ranked cases with a label-free risk score — the analyst workflow'],
            ['/typologies', 'Multi-typology', 'Round-trip + fan-out + pass-through ensemble vs each rule alone'],
            ['/cycles', 'Cycle explorer', 'Filter, sort and export all detected cycles'],
            ['/sensitivity', 'Window sensitivity', 'Precision vs coverage trade-off from 1 h to 72 h'],
            ['/pipeline', 'Data pipeline', 'Cleaning funnel, quality checks and Spark benchmarks'],
          ].map(([to, t, s]) => (
            <Button
              key={to}
              asChild
              variant='outline'
              className='h-auto justify-between gap-3 py-3 text-start whitespace-normal'
            >
              <Link to={to}>
                <span>
                  <span className='block font-semibold'>{t}</span>
                  <span className='block text-xs font-normal text-muted-foreground'>
                    {s}
                  </span>
                </span>
                <ArrowRight className='size-4 shrink-0' />
              </Link>
            </Button>
          ))}
        </CardContent>
      </Card>
    </>
  )
}

/** HR / exec "first 30 seconds": three numbers that matter and where to click next. */
export function ExecutiveSummary({ d }: { d: OverviewT }) {
  const m = d.metrics
  const rt = d.typologies?.find((t) => t.typology === 'ROUND_TRIP')
  const all = d.typologies?.find((t) => t.typology === 'COMBINED')
  const pit = d.pit_summary
  const topK = pit?.top_k ?? Math.min(200, m.cycles2 + m.cycles3)
  const bullets = [
    {
      icon: <Target className='size-4' />,
      text: (
        <>
          <b>{fmtX(m.vs_baseline)} more precise</b> than flagging the largest
          transfers: {fmtPct(m.precision)} vs {fmtPct(m.baseline_precision)} of
          the same {fmtInt(m.flagged)} alerts are laundering.
        </>
      ),
    },
    rt &&
      all && {
        icon: <TrendingUp className='size-4' />,
        text: (
          <>
            <b>{fmtX(all.recall / Math.max(rt.recall, 1e-9))} the recall</b>{' '}
            with the multi-typology ensemble at the 24 h window ({fmtPct(rt.recall)} →{' '}
            {fmtPct(all.recall)}) at {fmtPct(all.precision)} precision —{' '}
            {fmtUsd(all.amount_usd_laundering)} laundering flagged.
          </>
        ),
      },
    pit && {
      icon: <ShieldCheck className='size-4' />,
      text: (
        <>
          <b>{fmtPct(pit.pit_p200, 0)} Precision@{topK}</b>
          {topK < 200 && ' (all hold-out cycles at this window)'} with a zero-leakage
          point-in-time (7-day trailing) score, vs {fmtPct(pit.batch_p200, 1)}{' '}
          batch and {fmtPct(pit.random_base, 0)} random order.
        </>
      ),
    },
  ].filter(Boolean) as { icon: React.ReactNode; text: React.ReactNode }[]

  return (
    <Card className='border-l-4 border-l-viz-method'>
      <CardContent className='grid gap-5 lg:grid-cols-5 lg:items-center'>
        <div className='space-y-3 lg:col-span-3'>
          <div className='text-xs font-semibold tracking-wider text-muted-foreground uppercase'>
            Executive summary · 30-second tour
          </div>
          <ul className='space-y-2'>
            {bullets.map((b, i) => (
              <li key={i} className='flex gap-2.5 text-sm leading-relaxed'>
                <span className='mt-0.5 text-viz-method'>{b.icon}</span>
                <span>{b.text}</span>
              </li>
            ))}
          </ul>
        </div>
        <div className='flex flex-col gap-2 lg:col-span-2'>
          {d.featured_cycle_id && (
            <Button asChild className='justify-between'>
              <Link to='/cycles/$cycleId' params={{ cycleId: d.featured_cycle_id }}>
                <span className='inline-flex items-center gap-2'>
                  <Repeat className='size-4' /> Inspect top 3-hop case
                  <span className='font-mono text-xs opacity-80'>{d.featured_cycle_id}</span>
                </span>
                <ArrowRight className='size-4' />
              </Link>
            </Button>
          )}
          <Button asChild variant='outline' className='justify-between'>
            <Link to='/alerts'>
              <span className='inline-flex items-center gap-2'>
                <Gauge className='size-4' /> Open Risk Simulator
              </span>
              <ArrowRight className='size-4' />
            </Link>
          </Button>
          <Button asChild variant='outline' className='justify-between'>
            <Link to='/typologies'>
              <span className='inline-flex items-center gap-2'>
                <Layers className='size-4' /> Multi-Typology Lift
              </span>
              <ArrowRight className='size-4' />
            </Link>
          </Button>
        </div>
      </CardContent>
    </Card>
  )
}

function Answer({ d }: { d: OverviewT }) {
  const m = d.metrics
  return (
    <Card className='overflow-hidden'>
      <CardContent className='grid items-center gap-6 lg:grid-cols-5'>
        <div className='space-y-3 lg:col-span-3'>
          <div className='text-xs font-semibold tracking-wider text-muted-foreground uppercase'>
            Answer
          </div>
          <p className='text-lg leading-relaxed'>
            <b>Yes.</b> With every step at most {m.window_hours} h after the
            previous one, self-joining the transaction table finds{' '}
            <b>{fmtInt(m.cycles2)}</b> two-hop and <b>{fmtInt(m.cycles3)}</b>{' '}
            three-hop round trips. <b>{fmtInt(m.laundering2)}</b> and{' '}
            <b>{fmtInt(m.laundering3)}</b> of them are laundering end-to-end. A
            transaction inside a round trip is{' '}
            <b>{fmtInt(m.lift)}× more likely</b> to be laundering than a random
            one, and <b>{fmtX(m.vs_baseline)}</b> more likely than a large
            transaction picked with the same alert budget.
          </p>
          <p className='text-sm text-muted-foreground'>
            Coverage is the trade-off: the rule catches {fmtPct(m.recall)} of
            laundering transactions — a high-precision signal to prioritise
            reviews, not a stand-alone detector. Data is synthetic; labels are
            used only for evaluation.
          </p>
        </div>
        <div className='lg:col-span-2'>
          <FlowGraph
            height={330}
            width={460}
            nodes={[
              { id: 'A', label: 'A', sublabel: 'origin', focus: true },
              { id: 'B', label: 'B' },
              { id: 'C', label: 'C' },
            ]}
            edges={[
              { id: '1', source: 'A', target: 'B', highlight: true, lines: ['step 1', '09:10'] },
              { id: '2', source: 'B', target: 'C', highlight: true, lines: ['step 2', '+3 h'] },
              { id: '3', source: 'C', target: 'A', highlight: true, lines: ['step 3', '+5 h'] },
            ]}
          />
        </div>
      </CardContent>
    </Card>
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
      <div className='grid grid-cols-3 gap-2 border-t pt-4 text-center'>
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
