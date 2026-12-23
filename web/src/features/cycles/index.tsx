import { useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import {
  ArrowDown,
  ArrowUp,
  ChevronLeft,
  ChevronRight,
  Download,
  X,
} from 'lucide-react'
import {
  type CyclePage,
  apiUrl,
  buildPath,
  useApi,
  usePagedApi,
} from '@/lib/api'
import { getAccountCycles, getRiskScore } from '@/lib/risk'
import { currencyShort, fmtAmount, fmtHours, fmtInt, fmtUsd } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  AccountLink,
  CycleLink,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Loading,
  Page,
  RiskBadge,
  WindowSlider,
  useDebounced,
} from '@/components/shared'

type Facets = { payment_formats: string[]; currencies: string[]; days: string[] }

const ALL = '__all'

export function Cycles() {
  const { windowHours, setWindowHours } = useAppStore()
  const navigate = useNavigate()
  const [hops, setHops] = useState(ALL)
  const [format, setFormat] = useState(ALL)
  const [currency, setCurrency] = useState(ALL)
  const [day, setDay] = useState(ALL)
  const [minScore, setMinScore] = useState(ALL)
  const [labelF, setLabelF] = useState(ALL)
  const [minAmount, setMinAmount] = useState('')
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const [sort, setSort] = useState('risk_score_pit')
  const [order, setOrder] = useState<'asc' | 'desc'>('desc')
  const pageSize = 20

  const w = useDebounced(windowHours)
  const q = useDebounced(search.trim(), 400)
  const amt = useDebounced(minAmount, 400)
  const v = (x: string) => (x === ALL ? undefined : x)
  const filters = {
    window: w,
    hops: v(hops),
    min_score: v(minScore),
    payment_format: v(format),
    currency: v(currency),
    min_amount_usd: Number(amt) > 0 ? amt : undefined,
    day: v(day),
    laundering: v(labelF),
    q: q || undefined,
  }
  const data = usePagedApi<CyclePage>(
    buildPath('/api/cycles', { ...filters, page, page_size: pageSize, sort, order })
  )
  const facets = useApi<Facets>('/api/cycles/facets').data

  const reset = () => {
    setHops(ALL); setFormat(ALL); setCurrency(ALL); setDay(ALL)
    setMinScore(ALL); setLabelF(ALL); setMinAmount(''); setSearch(''); setPage(1)
  }
  const set = (fn: (s: string) => void) => (s: string) => {
    fn(s)
    setPage(1)
  }
  const toggleSort = (col: string) => {
    if (sort === col) setOrder(order === 'desc' ? 'asc' : 'desc')
    else {
      setSort(col)
      setOrder('desc')
    }
    setPage(1)
  }
  const total = data.data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / pageSize))

  return (
    <Page
      title='Cycle explorer'
      description='Every round trip found by the pipeline. Filters run as SQL in DuckDB on the API; the window slider is exact for any value from 1 to 72 hours because each cycle stores its largest step gap.'
      actions={<WindowSlider value={windowHours} onChange={(x) => { setWindowHours(x); setPage(1) }} />}
    >
      <Card>
        <CardContent className='space-y-4'>
          <div className='flex flex-wrap items-center gap-2'>
            <Input
              placeholder='Cycle ID or exact account (bank_account)…'
              value={search}
              onChange={(e) => { setSearch(e.target.value); setPage(1) }}
              className='h-8 w-full sm:w-72'
            />
            <Filter value={hops} onChange={set(setHops)} label='Hops' options={[['2', '2 hops'], ['3', '3 hops']]} />
            <Filter value={minScore} onChange={set(setMinScore)} label='Risk' options={[['75', 'High (≥ 75)'], ['45', 'Medium+ (≥ 45)']]} />
            <Filter value={format} onChange={set(setFormat)} label='Payment' options={(facets?.payment_formats ?? []).map((f) => [f, f])} />
            <Filter value={currency} onChange={set(setCurrency)} label='Currency' options={(facets?.currencies ?? []).map((c) => [c, c])} />
            <Filter value={day} onChange={set(setDay)} label='Start day' options={(facets?.days ?? []).map((c) => [c, c])} />
            <Filter value={labelF} onChange={set(setLabelF)} label='Ground truth' options={[['true', 'Laundering'], ['false', 'Normal']]} />
            <Input
              placeholder='Min amount (USD)'
              type='number'
              value={minAmount}
              onChange={(e) => { setMinAmount(e.target.value); setPage(1) }}
              className='h-8 w-36'
            />
            <Button variant='ghost' size='sm' onClick={reset}>
              <X className='size-4' /> Reset
            </Button>
            <div className='ms-auto flex items-center gap-3'>
              <LabelToggle />
              <Button variant='outline' size='sm' asChild>
                <a href={apiUrl(buildPath('/api/cycles/export.csv', { ...filters, sort, order }))}>
                  <Download className='size-4' /> CSV
                </a>
              </Button>
            </div>
          </div>

          <div className='text-sm text-muted-foreground'>
            {fmtInt(total)} cycles match · page {page} of {pages}
          </div>

          {!data.data && data.isLoading && <Loading />}
          {!data.data && data.isError && <ErrorBox error={data.error} />}
          {data.data && (
            <div className={cn('overflow-x-auto rounded-md border', data.isFetching && 'opacity-70')}>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cycle</TableHead>
                    <SortHead col='risk_score_pit' label='Risk (PIT 7d)' {...{ sort, order, toggleSort }} />
                    <SortHead col='risk_score_batch' label='Batch' {...{ sort, order, toggleSort }} />
                    <TableHead>Path (account · bank)</TableHead>
                    <SortHead col='start_ts' label='Start' {...{ sort, order, toggleSort }} />
                    <SortHead col='duration_h' label='Duration' {...{ sort, order, toggleSort }} />
                    <SortHead col='amount_usd' label='Amount out (by USD)' {...{ sort, order, toggleSort }} />
                    <TableHead>Returned</TableHead>
                    <TableHead>Format</TableHead>
                    <SortHead col='account_cycles_pit' label='Acct cycles (7d)' {...{ sort, order, toggleSort }} />
                    <TableHead>Ground truth</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.data.rows.map((r) => (
                    <TableRow
                      key={r.cycle_id}
                      className='cursor-pointer'
                      onClick={(e) => {
                        if ((e.target as HTMLElement).closest('a')) return
                        navigate({ to: '/cycles/$cycleId', params: { cycleId: r.cycle_id } })
                      }}
                    >
                      <TableCell><CycleLink id={r.cycle_id} /></TableCell>
                      <TableCell><RiskBadge score={getRiskScore(r, 'pit')} /></TableCell>
                      <TableCell className='text-xs text-muted-foreground tabular-nums'>{getRiskScore(r, 'batch')}</TableCell>
                      <TableCell>
                        <div className='flex flex-wrap items-center gap-1'>
                          {[...r.path, r.path[0]].map((a, i) => (
                            <span key={i} className='inline-flex items-center gap-1'>
                              {i > 0 && <span className='text-muted-foreground'>→</span>}
                              <AccountLink id={a} short />
                            </span>
                          ))}
                        </div>
                      </TableCell>
                      <TableCell className='text-xs whitespace-nowrap tabular-nums'>{r.start_ts}</TableCell>
                      <TableCell className='tabular-nums'>{fmtHours(r.duration_h)}</TableCell>
                      <TableCell className='text-end whitespace-nowrap tabular-nums'>
                        {fmtAmount(r.amount_out, r.currency_out)}
                        {r.amount_usd !== undefined && r.currency_out !== 'US Dollar' && (
                          <div className='text-xs text-muted-foreground'>≈ {fmtUsd(r.amount_usd)}</div>
                        )}
                      </TableCell>
                      <TableCell className='tabular-nums'>
                        {r.return_ratio === null ? (
                          <span className='text-xs text-muted-foreground'>{currencyShort(r.currency_back)}</span>
                        ) : r.return_ratio > 10 ? (
                          '> 10×'
                        ) : (
                          `${Math.round(r.return_ratio * 100)}%`
                        )}
                      </TableCell>
                      <TableCell>
                        <div className='flex gap-1'>
                          {r.payment_formats.map((f) => (
                            <Badge key={f} variant='secondary'>{f}</Badge>
                          ))}
                        </div>
                      </TableCell>
                      <TableCell className='text-center tabular-nums'>{getAccountCycles(r, 'pit')}</TableCell>
                      <TableCell><LabelBadge laundering={r.is_laundering} /></TableCell>
                    </TableRow>
                  ))}
                  {data.data.rows.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={11} className='py-10 text-center text-muted-foreground'>
                        No cycle matches these filters.
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </div>
          )}

          <div className='flex items-center justify-end gap-2'>
            <Button variant='outline' size='sm' disabled={page <= 1} onClick={() => setPage(page - 1)}>
              <ChevronLeft className='size-4' /> Prev
            </Button>
            <Button variant='outline' size='sm' disabled={page >= pages} onClick={() => setPage(page + 1)}>
              Next <ChevronRight className='size-4' />
            </Button>
          </div>
        </CardContent>
      </Card>
    </Page>
  )
}

function Filter({
  value,
  onChange,
  label,
  options,
}: {
  value: string
  onChange: (v: string) => void
  label: string
  options: string[][]
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger size='sm' className={cn('h-8 min-w-28', value !== ALL && 'border-viz-method')}>
        <SelectValue placeholder={label} />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{label}: all</SelectItem>
        {options.map(([v, l]) => (
          <SelectItem key={v} value={v}>
            {l}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

function SortHead({
  col,
  label,
  sort,
  order,
  toggleSort,
}: {
  col: string
  label: string
  sort: string
  order: string
  toggleSort: (c: string) => void
}) {
  return (
    <TableHead>
      <button
        className='inline-flex items-center gap-1 whitespace-nowrap hover:text-foreground'
        onClick={() => toggleSort(col)}
      >
        {label}
        {sort === col && (order === 'desc' ? <ArrowDown className='size-3' /> : <ArrowUp className='size-3' />)}
      </button>
    </TableHead>
  )
}
