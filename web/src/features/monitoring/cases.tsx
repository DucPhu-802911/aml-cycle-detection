import { useMemo, useState } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { AlertTriangle, Loader2, RefreshCw, ShieldAlert } from 'lucide-react'
import {
  type CaseStatus,
  type KeysetCursor,
  isMonitoringApiError,
  shouldRetryMonitoringQuery,
} from '@/lib/monitoring-api'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Loading } from '@/components/shared'
import { CaseStatusBadge, DecisionBadge } from './components/badges'
import { MonitoringShell } from './components/monitoring-shell'
import { formatUtcTimestamp, shortUuid } from './format'
import { useMonitoring } from './use-monitoring'

type CaseStatusFilter = CaseStatus | 'all'

const STATUS_OPTIONS: { value: CaseStatusFilter; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'open', label: 'Open' },
  { value: 'under_review', label: 'Under review' },
  { value: 'closed', label: 'Closed' },
]

const PAGE_LIMIT = 50

export function MonitoringCases() {
  return (
    <MonitoringShell
      title='Investigation cases'
      description='Track open investigations, analyst proposals awaiting four-eyes review, and closed STR decisions.'
      actions={
        <Button variant='outline' size='sm' asChild>
          <Link to='/monitoring/alerts'>
            <ShieldAlert className='size-4' />
            Alert queue
          </Link>
        </Button>
      }
    >
      <CasesBody />
    </MonitoringShell>
  )
}

function CasesBody() {
  const { client, selectedTenantId, userId } = useMonitoring()
  const [statusFilter, setStatusFilter] = useState<CaseStatusFilter>('all')

  const casesQuery = useInfiniteQuery({
    queryKey: ['monitoring', 'cases', selectedTenantId, statusFilter],
    queryFn: ({ pageParam }) =>
      client.listCases(selectedTenantId!, {
        status: statusFilter === 'all' ? undefined : statusFilter,
        limit: PAGE_LIMIT,
        cursor: pageParam ?? undefined,
      }),
    initialPageParam: null as KeysetCursor | null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    retry: shouldRetryMonitoringQuery,
    enabled: Boolean(selectedTenantId),
  })

  const cases = useMemo(
    () => casesQuery.data?.pages.flatMap((p) => p.items) ?? [],
    [casesQuery.data?.pages]
  )

  return (
    <>
      <div className='flex flex-wrap items-center justify-between gap-3'>
        <div
          className='inline-flex rounded-md border p-0.5'
          role='radiogroup'
          aria-label='Filter cases by status'
        >
          {STATUS_OPTIONS.map((opt) => (
            <Button
              key={opt.value}
              size='sm'
              variant={statusFilter === opt.value ? 'default' : 'ghost'}
              className='h-7 text-xs'
              role='radio'
              aria-checked={statusFilter === opt.value}
              onClick={() => setStatusFilter(opt.value)}
            >
              {opt.label}
            </Button>
          ))}
        </div>

        <Button
          size='sm'
          variant='outline'
          className='h-8'
          onClick={() => void casesQuery.refetch()}
          disabled={casesQuery.isFetching}
        >
          <RefreshCw
            className={`size-3.5 ${casesQuery.isFetching ? 'animate-spin' : ''}`}
          />
          Refresh
        </Button>
      </div>

      {casesQuery.isError && (
        <Alert variant='destructive'>
          <AlertTriangle className='size-4' />
          <AlertTitle>Could not load cases</AlertTitle>
          <AlertDescription>
            {isMonitoringApiError(casesQuery.error)
              ? `${casesQuery.error.status}: ${casesQuery.error.detail}`
              : String((casesQuery.error as Error)?.message ?? casesQuery.error)}
          </AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader className='flex flex-row items-center justify-between space-y-0 pb-3'>
          <CardTitle className='text-base'>
            Cases{' '}
            <span className='font-normal text-muted-foreground tabular-nums'>
              ({cases.length} loaded
              {casesQuery.hasNextPage ? '+' : ''})
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent>
          {casesQuery.isLoading ? (
            <Loading label='Loading cases…' />
          ) : cases.length === 0 ? (
            <div className='space-y-2 py-12 text-center text-sm text-muted-foreground'>
              <p>No cases match the current status filter.</p>
              <Button variant='link' size='sm' asChild>
                <Link to='/monitoring/alerts'>
                  Go to the alert queue to open a case
                </Link>
              </Button>
            </div>
          ) : (
            <div className='space-y-3'>
              <div className='overflow-x-auto'>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Title</TableHead>
                      <TableHead>Status</TableHead>
                      <TableHead>Rev</TableHead>
                      <TableHead>Assignee</TableHead>
                      <TableHead>Proposed</TableHead>
                      <TableHead>Final decision</TableHead>
                      <TableHead>Created</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {cases.map((c) => (
                      <TableRow key={c.id}>
                        <TableCell className='max-w-md'>
                          <Link
                            to='/monitoring/cases/$caseId'
                            params={{ caseId: c.id }}
                            className='font-medium text-viz-method hover:underline'
                          >
                            {c.title}
                          </Link>
                          <div className='font-mono text-[11px] text-muted-foreground'>
                            {c.id}
                          </div>
                        </TableCell>
                        <TableCell>
                          <CaseStatusBadge status={c.status} />
                        </TableCell>
                        <TableCell className='font-mono text-xs tabular-nums'>
                          r{c.revision}
                        </TableCell>
                        <TableCell
                          className='font-mono text-xs text-muted-foreground'
                          title={c.assigned_to ?? undefined}
                        >
                          {shortUuid(c.assigned_to, userId)}
                        </TableCell>
                        <TableCell>
                          <DecisionBadge decision={c.proposed_decision} />
                        </TableCell>
                        <TableCell>
                          <DecisionBadge decision={c.decision} />
                        </TableCell>
                        <TableCell className='text-xs whitespace-nowrap text-muted-foreground tabular-nums'>
                          {formatUtcTimestamp(c.created_at)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>

              {casesQuery.hasNextPage && (
                <div className='flex justify-center pt-1'>
                  <Button
                    variant='outline'
                    size='sm'
                    onClick={() => void casesQuery.fetchNextPage()}
                    disabled={casesQuery.isFetchingNextPage}
                  >
                    {casesQuery.isFetchingNextPage && (
                      <Loader2 className='size-3.5 animate-spin' />
                    )}
                    Load more
                  </Button>
                </div>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </>
  )
}
