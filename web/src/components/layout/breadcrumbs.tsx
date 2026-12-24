import { type ReactNode } from 'react'
import { Link, useCanGoBack, useLocation, useRouter } from '@tanstack/react-router'
import { ArrowLeft, ChevronRight } from 'lucide-react'
import { useLastSearch } from '@/lib/list-search'
import { toolOf } from './tools'

/** Back, the home page, the list a detail page belongs to, and the page itself. */
export function Breadcrumbs({ current }: { current: ReactNode }) {
  const router = useRouter()
  const canGoBack = useCanGoBack()
  const pathname = useLocation({ select: (l) => l.pathname })
  const last = useLastSearch()
  const parent = toolOf(pathname)
  const search = parent?.to === '/cycles' ? last.cycles : parent?.to === '/accounts' ? last.accounts : undefined
  const link = 'rounded font-medium text-link hover:underline'
  return (
    <nav aria-label='Path' className='mb-5 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[13px] text-muted-foreground'>
      <button
        type='button'
        className={`${link} inline-flex items-center gap-2.5`}
        onClick={() => (canGoBack ? router.history.back() : void router.navigate({ to: parent?.to ?? '/', search }))}
      >
        <ArrowLeft className='size-4' /> Back
      </button>
      <ChevronRight className='size-3.5' aria-hidden />
      <Link to='/' className={link}>
        Overview
      </Link>
      {parent && (
        <>
          <ChevronRight className='hidden size-3.5 sm:block' aria-hidden />
          <Link to={parent.to} search={search} className={`${link} hidden sm:inline`}>
            {parent.title}
          </Link>
        </>
      )}
      <ChevronRight className='size-3.5' aria-hidden />
      <span aria-current='page' className='min-w-0 truncate'>
        {current}
      </span>
    </nav>
  )
}
