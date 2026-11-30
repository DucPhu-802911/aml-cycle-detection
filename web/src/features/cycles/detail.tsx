import { Link, useNavigate } from '@tanstack/react-router'
import { ArrowLeft } from 'lucide-react'
import { type CycleDetail as Detail, useApi } from '@/lib/api'
import {
  currencyShort,
  fmtAmount,
  fmtHours,
  shortAccount,
  splitAccount,
} from '@/lib/format'
import { useAppStore } from '@/stores/app-store'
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
import { FlowGraph } from '@/components/flow-graph'
import {
  AccountLink,
  CycleLink,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Legend,
  Loading,
  Page,
  RiskBadge,
  Stat,
} from '@/components/shared'

export function CycleDetail({ cycleId }: { cycleId: string }) {
  const q = useApi<Detail>(`/api/cycles/${cycleId}`)
  return (
    <Page
      title={
        <span className='flex items-center gap-3'>
          <Button variant='ghost' size='icon' asChild>
            <Link to='/cycles' aria-label='Back to cycles'>
              <ArrowLeft className='size-5' />
            </Link>
          </Button>
          Cycle <span className='font-mono'>{cycleId}</span>
        </span>
      }
      actions={<LabelToggle />}
    >
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && <ErrorBox error={q.error} />}
      {q.data && <Body d={q.data} />}
    </Page>
  )
}

function Body({ d }: { d: Detail }) {
  const navigate = useNavigate()
  const showLabels = useAppStore((s) => s.showLabels)
  const c = d.cycle
  const letters = ['A', 'B', 'C']
  const nodes = c.path.map((a, i) => ({
    id: a,
    label: letters[i],
    sublabel: shortAccount(a),
    focus: i === 0,
  }))
  const edges = d.steps.map((s) => ({
    id: s.tx_id,
    source: s.src,
    target: s.dst,
    highlight: true,
    danger: showLabels && s.label === 1,
    lines: [
      `Step ${s.step} · ${s.ts.slice(5)}`,
      fmtAmount(s.amount_paid, s.currency_paid),
      `${s.payment_format}${s.step > 1 ? ` · +${fmtHours(s.gap_h)}` : ''}`,
    ],
    title: `${s.src} → ${s.dst}`,
  }))
  const score = [
    ['Account in 4+ cycles', c.pts_repeat, `largest: ${c.account_cycles} cycles`],
    ['ACH payment', c.pts_ach, c.payment_formats.join(', ')],
    ['Three hops', c.pts_three_hops, `${c.hops} hops`],
    ['Returns in < 8 h', c.pts_fast, fmtHours(c.duration_h)],
  ] as const

  return (
    <>
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Stat label='Risk score' value={<RiskBadge score={c.risk_score} />} hint='label-free, 0–100' />
        <Stat label='Duration' value={fmtHours(c.duration_h)} hint={`largest step gap ${fmtHours(c.max_gap_h)}`} />
        <Stat
          label='Sent → returned'
          value={
            <span className='text-xl'>
              {fmtAmount(c.amount_out, c.currency_out)}
            </span>
          }
          hint={`${fmtAmount(c.amount_back, c.currency_back)} came back${
            c.return_ratio === null
              ? ''
              : c.return_ratio > 10
                ? ' (> 10× what left)'
                : ` (${Math.round(c.return_ratio * 100)}%)`
          }`}
        />
        <Stat
          label='Ground truth'
          value={<LabelBadge laundering={c.is_laundering} />}
          hint={
            showLabels && c.pattern_types.length
              ? `labelled schemes: ${c.pattern_types.join(', ')}`
              : 'synthetic label, evaluation only'
          }
        />
      </div>

      <div className='grid gap-4 lg:grid-cols-3'>
        <Card className='lg:col-span-2'>
          <CardHeader>
            <CardTitle>Money flow</CardTitle>
            <CardDescription>
              Click an account to open its profile. Each step starts at most{' '}
              {fmtHours(c.max_gap_h)} after the previous one.
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-2'>
            <Legend
              items={[
                { label: 'Cycle step', color: 'var(--viz-method)' },
                ...(showLabels
                  ? [{ label: 'Labelled laundering', color: 'var(--viz-laundering)', dashed: true }]
                  : []),
              ]}
            />
            <FlowGraph
              nodes={nodes}
              edges={edges}
              height={c.hops === 2 ? 340 : 460}
              onNodeClick={(id) => navigate({ to: '/accounts/$accountId', params: { accountId: id } })}
            />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Why this score</CardTitle>
            <CardDescription>
              Additive, explainable points — designed on 05 Sep only, never
              uses the label.
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-3'>
            {score.map(([rule, pts, note]) => (
              <div key={rule} className='flex items-start justify-between gap-3 text-sm'>
                <div>
                  <div className={pts ? 'font-medium' : 'text-muted-foreground'}>{rule}</div>
                  <div className='text-xs text-muted-foreground'>{note}</div>
                </div>
                <span className={pts ? 'font-semibold tabular-nums' : 'text-muted-foreground tabular-nums'}>
                  +{pts}
                </span>
              </div>
            ))}
            <div className='flex justify-between border-t pt-3 text-sm font-semibold'>
              <span>Total</span>
              <span className='tabular-nums'>{c.risk_score}</span>
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Transactions in this cycle</CardTitle>
        </CardHeader>
        <CardContent className='overflow-x-auto'>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Step</TableHead>
                <TableHead>Time</TableHead>
                <TableHead>From</TableHead>
                <TableHead>To</TableHead>
                <TableHead className='text-end'>Paid</TableHead>
                <TableHead className='text-end'>Received</TableHead>
                <TableHead>Format</TableHead>
                <TableHead>Gap</TableHead>
                <TableHead>Label</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {d.steps.map((s) => (
                <TableRow key={s.tx_id}>
                  <TableCell>{s.step}</TableCell>
                  <TableCell className='text-xs whitespace-nowrap tabular-nums'>{s.ts}</TableCell>
                  <TableCell>
                    <AccountLink id={s.src} />
                    <div className='text-xs text-muted-foreground'>{s.src_entity} · {s.src_bank}</div>
                  </TableCell>
                  <TableCell>
                    <AccountLink id={s.dst} />
                    <div className='text-xs text-muted-foreground'>{s.dst_entity} · {s.dst_bank}</div>
                  </TableCell>
                  <TableCell className='text-end whitespace-nowrap tabular-nums'>{fmtAmount(s.amount_paid, s.currency_paid)}</TableCell>
                  <TableCell className='text-end whitespace-nowrap tabular-nums'>{fmtAmount(s.amount_received, s.currency_received)}</TableCell>
                  <TableCell><Badge variant='secondary'>{s.payment_format}</Badge></TableCell>
                  <TableCell className='tabular-nums'>{s.step === 1 ? '–' : fmtHours(s.gap_h)}</TableCell>
                  <TableCell><LabelBadge laundering={s.label === 1} /></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <p className='mt-3 text-xs text-muted-foreground'>
            Account key = normalised bank code + account number (bank {splitAccount(c.origin).bank}{' '}
            for the origin). Amounts in different currencies are converted by
            the paying bank, so “returned %” is shown only when both ends use{' '}
            {currencyShort(c.currency_out)}.
          </p>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Related cycles</CardTitle>
          <CardDescription>
            Other round trips that share at least one account ({d.related.length}
            {d.related.length === 50 ? '+' : ''}).
          </CardDescription>
        </CardHeader>
        <CardContent className='flex flex-wrap gap-2'>
          {d.related.length === 0 && (
            <span className='text-sm text-muted-foreground'>None — an isolated round trip.</span>
          )}
          {d.related.map((r) => (
            <span key={r.cycle_id} className='inline-flex items-center gap-2 rounded-md border px-2 py-1'>
              <CycleLink id={r.cycle_id} />
              <span className='text-xs text-muted-foreground'>{r.start_ts.slice(5)}</span>
              <RiskBadge score={r.risk_score} />
            </span>
          ))}
        </CardContent>
      </Card>
    </>
  )
}
