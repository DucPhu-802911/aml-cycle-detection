import { useMemo, useState } from 'react'
import { Check, Clock, Eye, RotateCcw, ShieldAlert, X } from 'lucide-react'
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
import {
  type Alerts as AlertsT,
  type SimPoolRow,
  useApi,
} from '@/lib/api'
import {
  DEFAULT_RISK_MODE,
  RISK_MODE_LABEL,
  type RiskMode,
  getAccountCycles,
  getRepeatPoints,
  getRiskScore,
  rankQueue,
} from '@/lib/risk'
import { fmtAmount, fmtHours, fmtInt, fmtPct, fmtUsd } from '@/lib/format'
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
import { ConfirmDialog } from '@/components/confirm-dialog'
import {
  AccountLink,
  CycleLink,
  DateTime,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Legend,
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

/** Point-in-time = repeat rule counts only cycles that already closed (end_ts <= t) in the trailing 7 days. */
type Mode = RiskMode
const MODE_LABEL = RISK_MODE_LABEL
const score = getRiskScore
const accCycles = getAccountCycles
const ptsRepeat = getRepeatPoints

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

export function Body({ d }: { d: AlertsT }) {
  const { alertStatus, setAlertStatus, resetAlerts } = useAppStore()
  const hasPit = d.rows.some((r) => r.risk_score_pit !== undefined)
  const [modeState, setMode] = useState<Mode>(DEFAULT_RISK_MODE)
  const mode: Mode = hasPit ? modeState : 'batch'
  const [filter, setFilter] = useState<AlertStatus | 'all'>('all')
  const [confirmReset, setConfirmReset] = useState(false)
  const decided = Object.keys(alertStatus).length
  const ranked = useMemo(() => rankQueue(d.rows, mode, d.limit ?? d.rows.length), [d.rows, d.limit, mode])
  const counts = useMemo(() => {
    const c: Record<AlertStatus, number> = { new: 0, reviewed: 0, suspicious: 0, dismissed: 0 }
    ranked.forEach((r) => c[alertStatus[r.cycle_id] ?? 'new']++)
    return c
  }, [ranked, alertStatus])
  /** A second click on the active decision takes it back. */
  const decide = (id: string, s: AlertStatus) => setAlertStatus(id, alertStatus[id] === s ? 'new' : s)
  const rows = ranked.filter((r) => filter === 'all' || (alertStatus[r.cycle_id] ?? 'new') === filter)
  const bands = (mode === 'pit' && d.bands_pit) || d.bands
  const p200 = d.precision_curve.find((p) => p.k === 200)

  return (
    <>
      {hasPit && (
        <div className='flex flex-wrap items-center gap-x-4 gap-y-2'>
          <div className='inline-flex flex-wrap rounded-md border p-0.5' role='group' aria-label='Risk score mode'>
            {(['pit', 'batch'] as Mode[]).map((m) => (
              <Button
                key={m}
                size='sm'
                variant={mode === m ? 'default' : 'ghost'}
                className='h-7'
                aria-pressed={mode === m}
                onClick={() => setMode(m)}
              >
                {m === 'pit' && <Clock className='size-3.5' />}
                {MODE_LABEL[m]}
              </Button>
            ))}
          </div>
          <p className='text-xs text-muted-foreground'>
            The 7-day trailing count only uses cycles that already closed (<code>end_ts &lt;= t</code>) when this cycle
            closes — no future leakage. Hold-out Precision@200:{' '}
            <b className='text-foreground'>{fmtPct(p200?.precision_at_k_pit ?? 0, 1)}</b> point-in-time vs{' '}
            {fmtPct(p200?.precision_at_k ?? 0, 1)} batch.
          </p>
        </div>
      )}

      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        {(Object.keys(STATUS) as AlertStatus[]).map((s) => (
          <button key={s} onClick={() => setFilter(filter === s ? 'all' : s)} className='text-start'>
            <Stat
              label={STATUS[s].label}
              value={fmtInt(counts[s])}
              hint={s === 'new' ? `of top ${ranked.length} (${fmtInt(d.total)} cases in total)` : 'click to filter'}
              className={cn(filter === s && 'ring-2 ring-viz-method')}
            />
          </button>
        ))}
      </div>

      <div className='grid gap-4 lg:grid-cols-5'>
        <Simulator d={d} mode={mode} />
        <Card className='lg:col-span-2'>
          <CardHeader>
            <CardTitle>Scoring rules</CardTitle>
            <CardDescription>
              Chosen on 05 Sep only; evaluated on the other 17 days. Active: {MODE_LABEL[mode]}.
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-2'>
            {d.scoring.map((s) => (
              <div key={s.rule} className='flex justify-between gap-3 text-sm'>
                <span>
                  {s.key === 'repeat' && mode === 'batch'
                    ? 'An account in this cycle is part of 4+ cycles (whole period)'
                    : s.rule}
                </span>
                <span className='font-semibold tabular-nums'>+{s.points}</span>
              </div>
            ))}
            <div className='mt-3 grid grid-cols-3 gap-2 border-t pt-3 text-center'>
              {['High', 'Medium', 'Low'].map((b) => {
                const x = bands.find((y) => y.band === b)
                return (
                  <div key={b}>
                    <div className='text-xs text-muted-foreground'>{b}</div>
                    <div className='text-lg font-bold tabular-nums'>{fmtInt(x?.cycles ?? 0)}</div>
                    <div className='text-xs text-muted-foreground'>{fmtPct(x?.precision ?? 0, 0)} laundering</div>
                  </div>
                )
              })}
            </div>
            <p className='pt-1 text-xs text-muted-foreground'>
              Band precision uses the synthetic labels — evaluation only, never an input to the score.
            </p>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2'>
          <div className='space-y-1.5'>
            <CardTitle className='flex items-center gap-2'>
              <ShieldAlert className='size-4' /> Cases {filter !== 'all' && `· ${STATUS[filter].label}`}
            </CardTitle>
            <CardDescription>
              Top {ranked.length} by {mode === 'pit' ? 'point-in-time' : 'batch'} risk score, then by{' '}
              {mode === 'pit' ? 'batch' : 'point-in-time'} score, then by the time the cycle closed.
            </CardDescription>
          </div>
          <Button variant='ghost' size='sm' disabled={!decided} onClick={() => setConfirmReset(true)}>
            <RotateCcw className='size-4' /> Reset decisions
          </Button>
          <ConfirmDialog
            open={confirmReset}
            onOpenChange={setConfirmReset}
            title='Reset all decisions?'
            desc={`This clears ${fmtInt(decided)} decision${decided === 1 ? '' : 's'} stored in this browser. To undo one decision only, click its button again.`}
            confirmText='Reset all'
            destructive
            handleConfirm={() => { resetAlerts(); setFilter('all'); setConfirmReset(false) }}
          />
        </CardHeader>
        <CardContent className='overflow-x-auto'>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>#</TableHead>
                <TableHead>Case</TableHead>
                <TableHead className='whitespace-normal'>{mode === 'pit' ? 'Risk (PIT 7d)' : 'Risk (Batch)'}</TableHead>
                <TableHead>Why</TableHead>
                <TableHead>Origin</TableHead>
                <TableHead>Closed</TableHead>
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
                  ptsRepeat(r, mode) && `repeat (${accCycles(r, mode)}${mode === 'pit' ? ' in 7d' : ''})`,
                  r.pts_ach && 'ACH',
                  r.pts_three_hops && '3 hops',
                  r.pts_fast && `fast (${fmtHours(r.duration_h)})`,
                ].filter(Boolean)
                return (
                  <TableRow key={r.cycle_id} className={cn(st === 'dismissed' && 'opacity-50')}>
                    <TableCell className='text-muted-foreground tabular-nums'>{ranked.indexOf(r) + 1}</TableCell>
                    <TableCell><CycleLink id={r.cycle_id} /></TableCell>
                    <TableCell><RiskBadge score={score(r, mode)} /></TableCell>
                    <TableCell className='min-w-24 text-xs whitespace-normal text-muted-foreground'>{why.join(' · ') || '–'}</TableCell>
                    <TableCell><AccountLink id={r.origin} /></TableCell>
                    <TableCell className='text-xs tabular-nums' title={`Started ${r.start_ts}`}>
                      <DateTime value={r.end_ts} />
                    </TableCell>
                    <TableCell className='text-end whitespace-nowrap tabular-nums'>
                      {fmtAmount(r.amount_out, r.currency_out)}
                      {r.amount_usd !== undefined && r.currency_out !== 'US Dollar' && (
                        <div className='text-xs text-muted-foreground'>≈ {fmtUsd(r.amount_usd)}</div>
                      )}
                    </TableCell>
                    <TableCell className={cn('text-sm', STATUS[st].cls)}>{STATUS[st].label}</TableCell>
                    <TableCell>
                      <div className='flex gap-1'>
                        <Decision icon={<Eye className='size-3.5' />} label='Reviewed' active={st === 'reviewed'} onClick={() => decide(r.cycle_id, 'reviewed')} />
                        <Decision icon={<Check className='size-3.5' />} label='Suspicious' active={st === 'suspicious'} onClick={() => decide(r.cycle_id, 'suspicious')} />
                        <Decision icon={<X className='size-3.5' />} label='Dismiss' active={st === 'dismissed'} onClick={() => decide(r.cycle_id, 'dismissed')} />
                      </div>
                    </TableCell>
                    <TableCell><LabelBadge laundering={r.is_laundering} /></TableCell>
                  </TableRow>
                )
              })}
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={10} className='py-10 text-center text-muted-foreground'>
                    No case has this status.
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </>
  )
}

function Decision({ icon, label, active, onClick }: { icon: React.ReactNode; label: string; active: boolean; onClick: () => void }) {
  return (
    <Button variant={active ? 'default' : 'outline'} size='icon' className='size-7' onClick={onClick} title={active ? `${label} — click again to undo` : label} aria-label={label} aria-pressed={active}>
      {icon}
    </Button>
  )
}

/* ---------------- What-if simulator ---------------- */

type Weights = { rep: number; ach: number; h3: number; fast: number }
const DEFAULT_W: Weights = { rep: 45, ach: 30, h3: 15, fast: 10 }
const W_LABEL: [keyof Weights, string][] = [
  ['rep', 'Repeat ≥4'],
  ['ach', 'ACH'],
  ['h3', '3-hop'],
  ['fast', 'Fast <8h'],
]

/** Rank the pool by the weighted score (stable on pool order, which reproduces the API ranking). */
function rankPool(pool: SimPoolRow[], w: Weights, m: Mode) {
  const s = (r: SimPoolRow) => w.rep * (m === 'pit' ? r.rep_pit : r.rep_batch) + w.ach * r.ach + w.h3 * r.h3 + w.fast * r.fast
  return [...pool].sort((a, b) => s(b) - s(a))
}

/**
 * Prefix sums of laundering hits and laundering USD along a ranking. Cases share transactions, so each
 * labelled transaction adds its USD only with the first case that contains it.
 */
function prefix(ranked: SimPoolRow[], txUsd: number[] | undefined) {
  const hits = [0]
  const usd = [0]
  const seen = new Set<number>()
  ranked.forEach((r, i) => {
    hits.push(hits[i] + r.laund)
    let sum = usd[i]
    for (const t of r.tx ?? []) {
      if (seen.has(t)) continue
      seen.add(t)
      sum += txUsd?.[t] ?? 0
    }
    usd.push(sum)
  })
  return { hits, usd }
}

/** Business view: with a fixed review capacity and chosen rule weights, what does ranking find? */
function Simulator({ d, mode }: { d: AlertsT; mode: Mode }) {
  const curve = d.precision_curve
  const pool = d.sim_pool?.length ? d.sim_pool : null
  const txUsd = d.sim_tx_usd
  const hasPitCurve = curve.some((p) => p.precision_at_k_pit !== undefined)
  const maxK = pool?.length ?? curve[curve.length - 1]?.k ?? 100
  const [k, setK] = useState(Math.min(200, maxK))
  const [minutesText, setMinutesText] = useState('20')
  const minutes = Number(minutesText) >= 1 ? Number(minutesText) : null
  const [w, setW] = useState<Weights>(DEFAULT_W)
  const isDefault = W_LABEL.every(([key]) => w[key] === DEFAULT_W[key])

  const sim = useMemo(() => {
    if (!pool) return null
    const pit = prefix(rankPool(pool, w, 'pit'), txUsd)
    const batch = prefix(rankPool(pool, w, 'batch'), txUsd)
    const base = pit.hits[pool.length] / pool.length
    const chart = curve.map((p) => ({
      k: p.k,
      base,
      pit: pit.hits[Math.min(p.k, pool.length)] / Math.min(p.k, pool.length),
      batch: batch.hits[Math.min(p.k, pool.length)] / Math.min(p.k, pool.length),
    }))
    return { pit, batch, base, chart }
  }, [pool, txUsd, w, curve])

  // KPI values: live from the pool, else nearest published curve point
  let kk: number, precision: number, base: number, usd: number | null
  let chart: { k: number; base: number; pit?: number; batch: number }[]
  if (sim) {
    kk = Math.max(1, Math.min(k, maxK))
    const p = mode === 'pit' ? sim.pit : sim.batch
    precision = p.hits[kk] / kk
    usd = txUsd ? p.usd[kk] : null // an older API does not send the transactions
    base = sim.base
    chart = sim.chart
  } else {
    const point = curve.reduce((best, p) => (Math.abs(p.k - k) < Math.abs(best.k - k) ? p : best), curve[0])
    kk = point.k
    precision = (mode === 'pit' ? point.precision_at_k_pit : undefined) ?? point.precision_at_k
    usd = null
    base = point.base
    chart = curve.map((p) => ({ k: p.k, base: p.base, pit: p.precision_at_k_pit, batch: p.precision_at_k }))
  }
  const hits = Math.round(precision * kk)
  const random = Math.round(base * kk)
  const hours = minutes === null ? null : (kk * minutes) / 60
  const showPit = sim !== null || hasPitCurve

  return (
    <Card className='lg:col-span-3'>
      <CardHeader className='flex flex-row flex-wrap items-start justify-between gap-2'>
        <div className='space-y-1.5'>
          <CardTitle>What-if risk & capacity simulator</CardTitle>
          <CardDescription>
            Re-rank all {fmtInt(maxK)} hold-out cases live with your own rule weights and review budget. Default
            weights reproduce the published ranking.
          </CardDescription>
        </div>
        {pool && (
          <Button variant='ghost' size='sm' onClick={() => setW(DEFAULT_W)} disabled={isDefault}>
            <RotateCcw className='size-4' /> Reset weights
          </Button>
        )}
      </CardHeader>
      <CardContent className='space-y-4'>
        <div className='flex flex-wrap items-center gap-x-6 gap-y-2 text-sm'>
          <label className='flex items-center gap-2'>
            Review the top
            <input type='range' min={10} max={Math.ceil(maxK / 10) * 10} step={10} value={Math.min(k, maxK)} onChange={(e) => setK(Number(e.target.value))} className='w-36 accent-[var(--viz-method)]' aria-label='Review capacity K' />
            <b className='w-12 tabular-nums'>{fmtInt(kk)}</b> cases
          </label>
          <label className='flex items-center gap-2'>
            at
            <Input type='number' min={1} value={minutesText} onChange={(e) => setMinutesText(e.target.value)} onBlur={() => minutes === null && setMinutesText('20')} aria-label='Minutes per case' className='h-8 w-16' />
            min each
          </label>
        </div>

        {pool && (
          <div className='grid grid-cols-2 gap-x-6 gap-y-2 rounded-md border bg-muted/30 p-3 sm:grid-cols-4'>
            {W_LABEL.map(([key, label]) => (
              <label key={key} className='space-y-1 text-xs'>
                <span className='flex justify-between text-muted-foreground'>
                  {label}
                  <b className={cn('tabular-nums', w[key] !== DEFAULT_W[key] ? 'text-viz-method' : 'text-foreground')}>+{w[key]}</b>
                </span>
                <input
                  type='range'
                  min={0}
                  max={100}
                  step={5}
                  value={w[key]}
                  onChange={(e) => setW({ ...w, [key]: Number(e.target.value) })}
                  className='w-full accent-[var(--viz-method)]'
                  aria-label={`${label} weight`}
                />
              </label>
            ))}
          </div>
        )}

        <div className='grid grid-cols-2 gap-2 text-center lg:grid-cols-4'>
          <Kpi value={fmtInt(hits)} label={`laundering cases found (Precision@K ${fmtPct(precision, 0)})`} accent />
          <Kpi value={fmtInt(random)} label={`if reviewed in random order (${fmtPct(base, 0)}) · ${random ? `${(hits / random).toFixed(1)}×` : '–'} lift`} />
          <Kpi value={usd === null ? '–' : fmtUsd(usd)} label='approx. USD laundering captured (each transaction counted once)' />
          <Kpi value={hours === null ? '–' : `${hours.toFixed(0)} h`} label={`analyst workload${hours === null ? '' : ` (${(hours / 8).toFixed(1)} days)`}`} />
        </div>

        <div className='space-y-2'>
          <Legend
            items={[
              ...(showPit ? [{ label: 'Point-in-Time (7d)', color: 'var(--viz-method)' }] : []),
              { label: 'Whole-period batch', color: showPit ? 'var(--viz-baseline)' : 'var(--viz-method)', dashed: showPit },
            ]}
          />
          <ResponsiveContainer width='100%' height={190}>
            <LineChart data={chart} margin={{ left: -6, right: 16, top: 6 }}>
              <CartesianGrid {...gridProps} />
              <XAxis dataKey='k' type='number' scale='log' domain={[10, maxK]} ticks={[10, 25, 50, 100, 200, 400, 1000].filter((t) => t <= maxK)} {...axisProps} />
              <YAxis domain={[0, 1]} tickFormatter={(v) => fmtPct(v, 0)} {...axisProps} />
              <ReferenceLine y={base} stroke='var(--viz-axis)' strokeDasharray='4 4' label={{ value: 'random order', position: 'insideTopRight', fontSize: 10, fill: 'var(--viz-ink-2)' }} />
              <ReferenceLine x={kk} stroke='var(--foreground)' strokeOpacity={0.3} />
              <Tooltip
                content={
                  <ChartTooltip
                    pct
                    labelPrefix='top '
                    rows={[
                      ...(showPit ? ([['pit', 'Point-in-Time (7d)', 'var(--viz-method)']] as [string, string, string][]) : []),
                      ['batch', 'Whole-period batch', showPit ? 'var(--viz-baseline)' : 'var(--viz-method)'],
                    ]}
                  />
                }
              />
              {showPit && (
                <Line isAnimationActive={false} dataKey='pit' stroke='var(--viz-method)' strokeWidth={2} dot={{ r: 3 }} activeDot={{ r: 5 }} />
              )}
              <Line
                isAnimationActive={false}
                dataKey='batch'
                stroke={showPit ? 'var(--viz-baseline)' : 'var(--viz-method)'}
                strokeWidth={2}
                strokeDasharray={showPit ? '5 4' : undefined}
                dot={{ r: showPit ? 2 : 3 }}
                activeDot={{ r: 5 }}
              />
            </LineChart>
          </ResponsiveContainer>
          {!pool && (
            <p className='text-xs text-muted-foreground'>
              Weight sliders and USD need the API&apos;s <code>sim_pool</code>; showing the published curve instead.
            </p>
          )}
        </div>
      </CardContent>
    </Card>
  )
}

function Kpi({ value, label, accent }: { value: React.ReactNode; label: string; accent?: boolean }) {
  return (
    <div className={cn('rounded-md border p-2', accent && 'border-viz-method/50')}>
      <div className={cn('text-xl font-bold tabular-nums', accent && 'text-viz-method')}>{value}</div>
      <div className='text-xs text-muted-foreground'>{label}</div>
    </div>
  )
}
