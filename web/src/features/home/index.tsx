import { Link } from '@tanstack/react-router'
import {
  ArrowRight,
  ArrowUpRight,
  ChevronRight,
  Database,
  FolderOpen,
  Inbox,
  Info,
  type LucideIcon,
  RefreshCw,
  ScanSearch,
  ShieldCheck,
  Upload,
  UserSearch,
} from 'lucide-react'
import {
  type AlertRow,
  type Alerts,
  type CycleDetail,
  type Overview,
  type WindowMetrics,
  buildPath,
  useApi,
} from '@/lib/api'
import { cycleFactors, cycleSentence } from '@/lib/cycle-text'
import { PUBLISHED_ACCOUNTS, fmtAmount, fmtHours, fmtInt, fmtPct } from '@/lib/format'
import { getRiskScore, rankQueue } from '@/lib/risk'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { FEATURED_CYCLE } from '@/components/layout/tools'
import { Ring } from '@/components/ring'
import { Bar, ErrorBox, Loading, More, Page, RiskBadge, SnapshotNote, useDebounced } from '@/components/shared'
import { WindowChart } from './window-chart'

/** The analyst's desk, in the order of the work: the top case, the tools, the queue, then how good the rule is. */
export function Home() {
  const windowHours = useAppStore((s) => s.windowHours)
  const alerts = useApi<Alerts>('/api/alerts?window=24&limit=300')
  const overview = useApi<Overview>(buildPath('/api/overview', { window: useDebounced(windowHours) }))
  const windows = useApi<WindowMetrics[]>('/api/sensitivity')
  const top = alerts.data ? rankQueue(alerts.data.rows, 'pit', 4) : []
  const d = overview.data

  return (
    <Page
      home
      title='Investigation desk'
      description='Round-trip detection on synthetic transactions'
      actions={
        <Button asChild size='lg'>
          <Link to='/score'>
            <Upload className='size-4.5' /> Score my data
          </Link>
        </Button>
      }
    >
      <SnapshotNote show={alerts.usingSnapshot || overview.usingSnapshot} />
      <TopCase id={top[0]?.cycle_id ?? FEATURED_CYCLE} />

      <div className='grid gap-2 sm:grid-cols-3 sm:gap-5.5'>
        <Tile to='/alerts' icon={Inbox} title='Cycle alerts' text='Review ranked cycles' />
        <Tile
          to='/cycles'
          icon={RefreshCw}
          tone='teal'
          title='Cycle explorer'
          text={d ? `Trace ${fmtInt(d.metrics.cycles2 + d.metrics.cycles3)} round trips` : 'Trace every round trip'}
        />
        <Tile to='/accounts' icon={UserSearch} tone='violet' title='Account lookup' text={`Search ${fmtInt(PUBLISHED_ACCOUNTS)} accounts`} />
      </div>

      <Card className='gap-4 px-4 sm:px-7.5'>
        <Head title='Cycle alerts' text='Top 4 by risk · 7-day lookback'>
          <More to='/alerts'>Open queue</More>
        </Head>
        {alerts.data ? <Queue rows={top} /> : alerts.isError ? <ErrorBox error={alerts.error} /> : <Loading />}
      </Card>

      <div className='flex items-center justify-between gap-3 pt-3 sm:pt-6'>
        <h2 className='text-xl font-bold sm:text-[1.75rem]'>Detection performance</h2>
        <More to='/alerts' hash='simulator'>
          Risk simulator
        </More>
      </div>
      {!d && overview.isError && <ErrorBox error={overview.error} />}
      {!d && overview.isLoading && <Loading />}
      {d && <Figures d={d} />}
      {d && (
        <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
          <WindowChart rows={windows.data} metrics={d.metrics} />
          <Rules d={d} />
        </div>
      )}

      <section className='flex flex-wrap items-center justify-between gap-x-6 gap-y-3 rounded-[1.25rem] bg-mint px-4 py-5 sm:px-7.5 sm:py-7'>
        <div className='space-y-1.5'>
          <h2 className='text-xl font-bold text-mint-ink sm:text-2xl'>Bank monitoring</h2>
          <p className='text-[13px] text-muted-foreground'>Demo bank · Synthetic alerts and investigator decisions</p>
        </div>
        <div className='flex flex-wrap gap-2 sm:gap-3'>
          <Button asChild variant='secondary' size='lg'>
            <Link to='/monitoring/alerts'>
              <ShieldCheck className='size-4.5' /> Bank alerts
            </Link>
          </Button>
          <Button asChild variant='secondary' size='lg'>
            <Link to='/monitoring/cases'>
              <FolderOpen className='size-4.5' /> Cases
            </Link>
          </Button>
        </div>
      </section>

      <h2 className='pt-3 text-xl font-bold sm:pt-6 sm:text-[1.75rem]'>Project resources</h2>
      <div className='grid gap-3 sm:grid-cols-2 sm:gap-5.5'>
        <Tile to='/pipeline' icon={Database} title='Data pipeline' text='Inspect the cleaning steps' />
        <Tile to='/about' icon={Info} tone='teal' title='About' text='Model and evaluation' />
      </div>
    </Page>
  )
}

/* ---------------- The case with the highest risk ---------------- */

function TopCase({ id }: { id: string }) {
  const q = useApi<CycleDetail>(`/api/cycles/${id}`)
  const d = q.data
  return (
    <section className='hero grid items-center gap-x-8 gap-y-5 px-6 pt-7 pb-3 sm:px-11 sm:py-0 lg:min-h-95 lg:grid-cols-[5fr_7fr]' aria-label='Highest risk cycle'>
      <div className='sm:pt-9 lg:pt-0'>
        <p className='flex items-center gap-2.5 text-[11px] font-bold tracking-[0.09em] text-[#79f0d9] uppercase'>
          <ScanSearch className='size-4' /> Highest risk cycle
        </p>
        <h2 className='mt-3 text-[1.75rem] leading-tight font-bold tabular-nums sm:mt-4 sm:text-[2.375rem]'>{id}</h2>
        <p className='mt-1.5 max-w-105 text-[0.9375rem] leading-relaxed text-[#dbe6fb] sm:text-base sm:leading-[1.7]'>
          {d ? cycleSentence(d.cycle) : q.isError ? 'The details could not be loaded. This page keeps trying.' : 'Loading the transfers…'}
        </p>
        <Button asChild variant='light' size='lg' className='mt-4 sm:mt-6'>
          <Link to='/cycles/$cycleId' params={{ cycleId: id }}>
            Inspect cycle <ArrowRight className='size-4' />
          </Link>
        </Button>
      </div>
      <div className='min-h-55 sm:mx-auto sm:min-h-95 sm:w-full sm:max-w-150 lg:mx-0 lg:justify-self-end'>
        {d && <Ring steps={d.steps} hours={d.cycle.duration_h} />}
      </div>
    </section>
  )
}

/* ---------------- Blocks ---------------- */

function Head({ title, text, children }: { title: string; text: string; children?: React.ReactNode }) {
  return (
    <div className='flex items-center justify-between gap-3'>
      <div className='space-y-1'>
        <h2 className='text-xl font-bold sm:text-2xl'>{title}</h2>
        <p className='text-[13px] text-muted-foreground'>{text}</p>
      </div>
      {children}
    </div>
  )
}

const TONES = { blue: 'bg-soft text-link', teal: 'bg-mint text-mint-ink', violet: 'bg-violet-soft text-violet-ink' }

function Tile({ to, icon: Icon, title, text, tone = 'blue' }: { to: string; icon: LucideIcon; title: string; text: string; tone?: keyof typeof TONES }) {
  return (
    <Link to={to} className='group flex items-center gap-3.5 rounded-[1.25rem] bg-card p-3.5 transition-colors hover:bg-accent sm:px-6.5 sm:py-7'>
      <span className={cn('grid size-11 shrink-0 place-items-center rounded-xl', TONES[tone])}>
        <Icon className='size-5' />
      </span>
      <span className='min-w-0 flex-1'>
        <span className='block text-[0.9375rem] font-semibold sm:text-[1.0625rem]'>{title}</span>
        <span className='mt-0.5 block text-[13px] text-muted-foreground'>{text}</span>
      </span>
      <ArrowUpRight className='size-5 self-start text-muted-foreground group-hover:text-link' />
    </Link>
  )
}

export function Queue({ rows }: { rows: AlertRow[] }) {
  return (
    <div className='text-[13px] font-medium tabular-nums'>
      <div aria-hidden className='mb-1 hidden h-9 grid-cols-[1.25fr_1fr_1.45fr_1fr_1.35fr_1.25rem] items-center rounded-[0.625rem] bg-muted px-3 text-xs font-semibold text-muted-foreground sm:grid'>
        <span>Cycle</span>
        <span>Risk · 7d</span>
        <span>Risk factors</span>
        <span>Duration</span>
        <span className='pe-3 text-end'>Sent</span>
      </div>
      <ul className='-mx-2.5 sm:mx-0'>
        {rows.map((r) => (
          <li key={r.cycle_id} className='rounded-xl even:bg-muted sm:even:bg-transparent'>
            <Link
              to='/cycles/$cycleId'
              params={{ cycleId: r.cycle_id }}
              className='grid grid-cols-[1fr_auto_1.25rem] items-center gap-x-3 gap-y-1.5 rounded-xl px-2.5 py-3 transition-colors hover:bg-muted sm:gap-0 sm:px-3 sm:py-4 sm:grid-cols-[1.25fr_1fr_1.45fr_1fr_1.35fr_1.25rem]'
            >
              <span className='font-semibold'>{r.cycle_id}</span>
              <span className='justify-self-end sm:justify-self-start'>
                <RiskBadge score={getRiskScore(r)} />
              </span>
              <span className='hidden sm:block'>{cycleFactors(r)}</span>
              <span className='row-start-2 sm:row-auto'>{fmtHours(r.duration_h)}</span>
              <span className='row-start-2 text-end sm:row-auto sm:pe-3'>{fmtAmount(r.amount_out, r.currency_out)}</span>
              <ChevronRight className='col-start-3 row-span-2 row-start-1 size-4 justify-self-end text-muted-foreground sm:col-auto sm:row-auto' />
            </Link>
          </li>
        ))}
      </ul>
    </div>
  )
}

function Figures({ d }: { d: Overview }) {
  const m = d.metrics
  const figures = [
    ['Transactions', fmtInt(d.raw_rows), 'IBM AML HI-Small'],
    ['Round trips', fmtInt(m.cycles2 + m.cycles3), `${fmtInt(m.cycles2)} two-hop · ${fmtInt(m.cycles3)} three-hop`],
    ['Alert precision', fmtPct(m.precision), `${fmtPct(m.baseline_precision)} by amount`],
    ['Recall', fmtPct(m.recall), `${fmtInt(m.true_pos)} flagged positives`],
  ]
  return (
    <Card className='grid grid-cols-2 gap-x-3 gap-y-6 px-4 py-6 sm:px-7.5 sm:py-8 lg:grid-cols-4'>
      {figures.map(([label, value, note]) => (
        <div key={label}>
          <div className='text-[13px] font-semibold'>{label}</div>
          <div className='mt-2 font-display text-2xl leading-tight font-bold tracking-[-0.03em] tabular-nums sm:mt-3 sm:text-[2.125rem]'>{value}</div>
          <div className='mt-1.5 text-xs text-muted-foreground sm:text-[13px]'>{note}</div>
        </div>
      ))}
    </Card>
  )
}

const RULES = [
  ['ROUND_TRIP', 'Round-trip'],
  ['FAN_OUT', 'Fan-out'],
  ['PASS_THROUGH', 'Pass-through'],
  ['COMBINED', 'Combined'],
] as const

function Rules({ d }: { d: Overview }) {
  const rules = RULES.flatMap(([code, name]) => {
    const row = d.typologies?.find((t) => t.typology === code)
    return row ? [{ code, name, recall: row.recall }] : []
  })
  const max = Math.max(...rules.map((r) => r.recall), 1e-9) * 1.125
  return (
    <Card className='gap-5 px-4 sm:px-7.5'>
      <Head title='Detection by rule' text='Recall across synthetic transactions · 24 h window' />
      <div className='space-y-5'>
        {rules.map((r) => (
          <Bar key={r.code} label={r.name} value={fmtPct(r.recall)} share={r.recall / max} color={r.code === 'COMBINED' ? 'bg-viz-aux' : undefined} />
        ))}
      </div>
      <div className='mt-auto pt-1'>
        <More to='/typologies'>Compare rules</More>
      </div>
    </Card>
  )
}
