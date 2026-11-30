import { useMemo, useState } from 'react'
import { Check, Eye, RotateCcw, ShieldAlert, X } from 'lucide-react'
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
import { type Alerts as AlertsT, useApi } from '@/lib/api'
import { fmtAmount, fmtHours, fmtInt, fmtPct } from '@/lib/format'
import { cn } from '@/lib/utils'
import { type AlertStatus, useAppStore } from '@/stores/app-store'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { ChartTooltip, axisProps, gridProps } from '@/components/chart-kit'
import {
  AccountLink,
  CycleLink,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Loading,
  Page,
  RiskBadge,
  SnapshotNote,
  Stat,
} from '@/components/shared'

const STATUS: Record<AlertStatus, { label: string; cls: string }> = {
  new: { label: 'New', cls: 'text-muted-foreground' },
  reviewed: { label: 'Reviewed', cls: 'text-foreground' },
  suspicious: { label: 'Suspicious', cls: 'text-status-critical' },
  dismissed: { label: 'Dismissed', cls: 'text-muted-foreground line-through' },
}

export function Alerts() {
  const q = useApi<AlertsT>('/api/alerts?window=24&limit=300')
  return (
    <Page
      title='Alert queue'
      description='How the rule would be used by an AML team: every cycle (≤ 24 h per step) becomes a case, ranked by an explainable, label-free risk score. Mark cases as you review them — decisions are stored in your browser only.'
      actions={<LabelToggle />}
    >
      <SnapshotNote show={q.usingSnapshot} />
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && <ErrorBox error={q.error} />}
      {q.data && <Body d={q.data} />}
    </Page>
  )
}

function Body({ d }: { d: AlertsT }) {
  const { alertStatus, setAlertStatus, resetAlerts } = useAppStore()
  const [filter, setFilter] = useState<AlertStatus | 'all'>('all')
  const counts = useMemo(() => {
    const c: Record<AlertStatus, number> = { new: 0, reviewed: 0, suspicious: 0, dismissed: 0 }
    d.rows.forEach((r) => c[alertStatus[r.cycle_id] ?? 'new']++)
    return c
  }, [d.rows, alertStatus])
  const rows = d.rows.filter((r) => filter === 'all' || (alertStatus[r.cycle_id] ?? 'new') === filter)

  return (
    <>
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        {(Object.keys(STATUS) as AlertStatus[]).map((s) => (
          <button key={s} onClick={() => setFilter(filter === s ? 'all' : s)} className='text-start'>
            <Stat
              label={STATUS[s].label}
              value={fmtInt(counts[s])}
              hint={s === 'new' ? `of top ${d.rows.length} (${fmtInt(d.total)} cases in total)` : 'click to filter'}
              className={cn(filter === s && 'ring-2 ring-viz-method')}
            />
          </button>
        ))}
      </div>

      <div className='grid gap-4 lg:grid-cols-5'>
        <Workload d={d} />
        <Card className='lg:col-span-2'>
          <CardHeader>
            <CardTitle>Scoring rules</CardTitle>
            <CardDescription>Chosen on 05 Sep only; evaluated on the other 17 days.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-2'>
            {d.scoring.map((s) => (
              <div key={s.rule} className='flex justify-between gap-3 text-sm'>
                <span>{s.rule}</span>
                <span className='font-semibold tabular-nums'>+{s.points}</span>
              </div>
            ))}
            <div className='mt-3 grid grid-cols-3 gap-2 border-t pt-3 text-center'>
              {['High', 'Medium', 'Low'].map((b) => {
                const x = d.bands.find((y) => y.band === b)
                return (
                  <div key={b}>
                    <div className='text-xs text-muted-foreground'>{b}</div>
                    <div className='text-lg font-bold tabular-nums'>{fmtInt(x?.cycles ?? 0)}</div>
                    <div className='text-xs text-muted-foreground'>{fmtPct(x?.precision ?? 0, 0)} laundering</div>
                  </div>
                )
              })}
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2'>
          <div className='space-y-1.5'>
            <CardTitle className='flex items-center gap-2'>
              <ShieldAlert className='size-4' /> Cases {filter !== 'all' && `· ${STATUS[filter].label}`}
            </CardTitle>
            <CardDescription>Top {d.rows.length} by risk score, then by time.</CardDescription>
          </div>
          <Button variant='ghost' size='sm' onClick={resetAlerts}>
            <RotateCcw className='size-4' /> Reset decisions
          </Button>
        </CardHeader>
        <CardContent className='overflow-x-auto'>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>#</TableHead>
                <TableHead>Case</TableHead>
                <TableHead>Risk</TableHead>
                <TableHead>Why</TableHead>
                <TableHead>Origin</TableHead>
                <TableHead>Start</TableHead>
                <TableHead className='text-end'>Amount</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Decision</TableHead>
                <TableHead>Truth</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => {
                const st = alertStatus[r.cycle_id] ?? 'new'
                const why = [
                  r.pts_repeat && `repeat (${r.account_cycles})`,
                  r.pts_ach && 'ACH',
                  r.pts_three_hops && '3 hops',
                  r.pts_fast && `fast (${fmtHours(r.duration_h)})`,
                ].filter(Boolean)
                return (
                  <TableRow key={r.cycle_id} className={cn(st === 'dismissed' && 'opacity-50')}>
                    <TableCell className='text-muted-foreground tabular-nums'>{d.rows.indexOf(r) + 1}</TableCell>
                    <TableCell><CycleLink id={r.cycle_id} /></TableCell>
                    <TableCell><RiskBadge score={r.risk_score} /></TableCell>
                    <TableCell className='text-xs text-muted-foreground'>{why.join(' · ') || '–'}</TableCell>
                    <TableCell><AccountLink id={r.origin} /></TableCell>
                    <TableCell className='text-xs whitespace-nowrap tabular-nums'>{r.start_ts}</TableCell>
                    <TableCell className='text-end whitespace-nowrap tabular-nums'>{fmtAmount(r.amount_out, r.currency_out)}</TableCell>
                    <TableCell className={cn('text-sm', STATUS[st].cls)}>{STATUS[st].label}</TableCell>
                    <TableCell>
                      <div className='flex gap-1'>
                        <Decision icon={<Eye className='size-3.5' />} label='Reviewed' active={st === 'reviewed'} onClick={() => setAlertStatus(r.cycle_id, 'reviewed')} />
                        <Decision icon={<Check className='size-3.5' />} label='Suspicious' active={st === 'suspicious'} onClick={() => setAlertStatus(r.cycle_id, 'suspicious')} />
                        <Decision icon={<X className='size-3.5' />} label='Dismiss' active={st === 'dismissed'} onClick={() => setAlertStatus(r.cycle_id, 'dismissed')} />
                      </div>
                    </TableCell>
                    <TableCell><LabelBadge laundering={r.is_laundering} /></TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </>
  )
}

function Decision({ icon, label, active, onClick }: { icon: React.ReactNode; label: string; active: boolean; onClick: () => void }) {
  return (
    <Button variant={active ? 'default' : 'outline'} size='icon' className='size-7' onClick={onClick} title={label} aria-label={label}>
      {icon}
    </Button>
  )
}

/** Business view: with a fixed review capacity, how many laundering cases does ranking find? */
function Workload({ d }: { d: AlertsT }) {
  const curve = d.precision_curve
  const maxK = curve[curve.length - 1]?.k ?? 100
  const [k, setK] = useState(200)
  const [minutes, setMinutes] = useState(20)
  const point = curve.reduce((best, p) => (Math.abs(p.k - k) < Math.abs(best.k - k) ? p : best), curve[0])
  const base = curve[0]?.base ?? 0
  const hits = Math.round(point.precision_at_k * point.k)
  const random = Math.round(base * point.k)
  const hours = (point.k * minutes) / 60

  return (
    <Card className='lg:col-span-3'>
      <CardHeader>
        <CardTitle>Review capacity vs cases found</CardTitle>
        <CardDescription>Precision of the top-k ranked cases on the 17 hold-out days, vs reviewing cases in random order.</CardDescription>
      </CardHeader>
      <CardContent className='space-y-4'>
        <div className='flex flex-wrap items-center gap-x-6 gap-y-2 text-sm'>
          <label className='flex items-center gap-2'>
            Review the top
            <input type='range' min={10} max={maxK} step={10} value={k} onChange={(e) => setK(Number(e.target.value))} className='w-36 accent-[var(--viz-method)]' />
            <b className='w-10 tabular-nums'>{point.k}</b> cases
          </label>
          <label className='flex items-center gap-2'>
            at
            <Input type='number' min={1} value={minutes} onChange={(e) => setMinutes(Math.max(1, Number(e.target.value)))} className='h-8 w-16' />
            min each
          </label>
        </div>
        <div className='grid grid-cols-3 gap-2 text-center'>
          <div className='rounded-md border p-2'>
            <div className='text-xl font-bold tabular-nums'>{fmtInt(hits)}</div>
            <div className='text-xs text-muted-foreground'>laundering cases found ({fmtPct(point.precision_at_k, 0)})</div>
          </div>
          <div className='rounded-md border p-2'>
            <div className='text-xl font-bold tabular-nums'>{fmtInt(random)}</div>
            <div className='text-xs text-muted-foreground'>if reviewed in random order ({fmtPct(base, 0)})</div>
          </div>
          <div className='rounded-md border p-2'>
            <div className='text-xl font-bold tabular-nums'>{hours.toFixed(0)} h</div>
            <div className='text-xs text-muted-foreground'>analyst time ({(hours / 8).toFixed(1)} days)</div>
          </div>
        </div>
        <ResponsiveContainer width='100%' height={170}>
          <LineChart data={curve} margin={{ left: -6, right: 16, top: 6 }}>
            <CartesianGrid {...gridProps} />
            <XAxis dataKey='k' type='number' scale='log' domain={[10, maxK]} ticks={[10, 25, 50, 100, 200, 400, 1000].filter((t) => t <= maxK)} {...axisProps} />
            <YAxis domain={[0, 1]} tickFormatter={(v) => fmtPct(v, 0)} {...axisProps} />
            <ReferenceLine y={base} stroke='var(--viz-axis)' strokeDasharray='4 4' label={{ value: 'random order', position: 'insideTopRight', fontSize: 10, fill: 'var(--viz-ink-2)' }} />
            <ReferenceLine x={point.k} stroke='var(--foreground)' strokeOpacity={0.3} />
            <Tooltip content={<ChartTooltip pct labelPrefix='top ' rows={[['precision_at_k', 'Precision@k', 'var(--viz-method)']]} />} />
            <Line isAnimationActive={false} dataKey='precision_at_k' stroke='var(--viz-method)' strokeWidth={2} dot={{ r: 3 }} activeDot={{ r: 5 }} />
          </LineChart>
        </ResponsiveContainer>
      </CardContent>
    </Card>
  )
}
