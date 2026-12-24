import { useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { ChevronRight, type LucideIcon, ScanSearch, UserSearch, X } from 'lucide-react'
import { useSearch } from '@/context/search-provider'
import { Command, CommandEmpty, CommandItem, CommandList } from '@/components/ui/command'
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { Command as CommandPrimitive } from 'cmdk'
import { FEATURED_CYCLE, TOOLS } from './layout/tools'

/** "c3 289", "C3-00289" -> C3-00289 */
// eslint-disable-next-line react-refresh/only-export-components
export function cycleId(text: string) {
  const m = /^c([23])[-\s]?(\d{1,5})$/i.exec(text.trim())
  return m && `C${m[1]}-${m[2].padStart(5, '0')}`
}

/** The site's menu: every tool, and any cycle or account by its number. */
export function CommandMenu() {
  const { open, setOpen } = useSearch()
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent
        showCloseButton={false}
        overlayClassName='bg-transparent max-sm:bg-[#071226]/40'
        className='top-3 left-1/2 max-h-[calc(100svh-1.5rem)] max-w-[calc(100%-1.5rem)] translate-y-0 gap-0 overflow-hidden rounded-[1.25rem] p-4 data-[state=closed]:zoom-out-100 data-[state=open]:zoom-in-100 sm:top-18 sm:max-w-185 lg:right-[max(2rem,calc((100vw-1324px)/2))] lg:left-auto lg:translate-x-0'
      >
        <DialogTitle className='sr-only'>Find a tool or cycle</DialogTitle>
        <DialogDescription className='sr-only'>Type to filter, arrow keys to move, Enter to open.</DialogDescription>
        <Panel close={() => setOpen(false)} />
      </DialogContent>
    </Dialog>
  )
}

function Panel({ close }: { close: () => void }) {
  const navigate = useNavigate()
  const [text, setText] = useState('')
  const id = cycleId(text)
  const account = !id && /\d/.test(text) && text.trim().length >= 3 ? text.trim() : null
  const go = (to: string, extra: object = {}) => {
    close()
    void navigate({ to, ...extra } as never)
  }
  return (
    <Command className='overflow-visible rounded-none bg-transparent' loop>
      <div className='mb-2 flex items-center gap-3'>
        <CommandPrimitive.Input
          value={text}
          onValueChange={setText}
          placeholder='Find a tool or cycle…'
          aria-label='Find a tool or cycle'
          className='h-12 min-w-0 flex-1 rounded-xl bg-muted px-4 text-[15px] outline-2 outline-transparent placeholder:text-muted-foreground focus:outline-foreground'
        />
        <DialogClose className='rounded-md p-1.5 hover:bg-muted' aria-label='Close'>
          <X className='size-4.5' />
        </DialogClose>
      </div>
      <CommandList className='max-h-[calc(100svh-7rem)] [&_[cmdk-list-sizer]]:grid sm:[&_[cmdk-list-sizer]]:grid-cols-2 sm:[&_[cmdk-list-sizer]]:gap-x-3'>
        <CommandEmpty className='col-span-full py-8 text-center text-sm text-muted-foreground'>
          Nothing matches. Cycle numbers look like {FEATURED_CYCLE}.
        </CommandEmpty>
        {id && <Row icon={ScanSearch} title={id} value={`${text} ${id}`} onSelect={() => go('/cycles/$cycleId', { params: { cycleId: id } })} />}
        {account && (
          <Row
            icon={UserSearch}
            title={`Accounts with “${account}”`}
            value={`${text} accounts`}
            onSelect={() => go('/accounts', { search: { q: account } })}
          />
        )}
        {TOOLS.map((t) => (
          <Row key={t.title} icon={t.icon} title={t.title} value={`${t.title} ${t.words ?? ''}`} onSelect={() => go(t.to, { hash: t.hash })} />
        ))}
        {!text && (
          <Row
            icon={ScanSearch}
            title={FEATURED_CYCLE}
            value={FEATURED_CYCLE}
            onSelect={() => go('/cycles/$cycleId', { params: { cycleId: FEATURED_CYCLE } })}
          />
        )}
      </CommandList>
    </Command>
  )
}

function Row({ icon: Icon, title, value, onSelect }: { icon: LucideIcon; title: string; value: string; onSelect: () => void }) {
  return (
    <CommandItem value={value} onSelect={onSelect} className='cursor-pointer gap-3.5 rounded-xl p-1.5 pe-3 text-sm font-semibold'>
      <span className='grid size-9 shrink-0 place-items-center rounded-[0.625rem] bg-soft text-link'>
        <Icon className='size-5 text-link' />
      </span>
      <span className='min-w-0 flex-1 truncate'>{title}</span>
      <ChevronRight className='size-4' />
    </CommandItem>
  )
}
