import { type ReactNode, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import {
  AlertTriangle,
  CheckCircle2,
  CircleDashed,
  Loader2,
  SearchX,
} from 'lucide-react'
import { apiUrl } from '@/lib/api'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Switch } from '@/components/ui/switch'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { ConfigDrawer } from '@/components/config-drawer'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { Search } from '@/components/search'
import { ThemeSwitch } from '@/components/theme-switch'

export function GithubIcon({ className }: { className?: string }) {
  return (
    <svg viewBox='0 0 24 24' fill='currentColor' className={className} aria-hidden='true'>
      <path d='M12 .5a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.56-.29-5.25-1.28-5.25-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.77 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.7 5.39-5.27 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5Z' />
    </svg>
  )
}

export const GITHUB_URL =
  import.meta.env.VITE_GITHUB_URL ||
  'https://github.com/DucPhu-802911/aml-cycle-detection'

/* ---------------- Page shell ---------------- */

export function Page({
  title,
  description,
  actions,
  children,
}: {
  title: ReactNode
  description?: ReactNode
  actions?: ReactNode
  children: ReactNode
}) {
  // The tab title follows the heading, whose text can change (a case page shows its id once loaded).
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    const text = heading.current?.textContent?.trim()
    if (text) document.title = `${text} · RoundTrip AML`
  })
  return (
    <>
      <Header fixed>
        <Search className='me-auto' placeholder='Go to page…' />
        <ServerStatus />
        <a
          href={GITHUB_URL}
          target='_blank'
          rel='noreferrer'
          className='hidden text-muted-foreground hover:text-foreground sm:block'
          aria-label='Source code on GitHub'
        >
          <GithubIcon className='size-5' />
        </a>
        <ThemeSwitch />
        <ConfigDrawer />
      </Header>
      <Main>
        <div className='mb-6 flex flex-wrap items-end justify-between gap-4'>
          <div className='space-y-1'>
            <h1 ref={heading} className='text-2xl font-bold tracking-tight'>{title}</h1>
            {description && (
              <p className='max-w-3xl text-sm text-muted-foreground'>
                {description}
              </p>
            )}
          </div>
          {actions && <div className='flex flex-wrap items-center gap-2'>{actions}</div>}
        </div>
        <div className='space-y-4'>{children}</div>
      </Main>
    </>
  )
}

/* ---------------- Live API status (free Render instance sleeps) ---------------- */

export function ServerStatus() {
  const [slow, setSlow] = useState(false)
  const q = useQuery({
    queryKey: ['health'],
    queryFn: async () => {
      const r = await fetch(apiUrl('/api/health'))
      if (!r.ok) throw new Error('down')
      return r.json()
    },
    retry: 20,
    retryDelay: 3000,
    staleTime: 60_000,
    refetchInterval: 5 * 60_000,
  })
  useEffect(() => {
    const t = setTimeout(() => setSlow(true), 2500)
    return () => clearTimeout(t)
  }, [])
  const state = q.isSuccess ? 'live' : q.isError ? 'down' : 'waking'
  const text = {
    live: 'API live',
    waking: slow ? 'Waking API…' : 'Connecting…',
    down: 'API offline',
  }[state]
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          className={cn(
            'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium',
            state === 'live' && 'text-foreground',
            state !== 'live' && 'text-muted-foreground'
          )}
        >
          {state === 'live' && (
            <CheckCircle2 className='size-3.5 text-status-good' />
          )}
          {state === 'waking' && <Loader2 className='size-3.5 animate-spin' />}
          {state === 'down' && (
            <AlertTriangle className='size-3.5 text-status-critical' />
          )}
          {text}
        </span>
      </TooltipTrigger>
      <TooltipContent className='max-w-xs'>
        The API runs on a free Render instance that sleeps when idle; the first
        request can take ~30–60 s. Cached snapshots are shown meanwhile.
      </TooltipContent>
    </Tooltip>
  )
}

export function SnapshotNote({ show }: { show: boolean }) {
  if (!show) return null
  return (
    <div className='flex items-center gap-2 rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground'>
      <CircleDashed className='size-3.5 animate-spin' />
      Showing a pre-computed snapshot while the free API server wakes up. Live
      data replaces it automatically.
    </div>
  )
}

/* ---------------- Cards ---------------- */

export function Stat({
  label,
  value,
  hint,
  icon,
  className,
}: {
  label: ReactNode
  value: ReactNode
  hint?: ReactNode
  icon?: ReactNode
  className?: string
}) {
  return (
    <Card className={cn('gap-2', className)}>
      <CardHeader className='flex flex-row items-center justify-between space-y-0 pb-0'>
        <CardTitle className='text-sm font-medium text-muted-foreground'>
          {label}
        </CardTitle>
        {icon && <span className='text-muted-foreground'>{icon}</span>}
      </CardHeader>
      <CardContent>
        <div className='text-2xl font-bold'>{value}</div>
        {hint && <p className='mt-1 text-xs text-muted-foreground'>{hint}</p>}
      </CardContent>
    </Card>
  )
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className='flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground'>
      <Loader2 className='size-4 animate-spin' /> {label}
    </div>
  )
}

export function ErrorBox({
  error,
  notFound = 'Nothing was found at this address.',
}: {
  error: unknown
  /** What to say when the API answers 404: the item does not exist, so waiting will not help. */
  notFound?: ReactNode
}) {
  if ((error as { status?: number } | null)?.status === 404) {
    return (
      <div className='rounded-md border border-dashed p-6 text-sm text-muted-foreground'>
        <SearchX className='mb-2 size-4' />
        <span className='font-medium text-foreground'>Not found.</span>{' '}
        {notFound}
      </div>
    )
  }
  return (
    <div className='rounded-md border border-dashed p-6 text-sm text-muted-foreground'>
      <AlertTriangle className='mb-2 size-4 text-status-critical' />
      Could not load data ({String((error as Error)?.message ?? error)}). The
      free API server may still be waking up — this page keeps trying by itself.
    </div>
  )
}

/* ---------------- Badges ---------------- */

export function RiskBadge({ score }: { score: number | null | undefined }) {
  if (score === null || score === undefined) return <span>–</span>
  const band = score >= 75 ? 'High' : score >= 45 ? 'Medium' : 'Low'
  const color =
    band === 'High'
      ? 'bg-status-critical'
      : band === 'Medium'
        ? 'bg-status-warning'
        : 'bg-status-good'
  return (
    <span className='inline-flex items-center gap-1.5 text-sm tabular-nums'>
      <span className={cn('size-2 rounded-full', color)} />
      <span className='font-semibold'>{score}</span>
      <span className='text-xs text-muted-foreground'>{band}</span>
    </span>
  )
}

export function LabelBadge({ laundering }: { laundering: boolean }) {
  const show = useAppStore((s) => s.showLabels)
  if (!show)
    return <span className='text-xs text-muted-foreground'>hidden</span>
  return laundering ? (
    <Badge
      variant='outline'
      className='border-viz-laundering/50 text-viz-laundering'
    >
      Laundering
    </Badge>
  ) : (
    <Badge variant='outline' className='text-muted-foreground'>
      Normal
    </Badge>
  )
}

export function LabelToggle() {
  const { showLabels, setShowLabels } = useAppStore()
  return (
    <label className='flex items-center gap-2 text-sm text-muted-foreground'>
      <Switch checked={showLabels} onCheckedChange={setShowLabels} />
      Show ground truth
    </label>
  )
}

export function CycleLink({ id }: { id: string }) {
  return (
    <Link
      to='/cycles/$cycleId'
      params={{ cycleId: id }}
      className='font-mono text-sm font-medium text-viz-method hover:underline'
    >
      {id}
    </Link>
  )
}

/** bank_number; a tight table may break it after the bank, nowhere else. */
function AccountKey({ id }: { id: string }) {
  const i = id.indexOf('_') + 1
  return (
    <span className='whitespace-normal'>
      {id.slice(0, i)}
      <wbr />
      {id.slice(i)}
    </span>
  )
}

export function AccountLink({
  id,
  short,
  published = true,
}: {
  id: string
  short?: boolean
  /** false: the account has no profile page, so it is shown as text instead of a dead link */
  published?: boolean
}) {
  const i = id.indexOf('_')
  if (!published)
    return (
      <span
        className='font-mono text-xs text-muted-foreground'
        title={`${id} · profile not published`}
      >
        {short ? id.slice(i + 1) : <AccountKey id={id} />}
      </span>
    )
  return (
    <Link
      to='/accounts/$accountId'
      params={{ accountId: id }}
      className='font-mono text-xs hover:underline'
      title={id}
    >
      {short ? id.slice(i + 1) : <AccountKey id={id} />}
    </Link>
  )
}

/** "2022-09-04 12:53" may break between date and time in a tight table, never inside either. */
export function DateTime({ value }: { value: string }) {
  const [date, time] = value.split(' ')
  return (
    <span className='whitespace-normal'>
      <span className='whitespace-nowrap'>{date}</span>{' '}
      <span className='whitespace-nowrap'>{time}</span>
    </span>
  )
}

/** Explains the unlinked accounts next to a table that uses <AccountLink published>. */
export function UnpublishedNote() {
  return (
    <p className='mt-2 text-xs text-muted-foreground'>
      Accounts without a link: profile not published (only accounts that appear
      in a round trip have one).
    </p>
  )
}

/* ---------------- Window slider ---------------- */

export function WindowSlider({
  value,
  onChange,
  min = 1,
  max = 72,
}: {
  value: number
  onChange: (v: number) => void
  min?: number
  max?: number
}) {
  return (
    <div className='flex flex-wrap items-center gap-x-3 gap-y-1'>
      <span className='text-sm whitespace-nowrap text-muted-foreground'>
        Max gap between steps
      </span>
      <span className='flex items-center gap-3'>
        <input
          type='range'
          min={min}
          max={max}
          step={1}
          value={value}
          onChange={(e) => onChange(Number(e.target.value))}
          className='w-40 accent-[var(--viz-method)] md:w-56'
          aria-label='Detection window in hours'
        />
        <span className='w-12 text-sm font-semibold tabular-nums'>{value} h</span>
      </span>
    </div>
  )
}

/** Debounce a fast-changing value (slider) before it hits the API. */
export function useDebounced<T>(value: T, ms = 250) {
  const [v, setV] = useState(value)
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms)
    return () => clearTimeout(t)
  }, [value, ms])
  return v
}

/** True once `on` has lasted `ms`: a fast answer never flashes a waiting state. */
export function useSlow(on: boolean, ms = 1500) {
  const [slow, setSlow] = useState(false)
  useEffect(() => {
    if (!on) return
    const t = setTimeout(() => setSlow(true), ms)
    return () => {
      clearTimeout(t)
      setSlow(false)
    }
  }, [on, ms])
  return slow
}

export function Legend({
  items,
}: {
  items: { label: string; color: string; dashed?: boolean }[]
}) {
  return (
    <div className='flex flex-wrap items-center gap-4 text-xs text-muted-foreground'>
      {items.map((i) => (
        <span key={i.label} className='inline-flex items-center gap-1.5'>
          <span
            className='inline-block h-0.5 w-5'
            style={{
              background: i.dashed
                ? `repeating-linear-gradient(90deg, ${i.color} 0 5px, transparent 5px 8px)`
                : i.color,
              height: 3,
            }}
          />
          {i.label}
        </span>
      ))}
    </div>
  )
}
