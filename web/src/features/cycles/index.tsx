import { useEffect } from 'react'
import { getRouteApi } from '@tanstack/react-router'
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
import {
  type CycleSort,
  type CyclesSearch,
  parseCyclesSearch,
  useLastSearch,
} from '@/lib/list-search'
import { getAccountCycles, getRiskScore } from '@/lib/risk'
import { currencyShort, fmtAmount, fmtHours, fmtInt, fmtUsd } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useAppStore } from '@/stores/app-store'
import { useDraft } from '@/hooks/use-draft'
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
  DateTime,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Loading,
  Page,
  RiskBadge,
  SnapshotNote,
  WindowSlider,
  useSlow,
} from '@/components/shared'

type Facets = { payment_formats: string[]; currencies: string[]; days: string[] }

const ALL = '__all'
const route = getRouteApi('/_app/cycles/')

export function Cycles() {
  const { windowHours, setWindowHours } = useAppStore()
  const url = route.useSearch()
  const navigate = route.useNavigate()
  const { page = 1, sort = 'risk_score_pit', order = 'desc' } = url
  const pageSize = 20
  const w = url.window ?? windowHours

  /** Every change but a page change starts again at page 1. */
  const update = (patch: CyclesSearch) =>
    void navigate({
      search: (prev) => ({ ...prev, page: undefined, ...patch }),
      replace: true,
      resetScroll: false,
    })
  const [search, setSearch] = useDraft(url.q ?? '', (q) => update({ q: q || undefined }))
  const [minAmount, setMinAmount] = useDraft(url.min?.toString() ?? '', (v) =>
    update({ min: Number(v) > 0 ? Number(v) : undefined })
  )
  const [window, setWindow] = useDraft(
    w,
    (x) => {
      setWindowHours(x)
      update({ window: x })
    },
    250
  )
  // The window is shared by all pages: the URL wins, and always carries it so that a link shows the same list.
  useEffect(() => {
    if (url.window !== undefined) setWindowHours(url.window)
    else
      void navigate({
        search: (prev) => ({ ...prev, window: useAppStore.getState().windowHours }),
        replace: true,
        resetScroll: false,
      })
  }, [url.window, setWindowHours, navigate])
  useEffect(() => useLastSearch.setState({ cycles: url }), [url])

  const filters = {
    window: w,
    hops: url.hops,
    min_score: url.risk,
    payment_format: url.format,
    currency: url.currency,
    min_amount_usd: url.min,
    day: url.day,
    laundering: url.truth,
    q: url.q?.trim() || undefined,
  }
  const data = usePagedApi<CyclePage>(
    buildPath('/api/cycles', { ...filters, page, page_size: pageSize, sort, order })
  )
  const facets = useApi<Facets>('/api/cycles/facets').data

  const reset = () => {
    setSearch('')
    setMinAmount('')
    void navigate({ search: { window: w }, replace: true, resetScroll: false })
  }
  const pick = (key: 'hops' | 'risk' | 'format' | 'currency' | 'day' | 'truth') => ({
    value: url[key]?.toString() ?? ALL,
    onChange: (v: string) => update(parseCyclesSearch({ ...url, page: undefined, [key]: v === ALL ? undefined : v })),
  })
  const toggleSort = (col: CycleSort) =>
    update({
      sort: col === 'risk_score_pit' ? undefined : col,
      order: sort === col && order === 'desc' ? 'asc' : undefined,
    })
  const waiting = useSlow(data.isPrevious)
  const shown = waiting ? undefined : data.data
  const total = data.data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / pageSize))
  // An old link can point past the last page.
  const tooFar = !!data.data && !data.isPrevious && !data.usingSnapshot && page > pages
  useEffect(() => {
    if (tooFar) void navigate({ search: (prev) => ({ ...prev, page: pages }), replace: true })
  }, [tooFar, pages, navigate])

  return (
    <Page
      title='Cycle explorer'
      description='Every round trip found by the pipeline. Filters run as SQL in DuckDB on the API; the window slider is exact for any value from 1 to 72 hours because each cycle stores its largest step gap.'
      actions={<WindowSlider value={window} onChange={setWindow} />}
    >
      <SnapshotNote show={data.usingSnapshot} />
      <Card>
        <CardContent className='space-y-4'>
          <div className='flex flex-wrap items-center gap-2'>
            <Input
              placeholder='Cycle ID or account number…'
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className='h-8 w-full sm:w-72'
            />
            <Filter {...pick('hops')} label='Hops' options={[['2', '2 hops'], ['3', '3 hops']]} />
            <Filter {...pick('risk')} label='Risk' options={[['75', 'High (≥ 75)'], ['45', 'Medium+ (≥ 45)']]} />
            <Filter {...pick('format')} label='Payment' options={(facets?.payment_formats ?? []).map((f) => [f, f])} />
            <Filter {...pick('currency')} label='Currency' options={(facets?.currencies ?? []).map((c) => [c, c])} />
            <Filter {...pick('day')} label='Start day' options={(facets?.days ?? []).map((c) => [c, c])} />
            <Filter {...pick('truth')} label='Ground truth' options={[['true', 'Laundering'], ['false', 'Normal']]} />
            <Input
              placeholder='Min amount (USD)'
              type='number'
              value={minAmount}
              onChange={(e) => setMinAmount(e.target.value)}
              className='h-8 w-44'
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
            {data.isPrevious
              ? 'Updating the list…'
              : shown && `${fmtInt(total)} cycles match · page ${page} of ${pages}`}
          </div>

          {!shown && !data.isError && (
            <Loading label={waiting ? 'Waiting for the API server…' : undefined} />
          )}
          {!shown && data.isError && <ErrorBox error={data.error} />}
          {shown && (
            <div
              aria-busy={data.isPrevious}
              className={cn('overflow-x-auto rounded-md border', data.isFetching && 'opacity-70')}
            >
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cycle</TableHead>
                    <SortHead col='risk_score_pit' label='Risk (PIT 7d)' {...{ sort, order, toggleSort }} />
                    <SortHead col='risk_score_batch' label='Batch' {...{ sort, order, toggleSort }} />
                    <TableHead>Path</TableHead>
                    <SortHead col='start_ts' label='Start' {...{ sort, order, toggleSort }} />
                    <SortHead col='duration_h' label='Duration' {...{ sort, order, toggleSort }} />
                    <SortHead col='amount_usd' label='Amount out (by USD)' {...{ sort, order, toggleSort }} />
                    <TableHead>Returned</TableHead>
                    <TableHead>Format</TableHead>
                    <SortHead col='account_cycles_pit' label='Acct cycles (7d)' {...{ sort, order, toggleSort }} />
                    <TableHead className='whitespace-normal'>Ground truth</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {shown.rows.map((r) => (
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
                      <TableCell className='text-xs tabular-nums'><DateTime value={r.start_ts} /></TableCell>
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
                  {shown.rows.length === 0 && (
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
            <Button variant='outline' size='sm' disabled={page <= 1} onClick={() => update({ page: page - 1 })}>
              <ChevronLeft className='size-4' /> Prev
            </Button>
            <Button variant='outline' size='sm' disabled={data.isPrevious || page >= pages} onClick={() => update({ page: page + 1 })}>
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
  col: CycleSort
  label: string
  sort: string
  order: string
  toggleSort: (c: CycleSort) => void
}) {
  return (
    <TableHead>
      <button
        className='inline-flex items-center gap-1 text-start whitespace-normal hover:text-foreground'
        onClick={() => toggleSort(col)}
      >
        {label}
        {sort === col && (order === 'desc' ? <ArrowDown className='size-3 shrink-0' /> : <ArrowUp className='size-3 shrink-0' />)}
      </button>
    </TableHead>
  )
}
