import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Moon, Search, Sun } from 'lucide-react'
import { apiUrl } from '@/lib/api'
import { cn } from '@/lib/utils'
import { useSearch } from '@/context/search-provider'
import { useTheme } from '@/context/theme-provider'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'

export function Header() {
  return (
    <header className='sticky top-0 z-40 bg-card'>
      <div className='wrap flex h-14 items-center gap-3 sm:h-19'>
        <Link to='/' aria-label='RoundTrip AML, home' className='me-auto flex items-center gap-2.5 rounded-lg'>
          <Logo className='size-7 sm:size-9' />
          <span className='font-display text-lg font-bold tracking-[-0.03em] whitespace-nowrap sm:text-xl'>
            RoundTrip <span className='font-medium text-link'>AML</span>
          </span>
        </Link>
        <SearchButton />
        <DemoBank />
        <ThemeButton />
      </div>
    </header>
  )
}

function Logo({ className }: { className?: string }) {
  return <img src='/favicon.svg' alt='' width={36} height={36} className={className} />
}

function SearchButton() {
  const { setOpen } = useSearch()
  const mac = typeof navigator !== 'undefined' && /Mac|iP/.test(navigator.platform)
  return (
    <button
      type='button'
      onClick={() => setOpen(true)}
      aria-keyshortcuts='Meta+K Control+K'
      aria-label='Find a tool or cycle'
      className='flex h-9 items-center gap-2.5 rounded-[0.625rem] bg-muted px-3 text-[13px] text-muted-foreground transition-colors hover:bg-accent sm:h-10 md:w-70'
    >
      <Search className='size-4.5 shrink-0' />
      <span className='hidden md:inline'>Find a tool or cycle</span>
      <kbd className='ms-auto hidden rounded-md bg-card px-1.5 py-0.5 font-sans text-[11px] font-semibold text-foreground md:inline'>
        {mac ? '⌘ K' : 'Ctrl K'}
      </kbd>
    </button>
  )
}

/** The way to the bank's own alerts. The dot says whether the API behind every page answers. */
function DemoBank() {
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
  const text = { live: 'API live', waking: slow ? 'API is waking up' : 'Connecting to the API', down: 'API offline' }[state]
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          to='/monitoring/alerts'
          className='hidden items-center gap-1.5 rounded-lg px-2 py-2 text-[13px] font-medium text-mint-ink hover:underline sm:inline-flex'
        >
          <span
            className={cn(
              'size-1.75 rounded-full',
              state === 'live' ? 'bg-status-good' : state === 'down' ? 'bg-status-critical' : 'animate-pulse bg-status-warning'
            )}
          />
          Demo bank
          <span className='sr-only'>, {text}</span>
        </Link>
      </TooltipTrigger>
      <TooltipContent className='max-w-xs'>
        {text}. The API runs on a free server that sleeps when idle; the first request can take up to a minute, and the
        pages show saved results meanwhile.
      </TooltipContent>
    </Tooltip>
  )
}

function ThemeButton() {
  const { resolvedTheme, setTheme } = useTheme()
  const dark = resolvedTheme === 'dark'
  useEffect(() => {
    document.querySelector("meta[name='theme-color']")?.setAttribute('content', dark ? '#0f1e3a' : '#ffffff')
  }, [dark])
  return (
    <Button
      variant='ghost'
      size='icon'
      className='-me-2 size-9 rounded-full'
      onClick={() => setTheme(dark ? 'light' : 'dark')}
      aria-label={dark ? 'Use the light theme' : 'Use the dark theme'}
    >
      {dark ? <Sun className='size-5' /> : <Moon className='size-5' />}
    </Button>
  )
}
