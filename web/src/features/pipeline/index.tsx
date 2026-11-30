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
      <Architecture />
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && <ErrorBox error={q.error} />}
      {q.data && <Body d={q.data} />}
      {cov.data && <Coverage rows={cov.data} />}
    </Page>
  )
}

function Architecture() {
  const steps = [
    ['HI-Small CSV', '5.08 M transactions · 476 MB', 'raw'],
    ['PySpark batch', 'clean 6 layers · self-join 2–3 hops · baseline', 'spark'],
    ['Parquet', '9 small tables · ~3 MB', 'store'],
    ['DuckDB marts', 'cycle features · risk score', 'store'],
    ['FastAPI', 'SQL on DuckDB in memory', 'api'],
    ['React (shadcn/ui)', 'this dashboard', 'web'],
  ]
  return (
    <Card>
      <CardHeader>
        <CardTitle>Architecture</CardTitle>
      </CardHeader>
      <CardContent>
        <ol className='flex flex-col gap-2 lg:flex-row lg:items-stretch'>
          {steps.map(([t, s], i) => (
            <li key={t} className='flex items-center gap-2 lg:flex-1'>
              <div className='flex-1 rounded-lg border bg-muted/30 p-3'>
                <div className='text-sm font-semibold'>{t}</div>
                <div className='text-xs text-muted-foreground'>{s}</div>
              </div>
              {i < steps.length - 1 && <span className='text-muted-foreground max-lg:rotate-90'>→</span>}
            </li>
          ))}
        </ol>
        <p className='mt-3 text-xs text-muted-foreground'>
          Batch side (left of Parquet) runs on a laptop or VM; serving side runs on Render. The Spark job never runs per request.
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
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Stat label='End-to-end batch run' value={`${d.runtime.total_s.toFixed(0)} s`} hint={`Spark ${d.runtime.spark} · ${d.runtime.cores} cores · driver ${d.runtime.driver_memory}`} />
        <Stat label='2-step paths joined' value={fmtInt(d.cycle_search.paths2)} hint={`at ≤ ${d.params.max_window_hours} h, searched once; smaller windows are filters`} />
        <Stat label='Caching speed-up' value={cacheGain ? `${cacheGain.toFixed(1)}×` : '–'} hint='cached clean edges vs recomputing from CSV' />
        <Stat label='Partition tuning' value={partGain ? `${partGain.toFixed(1)}×` : '–'} hint='best vs worst spark.sql.shuffle.partitions' />
      </div>

      <div className='grid gap-4 lg:grid-cols-2'>
        <Card>
          <CardHeader>
            <CardTitle>Cleaning funnel</CardTitle>
            <CardDescription>Row count reconciled after every layer; laundering rows tracked to show what each rule costs.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            {f.map((x, i) => (
              <div key={x.layer} className='space-y-1'>
                <div className='flex justify-between text-sm'>
                  <span>{x.layer}</span>
                  <span className='tabular-nums'>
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
            <div className='border-t pt-3 text-xs text-muted-foreground'>
              Stage timings:{' '}
              {Object.entries(d.runtime.timings_s).map(([k, v]) => `${k.replace('_', ' ')} ${v}s`).join(' · ')}
            </div>
          </CardContent>
        </Card>
      </div>

      {b.scaling && (
        <div className='grid gap-4 lg:grid-cols-3'>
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
