import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { type Overview, type WindowMetrics, buildPath, useApi } from '@/lib/api'
import { fmtInt, fmtPct, fmtX } from '@/lib/format'
import { useAppStore } from '@/stores/app-store'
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
import { ErrorBox, Legend, Loading, Page, SnapshotNote, Stat, WindowSlider, useDebounced } from '@/components/shared'
import { Results } from './results'

export function Sensitivity() {
  const { windowHours, setWindowHours } = useAppStore()
  const w = useDebounced(windowHours)
  const s = useApi<WindowMetrics[]>('/api/sensitivity')
  const live = useApi<Overview>(buildPath('/api/overview', { window: w }))
  const m = live.data?.metrics

  return (
    <Page
      title='Window sensitivity'
      description='How far apart may two steps of a round trip be? A short window gives few, very precise alerts; a long one catches more laundering but buries it in noise. Move the slider and the API recomputes the figures.'
      actions={<WindowSlider value={windowHours} onChange={setWindowHours} />}
    >
      <SnapshotNote show={s.usingSnapshot} />
      {m && (
        <div className='grid grid-cols-2 gap-3 sm:gap-5.5 lg:grid-cols-4'>
          <Stat label={`Alerts at ≤ ${m.window_hours} h`} value={fmtInt(m.flagged)} hint={`transactions inside ${fmtInt(m.cycles2 + m.cycles3)} cycles`} />
          <Stat label='Precision' value={fmtPct(m.precision)} hint={`baseline with same budget: ${fmtPct(m.baseline_precision)} (${fmtX(m.vs_baseline)})`} />
          <Stat label='Recall' value={fmtPct(m.recall)} hint={`${fmtInt(m.true_pos)} laundering transactions caught`} />
          <Stat label='Lift over random' value={`${fmtInt(m.lift)}×`} hint='precision ÷ base rate (0.11%)' />
        </div>
      )}
      {!s.data && s.isLoading && <Loading />}
      {!s.data && s.isError && <ErrorBox error={s.error} />}
      {s.data && <Charts rows={s.data} w={windowHours} />}
      {live.data && <Results d={live.data} />}
    </Page>
  )
}

function Charts({ rows, w }: { rows: WindowMetrics[]; w: number }) {
  const data = rows.map((r) => ({
    h: r.window_hours,
    precision: r.precision,
    baseline: r.baseline_precision,
    recall: r.recall,
    flagged: r.flagged,
    cycles2: r.cycles2,
    cycles3: r.cycles3,
  }))
  const last = data[data.length - 1]
  return (
    <>
      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
        <Card>
          <CardHeader>
            <CardTitle>Precision: cycle rule vs baseline</CardTitle>
            <CardDescription>Same number of alerts for both methods at every window.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-2'>
            <Legend items={[{ label: 'Cycle rule', color: 'var(--viz-method)' }, { label: 'Largest amounts (baseline)', color: 'var(--viz-baseline)' }]} />
            <ResponsiveContainer width='100%' height={280}>
              <LineChart data={data} margin={{ left: -6, right: 56, top: 10 }}>
                <CartesianGrid {...gridProps} />
                <XAxis dataKey='h' type='number' domain={[1, 72]} ticks={[1, 12, 24, 36, 48, 60, 72]} unit=' h' {...axisProps} />
                <YAxis tickFormatter={(v) => fmtPct(v, 0)} {...axisProps} />
                <ReferenceLine x={w} stroke='var(--foreground)' strokeOpacity={0.3} />
                <Tooltip
                  content={<ChartTooltip pct labelPrefix='≤ ' labelSuffix=' h' rows={[['precision', 'Cycle rule', 'var(--viz-method)'], ['baseline', 'Baseline', 'var(--viz-baseline)']]} />}
                />
                <Line isAnimationActive={false} dataKey='precision' stroke='var(--viz-method)' strokeWidth={2} dot={false} activeDot={{ r: 5 }}
                  label={(p: { index?: number; x?: number | string; y?: number | string }) => p.index === data.length - 1 ? <text x={Number(p.x ?? 0) + 6} y={Number(p.y ?? 0)} dy={4} className='fill-foreground text-[11px]'>{fmtPct(last.precision)}</text> : <g />} />
                <Line isAnimationActive={false} dataKey='baseline' stroke='var(--viz-baseline)' strokeWidth={2} dot={false} activeDot={{ r: 5 }}
                  label={(p: { index?: number; x?: number | string; y?: number | string }) => p.index === data.length - 1 ? <text x={Number(p.x ?? 0) + 6} y={Number(p.y ?? 0)} dy={4} className='fill-foreground text-[11px]'>{fmtPct(last.baseline)}</text> : <g />} />
              </LineChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Recall: share of laundering caught</CardTitle>
            <CardDescription>Wider windows reach more laundering transactions.</CardDescription>
          </CardHeader>
          <CardContent>
            <ResponsiveContainer width='100%' height={300}>
              <LineChart data={data} margin={{ left: -6, right: 24, top: 10 }}>
                <CartesianGrid {...gridProps} />
                <XAxis dataKey='h' type='number' domain={[1, 72]} ticks={[1, 12, 24, 36, 48, 60, 72]} unit=' h' {...axisProps} />
                <YAxis tickFormatter={(v) => fmtPct(v, 0)} {...axisProps} />
                <ReferenceLine x={w} stroke='var(--foreground)' strokeOpacity={0.3} />
                <Tooltip content={<ChartTooltip pct labelPrefix='≤ ' labelSuffix=' h' rows={[['recall', 'Recall', 'var(--viz-method)']]} />} />
                <Line isAnimationActive={false} dataKey='recall' stroke='var(--viz-method)' strokeWidth={2} dot={false} activeDot={{ r: 5 }} />
              </LineChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
      </div>
      <Card>
        <CardHeader>
          <CardTitle>All windows</CardTitle>
          <CardDescription>The course project fixed 24 h on the development day (05 Sep); the other rows show what that choice trades away.</CardDescription>
        </CardHeader>
        <CardContent className='overflow-x-auto'>
          <Table>
            <TableHeader>
              <TableRow>
                {['Window', '2-hop cycles', '3-hop cycles', 'Alerts (tx)', 'Precision', 'Baseline precision', 'vs baseline', 'Recall'].map((h) => (
                  <TableHead key={h} className={h === 'Window' ? '' : 'text-end'}>{h}</TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.window_hours} className={r.window_hours === 24 ? 'bg-muted/50 font-medium' : ''}>
                  <TableCell>≤ {r.window_hours} h{r.window_hours === 24 && ' (default)'}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtInt(r.cycles2)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtInt(r.cycles3)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtInt(r.flagged)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtPct(r.precision)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtPct(r.baseline_precision)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtX(r.vs_baseline)}</TableCell>
                  <TableCell className='text-end tabular-nums'>{fmtPct(r.recall)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </>
  )
}
