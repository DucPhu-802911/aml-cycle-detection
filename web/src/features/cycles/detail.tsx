import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import { ArrowRight, ChevronRight, ClipboardCopy, FileDown, Landmark, ScanSearch } from 'lucide-react'
import { toast } from 'sonner'
import { type Alerts, type CycleDetail as Detail, useApi } from '@/lib/api'
import { getAccountCycles, getRepeatPoints, getRiskScore, rankQueue } from '@/lib/risk'
import { currencyShort, fmtAmount, fmtDay, fmtHours, fmtUsd, splitAccount } from '@/lib/format'
import { cn } from '@/lib/utils'
import { type AlertStatus, useAppStore } from '@/stores/app-store'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Ring } from '@/components/ring'
import {
  Bar,
  CycleLink,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Loading,
  More,
  Page,
  RiskBadge,
  SnapshotNote,
} from '@/components/shared'

export function CycleDetail({ cycleId }: { cycleId: string }) {
  const q = useApi<Detail>(`/api/cycles/${cycleId}`)
  const c = q.data?.cycle
  return (
    <Page
      title={`Cycle ${cycleId}`}
      crumb={cycleId}
      description={c && `${fmtDay(c.start_ts)} · ${c.payment_formats.join(', ')} · ${c.hops} hops`}
      actions={c && <RiskBadge score={getRiskScore(c, 'pit')} long />}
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
      {q.data && <Body key={cycleId} d={q.data} />}
    </Page>
  )
}

const LETTERS = ['A', 'B', 'C']

function Body({ d }: { d: Detail }) {
  const c = d.cycle
  const sameDay = c.start_ts.slice(0, 10) === c.end_ts.slice(0, 10)
  const back = c.return_ratio === null ? '' : c.return_ratio > 10 ? ', more than 10 times what left' : `, ${Math.round(c.return_ratio * 100)}% of what left`

  return (
    <>
      <section className='hero grid items-center gap-x-8 gap-y-5 px-6 pt-7 pb-3 sm:px-11 sm:py-0 lg:min-h-95 lg:grid-cols-[5fr_7fr]' aria-label='Money flow'>
        <div className='sm:pt-9 lg:pt-0'>
          <p className='flex items-center gap-2.5 text-[11px] font-bold tracking-[0.09em] text-[#79f0d9] uppercase'>
            <ScanSearch className='size-4' /> Money flow
          </p>
          <h2 className='mt-3 text-2xl leading-tight font-bold tabular-nums sm:mt-4 sm:text-[2.125rem]'>{fmtAmount(c.amount_out, c.currency_out)} sent</h2>
          <p className='mt-2 max-w-105 text-[0.9375rem] leading-relaxed text-[#dbe6fb] sm:text-base sm:leading-[1.7]'>
            {fmtAmount(c.amount_back, c.currency_back)} returned to the origin account{back}. The longest gap between
            transfers was {fmtHours(c.max_gap_h).replace(/ h$/, ' hours').replace(/ d$/, ' days').replace(/^1.0 hours$/, 'one hour')}.
          </p>
          <p className='mt-4 text-[0.9375rem] text-[#79f0d9] tabular-nums'>
            {fmtDay(c.start_ts)} · {c.start_ts.slice(11, 16)} to {!sameDay && `${fmtDay(c.end_ts)} · `}
            {c.end_ts.slice(11, 16)}
          </p>
        </div>
        <div className='sm:mx-auto sm:w-full sm:max-w-150 lg:mx-0 lg:justify-self-end'>
          <Ring steps={d.steps} hours={c.duration_h} />
        </div>
      </section>

      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
        <Why d={d} />
        <Card className='gap-7'>
          <Origin d={d} />
          <Decision d={d} />
        </Card>
      </div>

      <Trail d={d} />
      <Related d={d} />
      <NextCycle id={c.cycle_id} />
    </>
  )
}

/* ---------------- Why this score ---------------- */

function Why({ d }: { d: Detail }) {
  const c = d.cycle
  const s = scores(d)
  const [batch, setBatch] = useState(false)
  const cycles = batch ? s.batchCycles : s.pitCycles
  const rules: [string, number][] = [
    [`Repeat activity · ${cycles} ${cycles === 1 ? 'cycle' : 'cycles'}`, batch ? s.batchRepeat : s.pitRepeat],
    ['ACH transfer', c.pts_ach],
    ['Three hops', c.pts_three_hops],
    ['Return under 8 hours', c.pts_fast],
  ]
  return (
    <Card>
      <CardHeader className='flex flex-wrap items-start justify-between gap-3'>
        <div className='space-y-1.5'>
          <CardTitle>Why this score</CardTitle>
          <CardDescription>
            {batch ? 'Whole period · uses later cycles too' : 'Point-in-time · 7-day lookback'} · {batch ? s.batch : s.pit} of 100
          </CardDescription>
        </div>
        <div className='inline-flex rounded-[0.625rem] bg-muted p-0.75' role='group' aria-label='Risk score mode'>
          {[false, true].map((v) => (
            <button
              key={String(v)}
              type='button'
              aria-pressed={batch === v}
              onClick={() => setBatch(v)}
              className={cn('rounded-lg px-2.5 py-1 text-xs font-semibold', batch === v ? 'bg-card' : 'text-muted-foreground hover:text-foreground')}
            >
              {v ? 'Batch' : '7-day'}
            </button>
          ))}
        </div>
      </CardHeader>
      <CardContent className='space-y-5'>
        {rules.map(([label, points]) => (
          <Bar key={label} label={label} value={`+${points}`} share={points / 45} />
        ))}
        <p className='text-xs text-muted-foreground'>
          The points add up and never use the label. The 7-day score counts only cycles that had already closed when
          this one closed. The batch score looks at the whole 18-day period.
        </p>
      </CardContent>
    </Card>
  )
}

/* ---------------- Origin account and decision ---------------- */

function Origin({ d }: { d: Detail }) {
  const first = d.steps[0]
  return (
    <div className='space-y-3 px-4 sm:px-7.5'>
      <CardTitle>Origin account</CardTitle>
      <Link
        to='/accounts/$accountId'
        params={{ accountId: d.cycle.origin }}
        className='-mx-3 flex items-center gap-3.5 rounded-xl p-3 transition-colors hover:bg-muted'
      >
        <span className='grid size-10 shrink-0 place-items-center rounded-[0.625rem] bg-mint text-mint-ink'>
          <Landmark className='size-5' />
        </span>
        <span className='min-w-0 flex-1'>
          <span className='block text-sm font-semibold wrap-anywhere tabular-nums'>{d.cycle.origin}</span>
          <span className='block text-[13px] text-muted-foreground'>
            {first.src_entity} · {first.src_bank}
          </span>
        </span>
        <ChevronRight className='size-4 shrink-0' />
      </Link>
    </div>
  )
}

const DECISIONS: [AlertStatus, string][] = [
  ['reviewed', 'Reviewed'],
  ['suspicious', 'Suspicious'],
  ['dismissed', 'Dismissed'],
]

/** The same decision as in the queue of cycle alerts. A second click takes it back. */
function Decision({ d }: { d: Detail }) {
  const id = d.cycle.cycle_id
  const { alertStatus, setAlertStatus } = useAppStore()
  const status = alertStatus[id] ?? 'new'
  return (
    <div className='space-y-4 px-4 sm:px-7.5'>
      <div className='space-y-1.5'>
        <CardTitle>Review decision</CardTitle>
        <CardDescription>
          {status === 'new' ? 'Saved in this browser only' : 'Saved in this browser. Click again to undo.'}
        </CardDescription>
      </div>
      <div className='flex flex-wrap gap-2 sm:gap-3'>
        {DECISIONS.map(([s, label]) => (
          <Button
            key={s}
            variant={status === s ? 'default' : 'outline'}
            aria-pressed={status === s}
            onClick={() => setAlertStatus(id, status === s ? 'new' : s)}
          >
            {label}
          </Button>
        ))}
      </div>
      <div className='flex flex-wrap gap-x-5 gap-y-1'>
        <SarActions d={d} />
      </div>
    </div>
  )
}

/* ---------------- Transfers ---------------- */

function Trail({ d }: { d: Detail }) {
  const c = d.cycle
  const showLabels = useAppStore((s) => s.showLabels)
  const converted = d.steps.some((s) => s.currency_received !== s.currency_paid)
  return (
    <Card className='gap-4'>
      <CardHeader className='flex flex-wrap items-start justify-between gap-3'>
        <div className='space-y-1.5'>
          <CardTitle>Transaction trail</CardTitle>
          <CardDescription>{fmtDay(c.start_ts)} · Select a transfer to see the receiving account</CardDescription>
        </div>
        <LabelToggle />
      </CardHeader>
      <CardContent>
        <ul className='-mx-2.5 text-[13px] tabular-nums'>
          {d.steps.map((s, i) => {
            const to = LETTERS[(i + 1) % d.steps.length]
            return (
              <li key={s.tx_id} className='rounded-xl even:bg-muted'>
                <Link
                  to='/accounts/$accountId'
                  params={{ accountId: s.dst }}
                  className='grid grid-cols-[1fr_auto_1.25rem] items-center gap-x-3 gap-y-1.5 rounded-xl px-2.5 py-3 transition-colors hover:bg-accent lg:grid-cols-[4.5rem_1fr_1.8fr_5.5rem_4.5rem_5.5rem_1.25rem]'
                >
                  <span title={s.ts}>{s.ts.slice(0, 10) === c.start_ts.slice(0, 10) ? s.ts.slice(11, 16) : s.ts.slice(5)}</span>
                  <span className='row-start-2 font-semibold lg:row-auto'>
                    {fmtAmount(s.amount_paid, s.currency_paid)}
                    {s.currency_received !== s.currency_paid && (
                      <span className='block text-xs font-normal text-muted-foreground'>received {fmtAmount(s.amount_received, s.currency_received)}</span>
                    )}
                  </span>
                  <span className='text-end lg:text-start'>
                    <span className='font-semibold'>
                      {LETTERS[i]} to {to}
                    </span>
                    <span className='hidden text-xs text-muted-foreground lg:block'>
                      {s.dst} · {s.dst_entity} · {s.dst_bank}
                    </span>
                  </span>
                  <span className='hidden lg:block'>{s.payment_format}</span>
                  <span className='row-start-2 text-end lg:row-auto lg:text-start' title='Time since the transfer before'>
                    {i ? fmtHours(s.gap_h) : 'Origin'}
                  </span>
                  <span className={cn('col-span-2 row-start-3 lg:col-auto lg:row-auto', !showLabels && 'hidden lg:block')}>
                    <LabelBadge laundering={s.label === 1} />
                  </span>
                  <ChevronRight className='col-start-3 row-span-2 row-start-1 size-4 justify-self-end text-muted-foreground lg:col-auto lg:row-auto' />
                </Link>
              </li>
            )
          })}
        </ul>
        <p className='mt-3 text-xs text-muted-foreground'>
          {showLabels && (
            <>
              Ground truth: {c.is_laundering ? 'every transfer is labelled laundering' : 'not a full laundering cycle'}
              {c.pattern_types.length > 0 && ` (${c.pattern_types.join(', ')})`}. Labels are synthetic and used for
              evaluation only.{' '}
            </>
          )}
          An account is its bank code ({splitAccount(c.origin).bank} for the origin) and its number.
          {converted && ` The paying bank converts amounts, so the returned share appears only when both ends use ${currencyShort(c.currency_out)}.`}
        </p>
      </CardContent>
    </Card>
  )
}

const RELATED = 10

function Related({ d }: { d: Detail }) {
  const n = d.related.length
  const [all, setAll] = useState(false)
  return (
    <Card>
      <CardHeader>
        <CardTitle>Related cycles</CardTitle>
        <CardDescription>
          {n ? `${n}${n === 50 ? '+' : ''} other round trips share at least one account` : 'No other round trip shares an account with this one'}
        </CardDescription>
      </CardHeader>
      {n > 0 && (
        <CardContent className='flex flex-wrap gap-2'>
          {(all ? d.related : d.related.slice(0, RELATED)).map((r) => (
            <span key={r.cycle_id} className='inline-flex items-center gap-2.5 rounded-xl bg-muted py-1.5 ps-3 pe-1.5'>
              <CycleLink id={r.cycle_id} />
              <span className='text-xs text-muted-foreground tabular-nums'>{r.start_ts.slice(5)}</span>
              <RiskBadge score={getRiskScore(r, 'pit')} />
            </span>
          ))}
          {n > RELATED && !all && (
            <Button variant='outline' onClick={() => setAll(true)}>
              Show {n - RELATED} more
            </Button>
          )}
        </CardContent>
      )}
    </Card>
  )
}

/** The case after this one in the queue of cycle alerts; after the last one, and from outside the queue, the first. */
function NextCycle({ id }: { id: string }) {
  const alerts = useApi<Alerts>('/api/alerts?window=24&limit=300')
  const queue = alerts.data ? rankQueue(alerts.data.rows, 'pit', alerts.data.limit ?? alerts.data.rows.length) : []
  const next = queue[(queue.findIndex((r) => r.cycle_id === id) + 1) % queue.length]
  return (
    <div className='flex flex-wrap items-center justify-between gap-3'>
      <More to='/alerts'>Review cycle alerts</More>
      {next && (
        <Button asChild size='lg'>
          <Link to='/cycles/$cycleId' params={{ cycleId: next.cycle_id }} title={next.cycle_id}>
            Next cycle <ArrowRight className='size-4' />
          </Link>
        </Button>
      )}
    </div>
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
      <Button variant='link' size='sm' className='px-0' onClick={download}>
        <FileDown className='size-4' /> Export SAR (.md)
      </Button>
      <Button variant='link' size='sm' className='px-0' onClick={copy}>
        <ClipboardCopy className='size-4' /> Copy SAR
      </Button>
    </>
  )
}
