import { Link, useNavigate } from '@tanstack/react-router'
import { ArrowLeft, ClipboardCopy, FileDown } from 'lucide-react'
import { toast } from 'sonner'
import { type CycleDetail as Detail, useApi } from '@/lib/api'
import { getAccountCycles, getRepeatPoints, getRiskScore } from '@/lib/risk'
import {
  currencyShort,
  fmtAmount,
  fmtHours,
  fmtUsd,
  shortAccount,
  splitAccount,
} from '@/lib/format'
import { useLastSearch } from '@/lib/list-search'
import { cn } from '@/lib/utils'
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
  SnapshotNote,
  Stat,
} from '@/components/shared'

export function CycleDetail({ cycleId }: { cycleId: string }) {
  const list = useLastSearch((s) => s.cycles)
  const q = useApi<Detail>(`/api/cycles/${cycleId}`)
  return (
    <Page
      title={
        <span className='flex items-center gap-3'>
          <Button variant='ghost' size='icon' asChild>
            <Link to='/cycles' search={list} aria-label='Back to cycles'>
              <ArrowLeft className='size-5' />
            </Link>
          </Button>
          Cycle <span className='font-mono'>{cycleId}</span>
        </span>
      }
      actions={
        <>
          {q.data && <SarActions d={q.data} />}
          <LabelToggle />
        </>
      }
    >
      <SnapshotNote show={q.usingSnapshot} />
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && (
        <ErrorBox
          error={q.error}
          notFound={
            <>
              There is no cycle with this ID.{' '}
              <Link to='/cycles' className='text-foreground underline'>Browse all cycles</Link>
            </>
          }
        />
      )}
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
  const s = scores(d)
  const score = [
    [
      'Account in 4+ cycles',
      s.pitRepeat,
      s.batchRepeat,
      `largest: ${s.pitCycles} closed in trailing 7 d · ${s.batchCycles} whole period`,
    ],
    ['ACH payment', c.pts_ach, c.pts_ach, c.payment_formats.join(', ')],
    ['Three hops', c.pts_three_hops, c.pts_three_hops, `${c.hops} hops`],
    ['Returns in < 8 h', c.pts_fast, c.pts_fast, fmtHours(c.duration_h)],
  ] as const

  return (
    <>
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Stat
          label='Risk score · Point-in-Time (7d)'
          value={<RiskBadge score={s.pit} />}
          hint={`Whole-period batch: ${s.batch} · label-free, 0–100`}
        />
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
            <div className='flex justify-end gap-3 text-[11px] font-medium text-muted-foreground uppercase'>
              <span className='w-12 text-end'>PIT 7d</span>
              <span className='w-12 text-end'>Batch</span>
            </div>
            {score.map(([rule, pit, batch, note]) => (
              <div key={rule} className='flex items-start justify-between gap-3 text-sm'>
                <div>
                  <div className={pit || batch ? 'font-medium' : 'text-muted-foreground'}>{rule}</div>
                  <div className='text-xs text-muted-foreground'>{note}</div>
                </div>
                <div className='flex shrink-0 gap-3'>
                  {[pit, batch].map((p, i) => (
                    <span key={i} className={cn('w-12 text-end tabular-nums', p ? 'font-semibold' : 'text-muted-foreground')}>
                      +{p}
                    </span>
                  ))}
                </div>
              </div>
            ))}
            <div className='flex justify-between border-t pt-3 text-sm font-semibold'>
              <span>Total</span>
              <div className='flex gap-3 tabular-nums'>
                <span className='w-12 text-end'>{s.pit}</span>
                <span className='w-12 text-end text-muted-foreground'>{s.batch}</span>
              </div>
            </div>
            <p className='text-xs text-muted-foreground'>
              Point-in-time counts only cycles that already closed (<code>end_ts &lt;= t</code>) in the 7 days before
              this cycle closed — what an analyst could know at alert time. Batch counts the whole 18-day period (uses
              future cycles).
            </p>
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
                    <div className='min-w-28 text-xs whitespace-normal text-muted-foreground'>{s.src_entity} · {s.src_bank}</div>
                  </TableCell>
                  <TableCell>
                    <AccountLink id={s.dst} />
                    <div className='min-w-28 text-xs whitespace-normal text-muted-foreground'>{s.dst_entity} · {s.dst_bank}</div>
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
              <RiskBadge score={getRiskScore(r, 'pit')} />
            </span>
          ))}
        </CardContent>
      </Card>
    </>
  )
}

/* ---------------- Scores & SAR export ---------------- */

/** Point-in-time (7d trailing closed cycles) and whole-period batch scores from one helper. */
function scores(d: Detail) {
  const c = d.cycle
  return {
    pit: getRiskScore(c, 'pit'),
    batch: getRiskScore(c, 'batch'),
    pitRepeat: getRepeatPoints(c, 'pit'),
    batchRepeat: getRepeatPoints(c, 'batch'),
    pitCycles: getAccountCycles(c, 'pit'),
    batchCycles: getAccountCycles(c, 'batch'),
  }
}

function triggered(d: Detail, repeatPts: number, cycles: number, window: string) {
  const c = d.cycle
  return [
    repeatPts && `Account in 4+ cycles (${cycles}, ${window}) +${repeatPts}`,
    c.pts_ach && `ACH payment +${c.pts_ach}`,
    c.pts_three_hops && `Three-hop cycle +${c.pts_three_hops}`,
    c.pts_fast && `Funds return in < 8 h (${fmtHours(c.duration_h)}) +${c.pts_fast}`,
  ].filter(Boolean) as string[]
}

/** Draft Suspicious Activity Report narrative (Markdown). Ground-truth labels are deliberately excluded. */
function buildSar(d: Detail) {
  const c = d.cycle
  const s = scores(d)
  const parties = new Map<string, { entity: string; bank: string }>()
  d.steps.forEach((x) => {
    parties.set(x.src, { entity: x.src_entity, bank: x.src_bank })
    parties.set(x.dst, { entity: x.dst_entity, bank: x.dst_bank })
  })
  const banks = [...new Set([...parties.values()].map((p) => p.bank).filter(Boolean))]
  const list = (xs: string[]) => (xs.length ? xs.map((x) => `- ${x}`).join('\n') : '- none')

  return `# Suspicious Activity Report — draft

**Case ID:** ${c.cycle_id}
**Typology:** Round-trip funds flow (${c.hops}-hop cycle returning to origin)
**Generated:** ${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC (RoundTrip AML, automated draft — requires analyst review)

## 1. Detection window
- Start: ${c.start_ts}
- End: ${c.end_ts}
- Duration: ${fmtHours(c.duration_h)} · largest gap between steps: ${fmtHours(c.max_gap_h)}

## 2. Risk assessment
- **Point-in-Time (7d trailing closed cycles) risk score: ${s.pit} / 100**
${list(triggered(d, s.pitRepeat, s.pitCycles, 'trailing 7 d closed')).replace(/^/gm, '  ')}
- Whole-period batch risk score: ${s.batch} / 100
${list(triggered(d, s.batchRepeat, s.batchCycles, 'whole period')).replace(/^/gm, '  ')}

## 3. Entities & banks involved
${[...parties.entries()]
  .map(([acc, p], i) => `- ${acc}${i === 0 ? ' (origin)' : ''} — ${p.entity || 'unknown entity'} · ${p.bank || 'unknown bank'}`)
  .join('\n')}
- Banks: ${banks.join(', ') || '–'}

## 4. Chronological transfer chain
${d.steps
  .map(
    (x) =>
      `- Step ${x.step} · ${x.ts} · ${x.src} → ${x.dst} · ${fmtAmount(x.amount_paid, x.currency_paid)}` +
      `${x.currency_received !== x.currency_paid ? ` (received ${fmtAmount(x.amount_received, x.currency_received)})` : ''}` +
      ` · ${x.payment_format} · gap ${x.step === 1 ? '–' : fmtHours(x.gap_h)} · tx ${x.tx_id}`
  )
  .join('\n')}

## 5. Funds flow
- Sent by origin: ${fmtAmount(c.amount_out, c.currency_out)}${c.amount_usd !== undefined ? ` (approx. ${fmtUsd(c.amount_usd)})` : ''}
- Returned to origin: ${fmtAmount(c.amount_back, c.currency_back)}${c.return_ratio !== null ? ` (${Math.round(c.return_ratio * 100)}% of amount sent)` : ''}
- Payment formats: ${c.payment_formats.join(', ')}

## 6. Investigator review checklist
- [ ] Confirm KYC / beneficial ownership of every account above; check for common control
- [ ] Establish an economic purpose for funds returning to the originator within ${fmtHours(c.duration_h)}
- [ ] Review related cycles: the busiest account here was in ${s.pitCycles} cycle(s) over the trailing 7 days
- [ ] Check counterparties against sanctions, PEP and adverse-media lists
- [ ] Request supporting documentation (invoices, contracts) from the originating bank
- [ ] Decide: file SAR / escalate / close with rationale

_Score is rule-based and label-free; this draft is not a determination of wrongdoing._
`
}

function SarActions({ d }: { d: Detail }) {
  const id = d.cycle.cycle_id
  const download = () => {
    const url = URL.createObjectURL(new Blob([buildSar(d)], { type: 'text/markdown;charset=utf-8' }))
    const a = document.createElement('a')
    a.href = url
    a.download = `SAR_${id}.md`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  }
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(buildSar(d))
      toast.success(`SAR narrative for ${id} copied to clipboard`)
    } catch {
      toast.error('Clipboard unavailable — use Export SAR instead')
    }
  }
  return (
    <>
      <Button variant='outline' size='sm' onClick={download}>
        <FileDown className='size-4' /> Export SAR (.md)
      </Button>
      <Button variant='outline' size='sm' onClick={copy}>
        <ClipboardCopy className='size-4' /> Copy SAR
      </Button>
    </>
  )
}
