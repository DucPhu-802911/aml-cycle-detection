import { CheckCircle2, XCircle } from 'lucide-react'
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
import { type PatternCoverage, type Pipeline as PipelineT, useApi } from '@/lib/api'
import { fmtInt } from '@/lib/format'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { ChartTooltip, axisProps, gridProps } from '@/components/chart-kit'
import { CycleLink, ErrorBox, Loading, Page, SnapshotNote, Stat } from '@/components/shared'

const CHECK_LABEL: Record<string, string> = {
  unique_tx_id: 'Transaction id is unique',
  no_self_transfer: 'No self-transfer left',
  positive_amounts: 'All amounts > 0',
  no_null_timestamp: 'No missing timestamp',
  no_orphan_accounts: 'Every account exists in the accounts table',
}

export function Pipeline() {
  const q = useApi<PipelineT>('/api/pipeline')
  const cov = useApi<PatternCoverage>('/api/patterns/coverage')
  return (
    <Page
      title='Data pipeline'
      description='Heavy work runs once in batch with PySpark; the web app only queries small pre-computed tables with DuckDB. That keeps the API fast and able to run on a free 512 MB instance.'
    >
      <SnapshotNote show={q.usingSnapshot} />
      <Architecture models={q.data?.dbt_models} />
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && <ErrorBox error={q.error} />}
      {q.data && <Body d={q.data} />}
      {cov.data && <Coverage rows={cov.data} />}
    </Page>
  )
}

function Architecture({ models }: { models: PipelineT['dbt_models'] }) {
  const steps = [
    ['Bronze', 'HI-Small CSV', '5.08 M transactions · 475.7 MB raw'],
    ['Silver', 'PySpark', 'clean 6 layers · 2–3 hop cycles · fan-out / pass-through'],
    ['Gold', 'dbt-duckdb', `${models ? `${models.length} models · ${models.reduce((n, m) => n + m.tests, 0)} tests · ` : ''}PIT (end_ts) & batch risk scores`],
    ['Serving', 'FastAPI + Docker', 'SQL on DuckDB in memory'],
    ['App', 'React dashboard', 'shadcn/ui · this site'],
  ]
  return (
    <Card>
      <CardHeader>
        <CardTitle>Architecture · Medallion flow</CardTitle>
      </CardHeader>
      <CardContent>
        <ol className='flex flex-col gap-2 lg:flex-row lg:items-stretch'>
          {steps.map(([layer, t, s], i) => (
            <li key={t} className='flex items-center gap-2 lg:flex-1'>
              <div className='flex-1 rounded-xl bg-muted p-3'>
                <div className='text-[11px] font-semibold tracking-wider text-muted-foreground uppercase'>{layer}</div>
                <div className='text-sm font-semibold'>{t}</div>
                <div className='text-xs text-muted-foreground'>{s}</div>
              </div>
              {i < steps.length - 1 && <span className='text-muted-foreground max-lg:rotate-90'>→</span>}
            </li>
          ))}
        </ol>
        <p className='mt-3 text-xs text-muted-foreground'>
          Bronze → Gold runs in batch on a laptop or VM and writes small Parquet tables; serving runs on Render or locally with{' '}
          <code className='rounded bg-muted px-1'>docker compose up --build</code>. The Spark job never runs per request.
        </p>
      </CardContent>
    </Card>
  )
}

function Body({ d }: { d: PipelineT }) {
  const f = d.funnel
  const max = f[0].rows
  const b = d.benchmark
  const cacheGain = b.caching ? b.caching[0].seconds / Math.min(...b.caching.map((x) => x.seconds)) : null
  const partGain = b.partitions ? Math.max(...b.partitions.map((x) => x.seconds)) / Math.min(...b.partitions.map((x) => x.seconds)) : null
  return (
    <>
      <div className='grid grid-cols-2 gap-3 sm:gap-5.5 lg:grid-cols-4'>
        <Stat label='End-to-end batch run' value={`${d.runtime.total_s.toFixed(0)} s`} hint={`Spark ${d.runtime.spark} · ${d.runtime.cores} cores · driver ${d.runtime.driver_memory}`} />
        <Stat label='2-step paths joined' value={fmtInt(d.cycle_search.paths2)} hint={`at ≤ ${d.params.max_window_hours} h, searched once; smaller windows are filters`} />
        <Stat label='Caching speed-up' value={cacheGain ? `${cacheGain.toFixed(1)}×` : '–'} hint='cached clean edges vs recomputing from CSV' />
        <Stat label='Partition tuning' value={partGain ? `${partGain.toFixed(1)}×` : '–'} hint='best vs worst spark.sql.shuffle.partitions' />
      </div>

      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
        <Card>
          <CardHeader>
            <CardTitle>Cleaning funnel</CardTitle>
            <CardDescription>Row count reconciled after every layer; laundering rows tracked to show what each rule costs.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            {f.map((x, i) => (
              <div key={x.layer} className='space-y-1'>
                <div className='flex justify-between gap-3 text-sm'>
                  <span>{x.layer}</span>
                  <span className='shrink-0 tabular-nums'>
                    {fmtInt(x.rows)}
                    {i > 0 && (
                      <span className='ms-2 text-xs text-muted-foreground'>−{fmtInt(f[i - 1].rows - x.rows)}</span>
                    )}
                  </span>
                </div>
                <div className='h-2 rounded-full bg-muted'>
                  <div className='h-2 rounded-full bg-viz-method' style={{ width: `${(x.rows / max) * 100}%` }} />
                </div>
              </div>
            ))}
            <p className='pt-2 text-xs text-muted-foreground'>
              L2 removes no row but is the most important fix: bank codes carry leading zeros in the transactions file (“010”) and not in the accounts file (“10”) — without it, a join matches 0 accounts. L6 drops {d.hubs.length} hub accounts of bank 70 that send {fmtInt(d.hubs.reduce((s, h) => s + h.out_deg, 0))} transactions.
            </p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Data-quality checks</CardTitle>
            <CardDescription>Asserted in code; the job fails if any check fails.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-2'>
            {Object.entries(d.checks).map(([k, ok]) => (
              <div key={k} className='flex items-center gap-2 text-sm'>
                {ok ? <CheckCircle2 className='size-4 text-status-good' /> : <XCircle className='size-4 text-status-critical' />}
                <span>{CHECK_LABEL[k] ?? k}</span>
                <span className='ms-auto text-xs text-muted-foreground'>{ok ? 'pass' : 'fail'}</span>
              </div>
            ))}
            <div className='pt-1 text-xs text-muted-foreground'>
              Stage timings:{' '}
              {Object.entries(d.runtime.timings_s).map(([k, v]) => `${k.replace('_', ' ')} ${v}s`).join(' · ')}
            </div>
          </CardContent>
        </Card>
      </div>

      {d.dbt_models?.length ? <DbtCard models={d.dbt_models} /> : null}

      {b.scaling && (
        <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-3'>
          <BenchCard
            title='Scaling with data size'
            desc='Cycle search (24 h). Rows grow ~10×, time ~3×: fixed Spark overhead dominates small inputs.'
            data={b.scaling.map((x) => ({ name: x.subset.replace(' (full)', ''), seconds: x.seconds, transactions: x.transactions }))}
          />
          <BenchCard
            title='What to cache'
            desc='Caching the clean edge table avoids re-reading and re-cleaning the CSV for every action.'
            data={(b.caching ?? []).map((x) => ({ name: x.config, seconds: x.seconds }))}
            vertical
          />
          <BenchCard
            title='Shuffle partitions'
            desc='Spark’s default of 200 is too many for one machine: task overhead outweighs parallelism.'
            data={(b.partitions ?? []).map((x) => ({ name: String(x.shuffle_partitions), seconds: x.seconds }))}
          />
        </div>
      )}
    </>
  )
}

function DbtCard({ models }: { models: NonNullable<PipelineT['dbt_models']> }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>dbt-duckdb Medallion & data contracts</CardTitle>
        <CardDescription>
          Silver staging views and Gold marts are built and tested by dbt on DuckDB; a failing test stops the build
          before anything is served.
        </CardDescription>
      </CardHeader>
      <CardContent className='space-y-3'>
        <div className='overflow-x-auto'>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Layer</TableHead>
                <TableHead>Model</TableHead>
                <TableHead>Description</TableHead>
                <TableHead className='text-end'>Tests</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {models.map((m) => (
                <TableRow key={m.name}>
                  <TableCell>
                    <Badge
                      variant='outline'
                      className={m.layer === 'Gold' ? 'bg-warn-soft text-warn' : 'text-muted-foreground'}
                    >
                      {m.layer}
                    </Badge>
                  </TableCell>
                  <TableCell className='tabular-nums text-xs'>{m.name}</TableCell>
                  <TableCell className='min-w-56 text-sm whitespace-normal'>{m.desc}</TableCell>
                  <TableCell className='text-end tabular-nums'>{m.tests}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
        <div className='grid gap-2 rounded-xl bg-muted p-4 text-xs text-muted-foreground sm:grid-cols-2'>
          <div className='flex items-start gap-2'>
            <CheckCircle2 className='mt-0.5 size-3.5 shrink-0 text-status-good' />
            <span>
              Singular test <code className='rounded bg-muted px-1 text-foreground'>assert_pit_closed_window_integrity</code>{' '}
              recomputes trailing 7-day closed-cycle counts (<code>end_ts &lt;= t</code>) directly from Silver{' '}
              <code className='rounded bg-muted px-1 text-foreground'>stg_cycle_edges</code> to guard against future-closure leakage and formula drift.
            </span>
          </div>
          <div className='flex items-start gap-2'>
            <CheckCircle2 className='mt-0.5 size-3.5 shrink-0 text-status-good' />
            <span>
              Reproducible locally: <code className='rounded bg-muted px-1 text-foreground'>docker compose up --build</code>{' '}
              starts the FastAPI service and the nginx-served dashboard.
            </span>
          </div>
        </div>
      </CardContent>
    </Card>
  )
}

function BenchCard({ title, desc, data, vertical }: { title: string; desc: string; data: { name: string; seconds: number; transactions?: number }[]; vertical?: boolean }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
        <CardDescription>{desc}</CardDescription>
      </CardHeader>
      <CardContent>
        <ResponsiveContainer width='100%' height={220}>
          {vertical ? (
            <BarChart data={data} layout='vertical' margin={{ left: 10, right: 40 }}>
              <CartesianGrid {...gridProps} horizontal={false} vertical />
              <XAxis type='number' unit=' s' {...axisProps} />
              <YAxis type='category' dataKey='name' width={110} {...axisProps} />
              <Tooltip cursor={{ fill: 'var(--muted)', opacity: 0.5 }} content={<ChartTooltip rows={[['seconds', 'Seconds (best of 2)', 'var(--viz-method)']]} format={(_, v) => `${v.toFixed(1)} s`} />} />
              <Bar isAnimationActive={false} dataKey='seconds' fill='var(--viz-method)' radius={[0, 4, 4, 0]} barSize={18}>
                <LabelList dataKey='seconds' position='right' formatter={(v) => `${Number(v).toFixed(1)}s`} className='fill-foreground text-[11px]' />
              </Bar>
            </BarChart>
          ) : (
            <BarChart data={data} margin={{ left: -14, right: 8, top: 18 }}>
              <CartesianGrid {...gridProps} />
              <XAxis dataKey='name' {...axisProps} />
              <YAxis unit=' s' {...axisProps} />
              <Tooltip
                cursor={{ fill: 'var(--muted)', opacity: 0.5 }}
                content={<ChartTooltip rows={[['seconds', 'Seconds (best of 2)', 'var(--viz-method)'], ['transactions', 'Clean transactions', null]]} format={(k, v) => (k === 'seconds' ? `${v.toFixed(1)} s` : fmtInt(v))} />}
              />
              <Bar isAnimationActive={false} dataKey='seconds' fill='var(--viz-method)' radius={[4, 4, 0, 0]} barSize={32}>
                <LabelList dataKey='seconds' position='top' formatter={(v) => `${Number(v).toFixed(1)}s`} className='fill-foreground text-[11px]' />
              </Bar>
            </BarChart>
          )}
        </ResponsiveContainer>
      </CardContent>
    </Card>
  )
}

function Coverage({ rows }: { rows: PatternCoverage }) {
  const found = rows.filter((r) => r.cycle_id).length
  return (
    <Card>
      <CardHeader>
        <CardTitle>Sanity check: labelled 2–3 hop “CYCLE” schemes</CardTitle>
        <CardDescription>
          The dataset ships {rows.length} laundering attempts of type CYCLE with at most 2–3 hops. The search (≤ 72 h) recovers {found}; each of the {rows.length - found} misses has one step that comes 73–79 h after the previous one, just outside the widest window.
        </CardDescription>
      </CardHeader>
      <CardContent className='overflow-x-auto'>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Scheme #</TableHead>
              <TableHead>Description</TableHead>
              <TableHead className='text-end'>Transactions</TableHead>
              <TableHead>All in clean data</TableHead>
              <TableHead>Found as</TableHead>
              <TableHead className='text-end'>Largest gap</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.pattern_id}>
                <TableCell className='tabular-nums'>{r.pattern_id}</TableCell>
                <TableCell>{r.pattern_desc}</TableCell>
                <TableCell className='text-end tabular-nums'>{r.n_tx}</TableCell>
                <TableCell>{r.complete ? 'yes' : 'no'}</TableCell>
                <TableCell>{r.cycle_id ? <CycleLink id={r.cycle_id} /> : <span className='text-muted-foreground'>not found</span>}</TableCell>
                <TableCell className='text-end tabular-nums'>{r.max_gap_h !== null ? `${r.max_gap_h.toFixed(1)} h` : '–'}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </CardContent>
    </Card>
  )
}
