import * as React from 'react'
import { cn } from '@/lib/utils'

/** `stack`: on a phone each row becomes a block of wrapped values instead of a table that scrolls sideways. */
function Table({ className, stack, ...props }: React.ComponentProps<'table'> & { stack?: boolean }) {
  const table = React.useRef<HTMLTableElement>(null)
  // A stacked row has no header above it, so every cell carries the name of its column.
  React.useLayoutEffect(() => {
    if (!stack || !table.current?.tHead) return
    const names = Array.from(table.current.tHead.rows[0].cells, (c) => c.textContent?.trim() ?? '')
    for (const row of table.current.tBodies[0].rows)
      Array.from(row.cells).forEach((cell, i) => cell.setAttribute('data-label', cell.colSpan > 1 ? '' : names[i]))
  })
  return (
    <div data-slot='table-container' className='relative w-full overflow-x-auto'>
      <table ref={table} data-slot='table' className={cn('w-full caption-bottom text-sm', stack && 'stacked', className)} {...props} />
    </div>
  )
}

function TableHeader({ className, ...props }: React.ComponentProps<'thead'>) {
  return (
    <thead
      data-slot='table-header'
      className={cn('text-xs [&_tr]:hover:bg-transparent', className)}
      {...props}
    />
  )
}

function TableBody({ className, ...props }: React.ComponentProps<'tbody'>) {
  return (
    <tbody
      data-slot='table-body'
      className={cn(className)}
      {...props}
    />
  )
}

function TableFooter({ className, ...props }: React.ComponentProps<'tfoot'>) {
  return (
    <tfoot
      data-slot='table-footer'
      className={cn(
        'font-medium',
        className
      )}
      {...props}
    />
  )
}

function TableRow({ className, ...props }: React.ComponentProps<'tr'>) {
  return (
    <tr
      data-slot='table-row'
      className={cn(
        'transition-colors hover:bg-muted/70 data-[state=selected]:bg-muted',
        className
      )}
      {...props}
    />
  )
}

function TableHead({ className, ...props }: React.ComponentProps<'th'>) {
  return (
    <th
      data-slot='table-head'
      className={cn(
        'h-9 bg-muted px-2.5 text-start align-middle font-semibold whitespace-nowrap text-muted-foreground first:rounded-l-[0.625rem] first:ps-3 last:rounded-r-[0.625rem] last:pe-3 *:[[role=checkbox]]:translate-y-0.5',
        className
      )}
      {...props}
    />
  )
}

function TableCell({ className, ...props }: React.ComponentProps<'td'>) {
  return (
    <td
      data-slot='table-cell'
      className={cn(
        'px-2.5 py-3 align-middle whitespace-nowrap first:rounded-l-[0.625rem] first:ps-3 last:rounded-r-[0.625rem] last:pe-3 *:[[role=checkbox]]:translate-y-0.5',
        className
      )}
      {...props}
    />
  )
}

function TableCaption({
  className,
  ...props
}: React.ComponentProps<'caption'>) {
  return (
    <caption
      data-slot='table-caption'
      className={cn('mt-4 text-sm text-muted-foreground', className)}
      {...props}
    />
  )
}

export {
  Table,
  TableHeader,
  TableBody,
  TableFooter,
  TableHead,
  TableRow,
  TableCell,
  TableCaption,
}
