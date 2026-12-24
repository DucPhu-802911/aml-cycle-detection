import { type ReactNode, useEffect, useRef, useState } from 'react'
import { Link } from '@tanstack/react-router'
import {
  AlertTriangle,
  ArrowRight,
  CircleDashed,
  Loader2,
  SearchX,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { Badge } from '@/components/ui/badge'
import { Card } from '@/components/ui/card'
import { Switch } from '@/components/ui/switch'
import { Breadcrumbs } from '@/components/layout/breadcrumbs'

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
  crumb,
  description,
  actions,
  home,
  children,
}: {
  title: ReactNode
  /** the end of the path above the title, when it is shorter than the title */
  crumb?: ReactNode
  description?: ReactNode
  actions?: ReactNode
  /** the home page has no path */
  home?: boolean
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
      {!home && <Breadcrumbs current={crumb ?? title} />}
      <div className='mb-4 flex flex-wrap items-center justify-between gap-x-3 gap-y-3 sm:mb-6 sm:gap-x-8'>
        <div className='max-w-3xl space-y-1.5'>
          <h1 ref={heading} className='text-[1.625rem] leading-tight font-bold wrap-anywhere sm:text-[2.375rem]'>
            {title}
          </h1>
          {description && <p className='text-[0.9375rem] leading-relaxed text-muted-foreground'>{description}</p>}
        </div>
        {actions && <div className='flex flex-wrap items-center gap-x-4 gap-y-2'>{actions}</div>}
      </div>
      <div className='space-y-3 sm:space-y-6'>{children}</div>
    </>
  )
}

/** "Open queue →": the way from a block to its tool. */
export function More({ to, hash, children }: { to: string; hash?: string; children: ReactNode }) {
  return (
    <Link to={to} hash={hash} className='inline-flex items-center gap-2.5 rounded text-[13px] font-semibold whitespace-nowrap text-link hover:underline'>
      {children} <ArrowRight className='size-4' />
    </Link>
  )
}

/** A labelled bar, the length relative to the longest one of its group. */
export function Bar({ label, value, share, color = 'bg-viz-method' }: { label: ReactNode; value: ReactNode; share: number; color?: string }) {
  return (
    <div className='space-y-2'>
      <div className='flex justify-between gap-3 text-[13px] font-semibold'>
        <span>{label}</span>
        <span className='tabular-nums'>{value}</span>
      </div>
      <div className='h-2.75 overflow-hidden rounded-[0.3125rem] bg-muted'>
        <div className={cn('h-full rounded-[0.3125rem]', color)} style={{ width: `${Math.min(100, Math.max(0, share * 100))}%` }} />
      </div>
    </div>
  )
}

export function SnapshotNote({ show }: { show: boolean }) {
  const slow = useSlow(show)
  if (!slow) return null
  return (
    <div className='flex items-center gap-2 rounded-xl bg-soft px-4 py-2.5 text-xs text-foreground'>
      <CircleDashed className='size-3.5 shrink-0 animate-spin' />
      Showing saved results while the free API server wakes up. Live data replaces
      them by itself.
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
    <Card className={cn('gap-0 px-4 py-5 sm:px-6 sm:py-6', className)}>
      <div className='flex items-center justify-between gap-2 text-[13px] leading-snug font-semibold'>
        {label}
        {icon && <span className='text-link'>{icon}</span>}
      </div>
      <div className='mt-2.5 font-display text-2xl leading-tight font-bold tracking-[-0.02em] sm:text-[1.75rem]'>{value}</div>
      {hint && <p className='mt-1.5 text-xs text-muted-foreground'>{hint}</p>}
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
      <div className='rounded-[1.25rem] bg-card p-6 text-sm text-muted-foreground'>
        <SearchX className='mb-2 size-4' />
        <span className='font-medium text-foreground'>Not found.</span>{' '}
        {notFound}
      </div>
    )
  }
  return (
    <div className='rounded-[1.25rem] bg-card p-6 text-sm text-muted-foreground'>
      <AlertTriangle className='mb-2 size-4 text-status-critical' />
      Could not load data ({String((error as Error)?.message ?? error)}). The
      free API server may still be waking up — this page keeps trying by itself.
    </div>
  )
}

/* ---------------- Badges ---------------- */

export type Band = 'High' | 'Medium' | 'Low'

/** Red is for high risk only. */
export function BandPill({ band, children }: { band: Band; children: ReactNode }) {
  const color = { High: 'bg-risk-soft text-risk', Medium: 'bg-warn-soft text-warn', Low: 'bg-mint text-mint-ink' }[band]
  return (
    <span
      title={`${band} risk`}
      className={cn('inline-flex h-7 w-fit items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-bold whitespace-nowrap tabular-nums', color)}
    >
      <span className='size-1.75 rounded-full bg-current' />
      {children}
    </span>
  )
}

/** The band is written out for screen readers and on hover. */
export function RiskBadge({ score, long }: { score: number | null | undefined; long?: boolean }) {
  if (score === null || score === undefined) return <span>–</span>
  const band = score >= 75 ? 'High' : score >= 45 ? 'Medium' : 'Low'
  return (
    <BandPill band={band}>
      {long ? `${band} risk · ${score} / 100` : score}
      {!long && <span className='sr-only'> {band}</span>}
    </BandPill>
  )
}

export function LabelBadge({ laundering }: { laundering: boolean }) {
  const show = useAppStore((s) => s.showLabels)
  if (!show) return <span className='text-xs text-muted-foreground'>hidden</span>
  return laundering ? (
    <Badge variant='outline' className='bg-risk-soft text-risk'>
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
      className='text-[13px] font-semibold whitespace-nowrap text-link tabular-nums hover:underline'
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
        className='text-[13px] text-muted-foreground tabular-nums'
        title={`${id} · profile not published`}
      >
        {short ? id.slice(i + 1) : <AccountKey id={id} />}
      </span>
    )
  return (
    <Link
      to='/accounts/$accountId'
      params={{ accountId: id }}
      className='text-[13px] tabular-nums hover:underline'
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
          className='w-40 accent-primary md:w-56'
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
