import { type FormEvent, useMemo, useState } from 'react'
import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import {
  AlertTriangle,
  Briefcase,
  FolderPlus,
  Loader2,
  RefreshCw,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  type KeysetCursor,
  type MonitoringAlertStatus,
  isMonitoringApiError,
  shouldRetryMonitoringQuery,
} from '@/lib/monitoring-api'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Loading } from '@/components/shared'
import {
  AlertStatusBadge,
  SeverityBadge,
  SourceBadge,
} from './components/badges'
import { MonitoringShell } from './components/monitoring-shell'
import { formatReason, formatScore, formatUtcTimestamp } from './format'
import { useMonitoring } from './use-monitoring'

type StatusFilter = MonitoringAlertStatus | 'all'

const STATUS_OPTIONS: { value: StatusFilter; label: string }[] = [
  { value: 'open', label: 'Open' },
  { value: 'in_case', label: 'In case' },
  { value: 'closed', label: 'Closed' },
  { value: 'all', label: 'All' },
]

const PAGE_LIMIT = 50

export function MonitoringAlerts() {
  return (
    <MonitoringShell
      title='Monitoring alert queue'
      description='Live tenant alerts from the transaction model, typology detectors, and sanctions screening. Select open alerts to open an investigation case.'
      actions={
        <Button variant='outline' size='sm' asChild>
          <Link to='/monitoring/cases'>
            <Briefcase className='size-4' />
            View cases
          </Link>
        </Button>
      }
    >
      <AlertsBody />
    </MonitoringShell>
  )
}

function AlertsBody() {
  const { client, selectedTenantId } = useMonitoring()
  const queryClient = useQueryClient()
  const navigate = useNavigate()

  const [statusFilter, setStatusFilter] = useState<StatusFilter>('open')
  const selectionScope = `${selectedTenantId ?? ''}:${statusFilter}`
  const [selectionState, setSelectionState] = useState<{
    scope: string
    ids: Set<string>
  }>(() => ({ scope: selectionScope, ids: new Set() }))
  const [dialogOpen, setDialogOpen] = useState(false)
  const [caseTitle, setCaseTitle] = useState('')
  const [openError, setOpenError] = useState<string | null>(null)

  const selectedIds = useMemo(
    () =>
      selectionState.scope === selectionScope
        ? selectionState.ids
        : new Set<string>(),
    [selectionScope, selectionState]
  )

  function clearSelection() {
    setSelectionState({ scope: selectionScope, ids: new Set() })
  }

  const alertsQuery = useInfiniteQuery({
    queryKey: ['monitoring', 'alerts', selectedTenantId, statusFilter],
    queryFn: ({ pageParam }) =>
      client.listAlerts(selectedTenantId!, {
        status: statusFilter === 'all' ? undefined : statusFilter,
        limit: PAGE_LIMIT,
        cursor: pageParam ?? undefined,
      }),
    initialPageParam: null as KeysetCursor | null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    retry: shouldRetryMonitoringQuery,
    enabled: Boolean(selectedTenantId),
  })

  const alerts = useMemo(
    () => alertsQuery.data?.pages.flatMap((p) => p.items) ?? [],
    [alertsQuery.data?.pages]
  )

  const openAlerts = useMemo(
    () => alerts.filter((a) => a.status === 'open'),
    [alerts]
  )

  const selectedOpenIds = useMemo(
    () =>
      openAlerts
        .filter((a) => selectedIds.has(a.id))
        .map((a) => a.id),
    [openAlerts, selectedIds]
  )

  const allOpenSelected =
    openAlerts.length > 0 && selectedOpenIds.length === openAlerts.length
  const someOpenSelected =
    selectedOpenIds.length > 0 && selectedOpenIds.length < openAlerts.length

  function toggleOne(id: string, checked: boolean) {
    setSelectionState((prev) => {
      const next = new Set(prev.scope === selectionScope ? prev.ids : [])
      if (checked) next.add(id)
      else next.delete(id)
      return { scope: selectionScope, ids: next }
    })
  }

  function toggleAllOpen(checked: boolean) {
    setSelectionState((prev) => {
      const next = new Set(prev.scope === selectionScope ? prev.ids : [])
      if (checked) {
        openAlerts.forEach((a) => next.add(a.id))
      } else {
        openAlerts.forEach((a) => next.delete(a.id))
      }
      return { scope: selectionScope, ids: next }
    })
  }

  const openCaseMutation = useMutation({
    mutationFn: async (input: { alert_ids: string[]; title: string }) =>
      client.openCase(selectedTenantId!, input),
    onSuccess: async (res) => {
      setDialogOpen(false)
      setCaseTitle('')
      setOpenError(null)
      clearSelection()
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ['monitoring', 'alerts', selectedTenantId],
        }),
        queryClient.invalidateQueries({
          queryKey: ['monitoring', 'cases', selectedTenantId],
        }),
      ])
      toast.success('Case opened')
      void navigate({
        to: '/monitoring/cases/$caseId',
        params: { caseId: res.case_id },
      })
    },
    onError: async (err) => {
      const msg = isMonitoringApiError(err)
        ? `${err.status}: ${err.detail}`
        : String((err as Error)?.message ?? err)
      setOpenError(msg)
      if (isMonitoringApiError(err) && err.isConflict) {
        await queryClient.invalidateQueries({
          queryKey: ['monitoring', 'alerts', selectedTenantId],
        })
      }
    },
  })

  function handleOpenDialog() {
    setOpenError(null)
    if (!caseTitle.trim() && selectedOpenIds.length > 0) {
      const first = openAlerts.find((a) => a.id === selectedOpenIds[0])
      const suggested = first?.account
        ? `Investigation: ${first.account}`
        : `Alert investigation (${selectedOpenIds.length} alert${selectedOpenIds.length === 1 ? '' : 's'})`
      setCaseTitle(suggested)
    }
    setDialogOpen(true)
  }

  function handleCreateCase(e: FormEvent) {
    e.preventDefault()
    const trimmed = caseTitle.trim()
    if (!trimmed) {
      setOpenError('Enter a case title (1 to 200 characters).')
      return
    }
    if (selectedOpenIds.length === 0) {
      setOpenError('Select at least one open alert.')
      return
    }
    setOpenError(null)
    openCaseMutation.mutate({ alert_ids: selectedOpenIds, title: trimmed })
  }

  return (
    <>
      <div className='flex flex-wrap items-center justify-between gap-3'>
        <div
          className='inline-flex rounded-md border p-0.5'
          role='radiogroup'
          aria-label='Filter alerts by status'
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

        <div className='flex flex-wrap items-center gap-2'>
          {selectedOpenIds.length > 0 && (
            <>
              <span className='text-xs font-medium text-muted-foreground tabular-nums'>
                {selectedOpenIds.length} open alert
                {selectedOpenIds.length === 1 ? '' : 's'} selected
              </span>
              <Button
                size='sm'
                variant='ghost'
                className='h-8 text-xs'
                onClick={clearSelection}
              >
                Clear
              </Button>
              <Button size='sm' className='h-8' onClick={handleOpenDialog}>
                <FolderPlus className='size-4' />
                Open case
              </Button>
            </>
          )}
          <Button
            size='sm'
            variant='outline'
            className='h-8'
            onClick={() => void alertsQuery.refetch()}
            disabled={alertsQuery.isFetching}
          >
            <RefreshCw
              className={`size-3.5 ${alertsQuery.isFetching ? 'animate-spin' : ''}`}
            />
            Refresh
          </Button>
        </div>
      </div>

      {alertsQuery.isError && (
        <Alert variant='destructive'>
          <AlertTriangle className='size-4' />
          <AlertTitle>Could not load alerts</AlertTitle>
          <AlertDescription>
            {isMonitoringApiError(alertsQuery.error)
              ? `${alertsQuery.error.status}: ${alertsQuery.error.detail}`
              : String(
                  (alertsQuery.error as Error)?.message ?? alertsQuery.error
                )}
          </AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader className='flex flex-row items-center justify-between space-y-0 pb-3'>
          <CardTitle className='text-base'>
            Alerts{' '}
            <span className='font-normal text-muted-foreground tabular-nums'>
              ({alerts.length} loaded
              {alertsQuery.hasNextPage ? '+' : ''})
            </span>
          </CardTitle>
          <span className='text-xs text-muted-foreground'>
            Only open alerts can be selected to open a case.
          </span>
        </CardHeader>
        <CardContent>
          {alertsQuery.isLoading ? (
            <Loading label='Loading alerts…' />
          ) : alerts.length === 0 ? (
            <div className='py-12 text-center text-sm text-muted-foreground'>
              No alerts match the current status filter.
            </div>
          ) : (
            <div className='space-y-3'>
              <div className='overflow-x-auto'>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead className='w-10'>
                        <Checkbox
                          aria-label='Select all loaded open alerts'
                          checked={
                            allOpenSelected
                              ? true
                              : someOpenSelected
                                ? 'indeterminate'
                                : false
                          }
                          disabled={openAlerts.length === 0}
                          onCheckedChange={(v) => toggleAllOpen(v === true)}
                        />
                      </TableHead>
                      <TableHead>Source</TableHead>
                      <TableHead>Severity</TableHead>
                      <TableHead>Account</TableHead>
                      <TableHead className='text-right'>Score</TableHead>
                      <TableHead>As of</TableHead>
                      <TableHead>Reasons</TableHead>
                      <TableHead>Status</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {alerts.map((a) => {
                      const selectable = a.status === 'open'
                      const checked = selectable && selectedIds.has(a.id)
                      const reasons = Array.isArray(a.reasons) ? a.reasons : []
                      return (
                        <TableRow
                          key={a.id}
                          data-state={checked ? 'selected' : undefined}
                        >
                          <TableCell>
                            <Checkbox
                              aria-label={`Select alert ${a.id}`}
                              checked={checked}
                              disabled={!selectable}
                              onCheckedChange={(v) =>
                                toggleOne(a.id, v === true)
                              }
                            />
                          </TableCell>
                          <TableCell>
                            <SourceBadge source={a.source} />
                          </TableCell>
                          <TableCell>
                            <SeverityBadge severity={a.severity} />
                          </TableCell>
                          <TableCell className='font-mono text-xs'>
                            {a.account ?? '–'}
                          </TableCell>
                          <TableCell className='text-right font-mono text-xs tabular-nums'>
                            {formatScore(a.score)}
                          </TableCell>
                          <TableCell className='text-xs whitespace-nowrap text-muted-foreground tabular-nums'>
                            {formatUtcTimestamp(a.as_of)}
                          </TableCell>
                          <TableCell className='max-w-sm'>
                            {reasons.length > 0 ? (
                              <div className='flex flex-wrap gap-1'>
                                {reasons.slice(0, 4).map((r, idx) => (
                                  <Badge
                                    key={idx}
                                    variant='secondary'
                                    className='max-w-60 truncate text-[11px] font-normal'
                                    title={formatReason(r)}
                                  >
                                    {formatReason(r)}
                                  </Badge>
                                ))}
                                {reasons.length > 4 && (
                                  <span className='text-[11px] text-muted-foreground'>
                                    +{reasons.length - 4} more
                                  </span>
                                )}
                              </div>
                            ) : (
                              <span className='text-xs text-muted-foreground'>
                                –
                              </span>
                            )}
                          </TableCell>
                          <TableCell>
                            <AlertStatusBadge status={a.status} />
                          </TableCell>
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              </div>

              {alertsQuery.hasNextPage && (
                <div className='flex justify-center pt-1'>
                  <Button
                    variant='outline'
                    size='sm'
                    onClick={() => void alertsQuery.fetchNextPage()}
                    disabled={alertsQuery.isFetchingNextPage}
                  >
                    {alertsQuery.isFetchingNextPage && (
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

      <Dialog
        open={dialogOpen}
        onOpenChange={(open) => {
          setDialogOpen(open)
          if (!open) {
            // A draft title may name another tenant's account: never carry it over.
            setCaseTitle('')
            setOpenError(null)
          }
        }}
      >
        <DialogContent>
          <form onSubmit={handleCreateCase} className='space-y-4'>
            <DialogHeader>
              <DialogTitle>Open investigation case</DialogTitle>
              <DialogDescription>
                Group {selectedOpenIds.length} selected open alert
                {selectedOpenIds.length === 1 ? '' : 's'} into a new case. Their
                status will move to{' '}
                <code className='rounded bg-muted px-1 py-0.5 font-mono text-xs'>
                  in_case
                </code>
                .
              </DialogDescription>
            </DialogHeader>

            {openError && (
              <Alert variant='destructive'>
                <AlertTriangle className='size-4' />
                <AlertDescription>{openError}</AlertDescription>
              </Alert>
            )}

            <div className='space-y-1.5'>
              <Label htmlFor='case-title-input'>Case title</Label>
              <Input
                id='case-title-input'
                value={caseTitle}
                onChange={(e) => setCaseTitle(e.target.value)}
                maxLength={200}
                placeholder='e.g. Fan-out structuring on ACC-10042'
                disabled={openCaseMutation.isPending}
                required
              />
              <p className='text-xs text-muted-foreground'>
                1 to 200 characters.
              </p>
            </div>

            <DialogFooter>
              <Button
                type='button'
                variant='outline'
                onClick={() => {
                  setDialogOpen(false)
                  setCaseTitle('')
                  setOpenError(null)
                }}
                disabled={openCaseMutation.isPending}
              >
                Cancel
              </Button>
              <Button
                type='submit'
                disabled={
                  openCaseMutation.isPending || selectedOpenIds.length === 0
                }
              >
                {openCaseMutation.isPending && (
                  <Loader2 className='size-4 animate-spin' />
                )}
                Open case
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </>
  )
}
