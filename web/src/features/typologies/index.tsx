import { useState } from 'react'
import { DollarSign, Layers, Target, TrendingUp } from 'lucide-react'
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
import {
  type TypologiesResponse,
  type TypologyAlertRow,
  type TypologyCode,
  type TypologySummaryRow,
  buildPath,
  fetchApi,
  useApi,
} from '@/lib/api'
import { fmtInt, fmtPct, fmtUsd, fmtX } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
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
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Legend,
  Loading,
  Page,
  SnapshotNote,
  Stat,
  UnpublishedNote,
} from '@/components/shared'

const TYPOLOGY_LABEL: Record<TypologyCode, string> = {
  ROUND_TRIP: 'Round-trip',
  FAN_OUT: 'Fan-out',
  PASS_THROUGH: 'Pass-through',
  COMBINED: 'Combined',
}

const ORDER: TypologyCode[] = ['ROUND_TRIP', 'FAN_OUT', 'PASS_THROUGH', 'COMBINED']

export function Typologies() {
  const q = useApi<TypologiesResponse>('/api/typologies')
  return (
    <Page
      title='Multi-typology detection'
      description='Round trips are one laundering shape. Two more label-free SQL rules — fan-out structuring and gather-scatter pass-through mules — run in the same PySpark batch. Their union (deduplicated by transaction) is evaluated against the synthetic labels.'
      actions={<LabelToggle />}
    >
      <SnapshotNote show={q.usingSnapshot} />
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && <ErrorBox error={q.error} />}
      {q.data && <Body d={q.data} />}
    </Page>
  )
}

function Body({ d }: { d: TypologiesResponse }) {
  const by = Object.fromEntries(d.summary.map((s) => [s.typology, s])) as Partial<
    Record<TypologyCode, TypologySummaryRow>
  >
  const rt = by.ROUND_TRIP
  const all = by.COMBINED
  const rows = ORDER.map((t) => by[t]).filter((x): x is TypologySummaryRow => !!x)

  return (
    <>
      {all && (
        <div className='grid grid-cols-2 gap-3 sm:gap-5.5 lg:grid-cols-4'>
          <Stat
            label='Ensemble recall'
            value={
              <>
                {fmtPct(all.recall)}{' '}
                {rt && (
                  <span className='text-base font-medium text-muted-foreground'>
                    vs {fmtPct(rt.recall)}
                  </span>
                )}
              </>
            }
            hint={
              rt
                ? `${fmtX(all.recall / Math.max(rt.recall, 1e-9))} the laundering transactions caught by round-trip alone`
                : 'share of laundering transactions flagged'
            }
            icon={<TrendingUp className='size-4' />}
          />
          <Stat
            label='Ensemble precision'
            value={
              <>
                {fmtPct(all.precision)}{' '}
                <span className='text-base font-medium text-muted-foreground'>
                  vs {fmtPct(all.baseline_precision, 2)}
                </span>
              </>
            }
            hint={`${fmtX(all.vs_baseline)} the largest-amount baseline at the same alert budget`}
            icon={<Target className='size-4' />}
          />
          <Stat
            label='Combined alerts'
            value={fmtInt(all.alerts)}
            hint={`${fmtInt(all.flagged_tx)} flagged tx · ${fmtInt(all.true_pos)} laundering`}
            icon={<Layers className='size-4' />}
          />
          <Stat
            label='Approx. USD laundering captured'
            value={fmtUsd(all.amount_usd_laundering)}
            hint={`of ${fmtUsd(all.amount_usd_flagged)} flagged · FX-converted, approximate`}
            icon={<DollarSign className='size-4' />}
          />
        </div>
      )}

      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-5'>
        <Card className='min-w-0 lg:col-span-3'>
          <CardHeader>
            <CardTitle>Rule comparison</CardTitle>
            <CardDescription>
              Transaction-level precision and recall per rule. Thresholds were set
              on {d.params.dev_day} only.
            </CardDescription>
          </CardHeader>
          <CardContent className='overflow-x-auto'>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Typology</TableHead>
                  <TableHead className='text-end'>Alerts</TableHead>
                  <TableHead className='text-end whitespace-normal'>Flagged tx</TableHead>
                  <TableHead className='text-end'>Precision</TableHead>
                  <TableHead className='text-end'>Recall</TableHead>
                  <TableHead className='text-end whitespace-normal'>vs baseline</TableHead>
                  <TableHead className='text-end whitespace-normal'>USD laundering</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((r) => (
                  <TableRow key={r.typology} className={cn(r.typology === 'COMBINED' && 'bg-muted/40 font-semibold')}>
                    <TableCell>
                      <div>{TYPOLOGY_LABEL[r.typology] ?? r.typology}</div>
                      <div className='min-w-20 text-xs font-normal whitespace-normal text-muted-foreground'>{r.rule}</div>
                    </TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtInt(r.alerts)}</TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtInt(r.flagged_tx)}</TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtPct(r.precision)}</TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtPct(r.recall)}</TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtX(r.vs_baseline)}</TableCell>
                    <TableCell className='text-end tabular-nums'>{fmtUsd(r.amount_usd_laundering)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <p className='mt-3 text-xs text-muted-foreground'>
              Fan-out: ACH to ≥ {d.params.fan_out_min_peers} distinct recipients in a day. Pass-through: ACH from ≥{' '}
              {d.params.pass_through_min_in} senders and to ≥ {d.params.pass_through_min_out} recipients the same day.
              The baseline flags the same number of largest transactions.
            </p>
          </CardContent>
        </Card>
        <Card className='min-w-0 lg:col-span-2'>
          <CardHeader>
            <CardTitle>Precision & recall by rule</CardTitle>
            <CardDescription>The ensemble keeps precision while almost tripling coverage.</CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            <Legend
              items={[
                { label: 'Precision', color: 'var(--viz-method)' },
                { label: 'Recall', color: 'var(--viz-aux)' },
              ]}
            />
            <ResponsiveContainer width='100%' height={280}>
              <BarChart
                data={rows.map((r) => ({ name: TYPOLOGY_LABEL[r.typology] ?? r.typology, precision: r.precision, recall: r.recall }))}
                margin={{ left: -10, right: 8, top: 18 }}
                barGap={2}
              >
                <CartesianGrid {...gridProps} />
                <XAxis dataKey='name' {...axisProps} interval={0} />
                <YAxis width={46} tickFormatter={(v) => fmtPct(v, 0)} {...axisProps} />
                <Tooltip
                  cursor={{ fill: 'var(--muted)', opacity: 0.5 }}
                  content={
                    <ChartTooltip
                      pct
                      rows={[
                        ['precision', 'Precision', 'var(--viz-method)'],
                        ['recall', 'Recall', 'var(--viz-aux)'],
                      ]}
                    />
                  }
                />
                <Bar isAnimationActive={false} dataKey='precision' fill='var(--viz-method)' radius={[4, 4, 0, 0]} barSize={20}>
                  <LabelList dataKey='precision' position='top' formatter={(v) => fmtPct(Number(v), 0)} className='fill-foreground text-[11px]' />
                </Bar>
                <Bar isAnimationActive={false} dataKey='recall' fill='var(--viz-aux)' radius={[4, 4, 0, 0]} barSize={20}>
                  <LabelList dataKey='recall' position='top' formatter={(v) => fmtPct(Number(v), 0)} className='fill-foreground text-[11px]' />
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
      </div>

      <AlertTable
        alerts={d.alerts}
        totals={{ FAN_OUT: by.FAN_OUT?.alerts, PASS_THROUGH: by.PASS_THROUGH?.alerts }}
      />
    </>
  )
}

type Filter = 'ALL' | 'FAN_OUT' | 'PASS_THROUGH'

const ALERT_PAGE = 150

/** `alerts` is the first page of all alerts; `totals` counts every alert of a typology. */
export function AlertTable({
  alerts,
  totals = {},
}: {
  alerts: TypologyAlertRow[]
  totals?: { FAN_OUT?: number; PASS_THROUGH?: number }
}) {
  const [filter, setFilter] = useState<Filter>('ALL')
  // Every filter pages on its own: its part of the first page is the start of its own list.
  const [more, setMore] = useState<Record<Filter, TypologyAlertRow[]>>({ ALL: [], FAN_OUT: [], PASS_THROUGH: [] })
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(false)
  const first = alerts.filter((a) => filter === 'ALL' || a.typology === filter)
  const known = new Set(first.map((a) => a.alert_id))
  const rows = [...first, ...more[filter].filter((a) => !known.has(a.alert_id))]
  const count = (t: Filter): number =>
    t === 'ALL'
      ? count('FAN_OUT') + count('PASS_THROUGH')
      : (totals[t] ?? alerts.filter((a) => a.typology === t).length)
  const total = Math.max(count(filter), rows.length)

  const showMore = async () => {
    const offset = first.length + more[filter].length
    setLoading(true)
    setFailed(false)
    try {
      const d = await fetchApi<TypologiesResponse>(
        buildPath('/api/typologies', {
          typology: filter === 'ALL' ? undefined : filter,
          limit: ALERT_PAGE,
          offset,
        })
      )
      if (d.offset !== offset) throw new Error('this API cannot page')
      setMore((m) => ({ ...m, [filter]: [...m[filter], ...d.alerts] }))
    } catch {
      setFailed(true)
    } finally {
      setLoading(false)
    }
  }
  return (
    <Card>
      <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2'>
        <div className='space-y-1.5'>
          <CardTitle>Fan-out & pass-through alerts</CardTitle>
          <CardDescription>One alert per account and day, most transactions first · showing {fmtInt(rows.length)} of {fmtInt(total)}.</CardDescription>
        </div>
        <div className='flex flex-wrap gap-1'>
          {(['ALL', 'FAN_OUT', 'PASS_THROUGH'] as Filter[]).map((t) => (
            <Button key={t} size='sm' variant={filter === t ? 'default' : 'outline'} disabled={loading} onClick={() => { setFilter(t); setFailed(false) }}>
              {t === 'ALL' ? 'All' : TYPOLOGY_LABEL[t]}
              <span className='ms-1 text-xs opacity-70 tabular-nums'>{count(t)}</span>
            </Button>
          ))}
        </div>
      </CardHeader>
      <CardContent className='overflow-x-auto'>
        <Table stack>
          <TableHeader>
            <TableRow>
              <TableHead>Alert</TableHead>
              <TableHead>Typology</TableHead>
              <TableHead>Account</TableHead>
              <TableHead>Day</TableHead>
              <TableHead className='text-end'>Peers in → out</TableHead>
              <TableHead className='text-end'>Tx</TableHead>
              <TableHead className='text-end'>Amount (USD)</TableHead>
              <TableHead>Truth</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((a) => (
              <TableRow key={a.alert_id}>
                <TableCell className='tabular-nums text-sm'>{a.alert_id}</TableCell>
                <TableCell><Badge variant='secondary'>{TYPOLOGY_LABEL[a.typology] ?? a.typology}</Badge></TableCell>
                <TableCell><AccountLink id={a.account} published={a.account_published === true} /></TableCell>
                <TableCell className='text-xs whitespace-nowrap tabular-nums' title={`${a.start_ts} → ${a.end_ts}`}>{a.day}</TableCell>
                <TableCell className='text-end tabular-nums'>{a.in_peers} → {a.out_peers}</TableCell>
                <TableCell className='text-end tabular-nums'>{fmtInt(a.tx_count)}</TableCell>
                <TableCell className='text-end tabular-nums'>{fmtUsd(a.amount_usd)}</TableCell>
                <TableCell><LabelBadge laundering={a.is_laundering} /></TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {rows.length < total && (
          <div className='flex flex-wrap items-center justify-center gap-3 pt-3'>
            <Button variant='outline' size='sm' disabled={loading} onClick={() => void showMore()}>
              {loading ? 'Loading…' : `Show ${fmtInt(Math.min(ALERT_PAGE, total - rows.length))} more`}
            </Button>
            {failed && (
              <span role='alert' className='text-xs text-muted-foreground'>
                The other alerts could not be loaded. Try again in a minute.
              </span>
            )}
          </div>
        )}
        {rows.some((a) => !a.account_published) && <UnpublishedNote />}
      </CardContent>
    </Card>
  )
}
