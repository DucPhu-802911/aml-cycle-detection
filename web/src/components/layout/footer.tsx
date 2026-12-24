import { Link } from '@tanstack/react-router'
import { ArrowUpRight, House, Search } from 'lucide-react'
import { useSearch } from '@/context/search-provider'
import { GITHUB_URL, GithubIcon } from '@/components/shared'
import { FEATURED_CYCLE } from './tools'

const item = 'inline-flex items-center gap-1.5 rounded-md sm:gap-2 font-medium hover:underline'

export function Footer() {
  const { setOpen } = useSearch()
  return (
    <footer className='wrap flex flex-wrap items-center justify-between gap-x-6 gap-y-4 pb-9 text-[13px] text-muted-foreground'>
      <p>IBM AML HI-Small · Synthetic data · Labels for evaluation only</p>
      <nav aria-label='Footer' className='flex flex-wrap items-center gap-x-3.5 gap-y-3 sm:gap-x-5'>
        <button type='button' onClick={() => setOpen(true)} className={item}>
          <Search className='size-4' /> All tools
        </button>
        <Link to='/cycles/$cycleId' params={{ cycleId: FEATURED_CYCLE }} className={`${item} text-link`}>
          {FEATURED_CYCLE} <ArrowUpRight className='size-4' />
        </Link>
        <a href={GITHUB_URL} target='_blank' rel='noreferrer' className={item}>
          <GithubIcon className='size-4' /> Source code
        </a>
        <Link to='/' className={item}>
          <House className='size-4' /> Home
        </Link>
      </nav>
    </footer>
  )
}
