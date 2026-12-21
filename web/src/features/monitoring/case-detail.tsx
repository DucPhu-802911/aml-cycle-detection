import { type FormEvent, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Clock,
  FileCode2,
  FileText,
  Loader2,
  MessageSquarePlus,
  RefreshCw,
  RotateCcw,
  Send,
  ShieldAlert,
  UserCheck,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  type CaseDecision,
  type CaseDetailResponse,
  type CaseEvent,
  type ReviewAction,
  executeCaseMutation,
  isMonitoringApiError,
  shouldRetryMonitoringQuery,
} from '@/lib/monitoring-api'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Textarea } from '@/components/ui/textarea'
import { Loading } from '@/components/shared'
import {
  AlertStatusBadge,
  CaseStatusBadge,
  DecisionBadge,
  RoleBadge,
  SeverityBadge,
  SourceBadge,
} from './components/badges'
import { MonitoringShell } from './components/monitoring-shell'
import {
  STR_DRAFT_NOTICE,
  formatDecimalAmount,
  formatEventLabel,
  formatReason,
  formatScore,
  formatUtcTimestamp,
  shortUuid,
  triggerFileDownload,
} from './format'
import { getCaseActionPermissions } from './permissions'
import { useMonitoring } from './use-monitoring'

type ActionBanner = {
  conflict: boolean
  title: string
  message: string
}

export function MonitoringCaseDetail({ caseId }: { caseId: string }) {
  return (
    <MonitoringShell
      title={
        <span className='flex items-center gap-2.5'>
          <Button variant='ghost' size='icon' asChild>
            <Link to='/monitoring/cases' aria-label='Back to cases'>
              <ArrowLeft className='size-5' />
            </Link>
          </Button>
          <span>Case detail</span>
        </span>
      }
      description='Inspect linked alerts, transactions, and audit timeline; record notes, proposals, and four-eyes review decisions.'
    >
      <CaseDetailBody caseId={caseId} />
    </MonitoringShell>
  )
}

function CaseDetailBody({ caseId }: { caseId: string }) {
  const { client, selectedTenantId, activeMembership, userId } = useMonitoring()
  const queryClient = useQueryClient()

  const [banner, setBanner] = useState<ActionBanner | null>(null)
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [downloadingFormat, setDownloadingFormat] = useState<
    'json' | 'md' | null
  >(null)

  const [assigneeInput, setAssigneeInput] = useState('')
  const [noteInput, setNoteInput] = useState('')
  const [proposalDecision, setProposalDecision] =
    useState<CaseDecision>('str_filed')
  const [proposalReason, setProposalReason] = useState('')
  const [reviewReason, setReviewReason] = useState('')

  const caseQuery = useQuery({
    queryKey: ['monitoring', 'case', selectedTenantId, caseId],
    queryFn: () => client.getCase(selectedTenantId!, caseId),
    enabled: Boolean(selectedTenantId && caseId),
    retry: shouldRetryMonitoringQuery,
  })

  const detail = caseQuery.data

  const knownActors = useMemo(() => {
    if (!detail) return []
    const ids = new Set<string>()
    if (userId) ids.add(userId)
    if (detail.case.opened_by) ids.add(detail.case.opened_by)
    if (detail.case.assigned_to) ids.add(detail.case.assigned_to)
    if (detail.case.proposed_by) ids.add(detail.case.proposed_by)
    if (detail.case.decided_by) ids.add(detail.case.decided_by)
    for (const ev of detail.events) {
      if (ev.actor_id) ids.add(ev.actor_id)
    }
    return Array.from(ids)
  }, [detail, userId])

  if (caseQuery.isLoading) {
    return <Loading label='Loading case detail…' />
  }

  if (caseQuery.isError || !detail) {
    return (
      <Alert variant='destructive'>
        <AlertTriangle className='size-4' />
        <AlertTitle>Could not load case</AlertTitle>
        <AlertDescription className='space-y-3'>
          <p>
            {isMonitoringApiError(caseQuery.error)
              ? `${caseQuery.error.status}: ${caseQuery.error.detail}`
              : String(
                  (caseQuery.error as Error)?.message ?? 'Case not found.'
                )}
          </p>
          <div className='flex items-center gap-2'>
            <Button
              size='sm'
              variant='outline'
              onClick={() => void caseQuery.refetch()}
            >
              <RefreshCw className='size-3.5' />
              Retry
            </Button>
            <Button size='sm' variant='ghost' asChild>
              <Link to='/monitoring/cases'>Back to cases</Link>
            </Button>
          </div>
        </AlertDescription>
      </Alert>
    )
  }

  const c = detail.case
  const perms = getCaseActionPermissions({
    role: activeMembership?.role,
    userId,
    caseData: c,
  })

  async function reloadCaseAndLists() {
    await Promise.all([
      caseQuery.refetch(),
      queryClient.invalidateQueries({
        queryKey: ['monitoring', 'cases', selectedTenantId],
      }),
      queryClient.invalidateQueries({
        queryKey: ['monitoring', 'alerts', selectedTenantId],
      }),
    ])
  }

  async function runCaseAction<T>(
    actionKey: string,
    mutate: () => Promise<T>,
    successMessage: string,
    onSuccess?: () => void
  ) {
    setBanner(null)
    setBusyAction(actionKey)
    try {
      const result = await executeCaseMutation({
        mutate,
        reloadCase: reloadCaseAndLists,
        onConflict: (err) => {
          setBanner({
            conflict: true,
            title: 'Case changed — reloaded to latest revision',
            message: `This case was updated elsewhere (${err.detail}). The page has been refreshed; review the latest state before submitting again.`,
          })
          toast.warning('Case changed and has been reloaded.')
        },
        onError: (err) => {
          const msg = isMonitoringApiError(err)
            ? `${err.status}: ${err.detail}`
            : err.message
          setBanner({
            conflict: false,
            title: isMonitoringApiError(err)
              ? `Request rejected (HTTP ${err.status})`
              : 'Request failed',
            message: msg,
          })
          toast.error(msg)
        },
      })
      if (result.ok) {
        onSuccess?.()
        await reloadCaseAndLists()
        toast.success(successMessage)
      }
    } finally {
      setBusyAction(null)
    }
  }

  async function handleAssign(e: FormEvent) {
    e.preventDefault()
    const target = assigneeInput.trim()
    if (!target) {
      setBanner({
        conflict: false,
        title: 'Assignee required',
        message: 'Enter a tenant member UUID or click "Assign to me".',
      })
      return
    }
    await runCaseAction(
      'assign',
      () =>
        client.assignCase(selectedTenantId!, c.id, {
          assignee: target,
          expected_revision: c.revision,
        }),
      'Case reassigned',
      () => setAssigneeInput('')
    )
  }

  async function handleAssignToMe() {
    if (!userId) return
    await runCaseAction(
      'assign',
      () =>
        client.assignCase(selectedTenantId!, c.id, {
          assignee: userId,
          expected_revision: c.revision,
        }),
      'Case assigned to you'
    )
  }

  async function handleAddNote(e: FormEvent) {
    e.preventDefault()
    const note = noteInput.trim()
    if (!note) {
      setBanner({
        conflict: false,
        title: 'Note required',
        message: 'Enter a note (1 to 4000 characters).',
      })
      return
    }
    await runCaseAction(
      'note',
      () =>
        client.addCaseNote(selectedTenantId!, c.id, {
          note,
          expected_revision: c.revision,
        }),
      'Note added',
      () => setNoteInput('')
    )
  }

  async function handlePropose(e: FormEvent) {
    e.preventDefault()
    const reason = proposalReason.trim()
    await runCaseAction(
      'propose',
      () =>
        client.proposeCaseDecision(selectedTenantId!, c.id, {
          decision: proposalDecision,
          reason,
          expected_revision: c.revision,
        }),
      'Decision proposed for four-eyes review',
      () => setProposalReason('')
    )
  }

  async function handleReview(action: ReviewAction) {
    const reason = reviewReason.trim()
    await runCaseAction(
      `review:${action}`,
      () =>
        client.reviewCase(selectedTenantId!, c.id, {
          action,
          reason,
          expected_revision: c.revision,
        }),
      action === 'approve'
        ? 'Decision approved and case closed'
        : 'Proposal returned to analyst',
      () => setReviewReason('')
    )
  }

  async function handleDownloadStr(format: 'json' | 'md') {
    setBanner(null)
    setDownloadingFormat(format)
    try {
      const file = await client.downloadStrDraft(
        selectedTenantId!,
        c.id,
        format
      )
      triggerFileDownload(file.content, file.contentType, file.filename)
      toast.success(`Downloaded ${file.filename}`)
    } catch (err) {
      const msg = isMonitoringApiError(err)
        ? `${err.status}: ${err.detail}`
        : String((err as Error)?.message ?? err)
      setBanner({
        conflict: false,
        title: 'Could not download STR draft',
        message: msg,
      })
      toast.error(msg)
    } finally {
      setDownloadingFormat(null)
    }
  }

  return (
    <>
      {/* Case Header Card */}
      <Card>
        <CardHeader className='flex flex-wrap items-start justify-between gap-3 pb-3'>
          <div className='space-y-1'>
            <div className='flex flex-wrap items-center gap-2'>
              <CardTitle className='text-xl'>{c.title}</CardTitle>
              <CaseStatusBadge status={c.status} />
              <Badge variant='outline' className='font-mono text-xs tabular-nums'>
                rev {c.revision}
              </Badge>
            </div>
            <CardDescription className='font-mono text-xs'>
              Case {c.id} · Opened {formatUtcTimestamp(c.created_at)}
              {c.closed_at ? ` · Closed ${formatUtcTimestamp(c.closed_at)}` : ''}
            </CardDescription>
          </div>
          <Button
            size='sm'
            variant='outline'
            className='h-8'
            onClick={() => void caseQuery.refetch()}
            disabled={caseQuery.isFetching}
          >
            <RefreshCw
              className={`size-3.5 ${caseQuery.isFetching ? 'animate-spin' : ''}`}
            />
            Reload
          </Button>
        </CardHeader>
        <CardContent>
          <div className='grid gap-3 sm:grid-cols-2 lg:grid-cols-4'>
            <MetaCell
              label='Assignee'
              value={
                <span className='font-mono text-xs' title={c.assigned_to ?? undefined}>
                  {shortUuid(c.assigned_to, userId)}
                </span>
              }
              hint={`Opened by ${shortUuid(c.opened_by, userId)}`}
            />
            <MetaCell
              label='Proposed decision'
              value={<DecisionBadge decision={c.proposed_decision} />}
              hint={
                c.proposed_by
                  ? `By ${shortUuid(c.proposed_by, userId)}${c.proposal_reason ? ` — ${c.proposal_reason}` : ''}`
                  : 'Not yet proposed'
              }
            />
            <MetaCell
              label='Final decision'
              value={<DecisionBadge decision={c.decision} />}
              hint={
                c.decided_by
                  ? `By ${shortUuid(c.decided_by, userId)}${c.decision_reason ? ` — ${c.decision_reason}` : ''}`
                  : 'Pending reviewer approval'
              }
            />
            <MetaCell
              label='Evidence scope'
              value={
                <span className='text-sm font-semibold tabular-nums'>
                  {detail.alerts.length} alert
                  {detail.alerts.length === 1 ? '' : 's'} ·{' '}
                  {detail.transactions.length} tx
                </span>
              }
              hint={`${detail.events.length} audit event${detail.events.length === 1 ? '' : 's'}`}
            />
          </div>
        </CardContent>
      </Card>

      {/* Error / 409 Conflict Banner */}
      {banner && (
        <Alert variant={banner.conflict ? 'default' : 'destructive'}>
          <AlertTriangle className='size-4 text-status-critical' />
          <AlertTitle>{banner.title}</AlertTitle>
          <AlertDescription>{banner.message}</AlertDescription>
        </Alert>
      )}

      {/* STR Draft Export Card */}
      <Card>
        <CardHeader className='pb-3'>
          <div className='flex flex-wrap items-center justify-between gap-3'>
            <div className='space-y-0.5'>
              <CardTitle className='text-base'>STR draft export</CardTitle>
              <CardDescription>
                {c.status === 'closed'
                  ? 'Final decision recorded. Export the structured draft for compliance review.'
                  : 'Provisional draft (decision is not yet final). Export JSON or Markdown at any stage.'}
              </CardDescription>
            </div>
            <div className='flex flex-wrap items-center gap-2'>
              <Button
                size='sm'
                variant='outline'
                onClick={() => void handleDownloadStr('json')}
                disabled={downloadingFormat !== null}
              >
                {downloadingFormat === 'json' ? (
                  <Loader2 className='size-4 animate-spin' />
                ) : (
                  <FileCode2 className='size-4' />
                )}
                Download JSON
              </Button>
              <Button
                size='sm'
                variant='outline'
                onClick={() => void handleDownloadStr('md')}
                disabled={downloadingFormat !== null}
              >
                {downloadingFormat === 'md' ? (
                  <Loader2 className='size-4 animate-spin' />
                ) : (
                  <FileText className='size-4' />
                )}
                Download Markdown
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          <Alert className='border-status-warning/60 bg-status-warning/5'>
            <ShieldAlert className='size-4 text-status-warning' />
            <AlertTitle className='text-sm'>
              Draft notice — not an official State Bank of Vietnam form
            </AlertTitle>
            <AlertDescription className='text-xs'>
              {STR_DRAFT_NOTICE}
            </AlertDescription>
          </Alert>
        </CardContent>
      </Card>

      {/* Role-based Actions Grid */}
      <div className='grid gap-4 lg:grid-cols-2'>
        {/* Reviewer Decision Panel (reviewer/admin on under_review) */}
        {perms.canSeeReview && (
          <Card className='border-viz-method/50 lg:col-span-2'>
            <CardHeader className='pb-3'>
              <div className='flex flex-wrap items-center justify-between gap-2'>
                <div>
                  <CardTitle className='text-base'>
                    Four-eyes reviewer decision
                  </CardTitle>
                  <CardDescription>
                    Proposed decision:{' '}
                    <strong className='text-foreground'>
                      {c.proposed_decision === 'str_filed'
                        ? 'STR filed'
                        : 'No action'}
                    </strong>{' '}
                    by {shortUuid(c.proposed_by, userId)} (expected revision{' '}
                    <span className='font-mono'>r{c.revision}</span>).
                  </CardDescription>
                </div>
                <RoleBadge role={activeMembership?.role ?? 'reviewer'} />
              </div>
            </CardHeader>
            <CardContent className='space-y-4'>
              {c.proposal_reason && (
                <div className='rounded-md border bg-muted/40 p-3 text-sm'>
                  <div className='mb-1 text-xs font-medium text-muted-foreground'>
                    Analyst proposal rationale
                  </div>
                  <p className='whitespace-pre-wrap'>{c.proposal_reason}</p>
                </div>
              )}

              {perms.isProposer && (
                <Alert className='border-status-warning/60 bg-status-warning/5'>
                  <AlertTriangle className='size-4 text-status-warning' />
                  <AlertTitle>Four-eyes rule enforced</AlertTitle>
                  <AlertDescription>
                    {perms.approveDisabledReason}
                  </AlertDescription>
                </Alert>
              )}

              <div className='space-y-1.5'>
                <Label htmlFor='review-reason'>
                  Review reason (at least 10 characters)
                </Label>
                <Textarea
                  id='review-reason'
                  rows={3}
                  value={reviewReason}
                  onChange={(e) => setReviewReason(e.target.value)}
                  placeholder='Document why you are approving this decision or returning the case to the analyst…'
                  disabled={busyAction !== null || perms.isProposer}
                  maxLength={4000}
                />
              </div>

              <div className='flex flex-wrap items-center gap-2'>
                <Button
                  type='button'
                  disabled={busyAction !== null || !perms.canApprove}
                  title={perms.approveDisabledReason ?? undefined}
                  onClick={() => void handleReview('approve')}
                >
                  {busyAction === 'review:approve' ? (
                    <Loader2 className='size-4 animate-spin' />
                  ) : (
                    <CheckCircle2 className='size-4' />
                  )}
                  Approve &amp; close
                </Button>
                <Button
                  type='button'
                  variant='outline'
                  disabled={busyAction !== null || !perms.canReturn}
                  title={perms.returnDisabledReason ?? undefined}
                  onClick={() => void handleReview('return')}
                >
                  {busyAction === 'review:return' ? (
                    <Loader2 className='size-4 animate-spin' />
                  ) : (
                    <RotateCcw className='size-4' />
                  )}
                  Return to analyst
                </Button>
              </div>
            </CardContent>
          </Card>
        )}

        {/* Analyst Propose Decision Panel */}
        {perms.canPropose && (
          <Card>
            <CardHeader className='pb-3'>
              <CardTitle className='text-base'>Propose decision</CardTitle>
              <CardDescription>
                Submit a recommendation for four-eyes review (sends revision{' '}
                <span className='font-mono'>r{c.revision}</span>).
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form
                onSubmit={(e) => void handlePropose(e)}
                className='space-y-3'
              >
                <div className='space-y-1.5'>
                  <Label htmlFor='propose-decision'>Decision</Label>
                  <Select
                    value={proposalDecision}
                    onValueChange={(v) =>
                      setProposalDecision(v as CaseDecision)
                    }
                    disabled={busyAction !== null}
                  >
                    <SelectTrigger id='propose-decision'>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value='str_filed'>
                        STR filed (suspicious transaction report)
                      </SelectItem>
                      <SelectItem value='no_action'>
                        No action (close without filing)
                      </SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className='space-y-1.5'>
                  <Label htmlFor='propose-reason'>
                    Reason (at least 10 characters)
                  </Label>
                  <Textarea
                    id='propose-reason'
                    rows={3}
                    value={proposalReason}
                    onChange={(e) => setProposalReason(e.target.value)}
                    placeholder='Summarize the evidence supporting this recommendation…'
                    disabled={busyAction !== null}
                    maxLength={4000}
                    required
                  />
                </div>

                <Button type='submit' size='sm' disabled={busyAction !== null}>
                  {busyAction === 'propose' ? (
                    <Loader2 className='size-4 animate-spin' />
                  ) : (
                    <Send className='size-4' />
                  )}
                  Submit proposal
                </Button>
              </form>
            </CardContent>
          </Card>
        )}

        {/* Assign Case Panel */}
        {perms.canAssign && (
          <Card>
            <CardHeader className='pb-3'>
              <CardTitle className='text-base'>Assign case</CardTitle>
              <CardDescription>
                Assign to a member UUID of this tenant (sends revision{' '}
                <span className='font-mono'>r{c.revision}</span>).
              </CardDescription>
            </CardHeader>
            <CardContent className='space-y-3'>
              <form
                onSubmit={(e) => void handleAssign(e)}
                className='space-y-3'
              >
                <div className='space-y-1.5'>
                  <Label htmlFor='assign-uuid'>Assignee user UUID</Label>
                  <Input
                    id='assign-uuid'
                    value={assigneeInput}
                    onChange={(e) => setAssigneeInput(e.target.value)}
                    placeholder='00000000-0000-0000-0000-000000000000'
                    className='font-mono text-xs'
                    list='monitoring-known-actors'
                    disabled={busyAction !== null}
                  />
                  <datalist id='monitoring-known-actors'>
                    {knownActors.map((id) => (
                      <option key={id} value={id} />
                    ))}
                  </datalist>
                </div>

                <div className='flex flex-wrap items-center gap-2'>
                  <Button type='submit' size='sm' disabled={busyAction !== null}>
                    {busyAction === 'assign' ? (
                      <Loader2 className='size-4 animate-spin' />
                    ) : (
                      <UserCheck className='size-4' />
                    )}
                    Assign
                  </Button>
                  {userId && c.assigned_to !== userId && (
                    <Button
                      type='button'
                      size='sm'
                      variant='outline'
                      disabled={busyAction !== null}
                      onClick={() => void handleAssignToMe()}
                    >
                      Assign to me
                    </Button>
                  )}
                </div>
              </form>
            </CardContent>
          </Card>
        )}

        {/* Add Note Panel */}
        {perms.canNote && (
          <Card className={!perms.canPropose && !perms.canAssign ? 'lg:col-span-2' : ''}>
            <CardHeader className='pb-3'>
              <CardTitle className='text-base'>Add investigation note</CardTitle>
              <CardDescription>
                Appends an immutable note to the audit trail and increments the
                case revision (sends <span className='font-mono'>r{c.revision}</span>).
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form
                onSubmit={(e) => void handleAddNote(e)}
                className='space-y-3'
              >
                <div className='space-y-1.5'>
                  <Label htmlFor='case-note'>Note</Label>
                  <Textarea
                    id='case-note'
                    rows={3}
                    value={noteInput}
                    onChange={(e) => setNoteInput(e.target.value)}
                    placeholder='Record customer outreach, corroborating documents, or observations…'
                    disabled={busyAction !== null}
                    maxLength={4000}
                    required
                  />
                </div>
                <Button type='submit' size='sm' disabled={busyAction !== null}>
                  {busyAction === 'note' ? (
                    <Loader2 className='size-4 animate-spin' />
                  ) : (
                    <MessageSquarePlus className='size-4' />
                  )}
                  Add note
                </Button>
              </form>
            </CardContent>
          </Card>
        )}
      </div>

      {/* Alerts Table */}
      <CaseAlertsCard detail={detail} />

      {/* Transactions Table */}
      <CaseTransactionsCard detail={detail} />

      {/* Audit Timeline */}
      <CaseTimelineCard events={detail.events} userId={userId} />
    </>
  )
}

function MetaCell({
  label,
  value,
  hint,
}: {
  label: string
  value: React.ReactNode
  hint?: string
}) {
  return (
    <div className='rounded-md border bg-muted/20 p-3'>
      <div className='text-xs font-medium text-muted-foreground'>{label}</div>
      <div className='mt-1'>{value}</div>
      {hint && (
        <p
          className='mt-1 line-clamp-2 text-[11px] text-muted-foreground'
          title={hint}
        >
          {hint}
        </p>
      )}
    </div>
  )
}

function CaseAlertsCard({ detail }: { detail: CaseDetailResponse }) {
  return (
    <Card>
      <CardHeader className='pb-3'>
        <CardTitle className='text-base'>
          Linked alerts ({detail.alerts.length})
        </CardTitle>
      </CardHeader>
      <CardContent>
        {detail.alerts.length === 0 ? (
          <p className='text-sm text-muted-foreground'>No alerts linked.</p>
        ) : (
          <div className='overflow-x-auto'>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Source</TableHead>
                  <TableHead>Severity</TableHead>
                  <TableHead>Account</TableHead>
                  <TableHead className='text-right'>Score</TableHead>
                  <TableHead>As of</TableHead>
                  <TableHead>Reasons</TableHead>
                  <TableHead className='text-right'>Tx</TableHead>
                  <TableHead>Status</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {detail.alerts.map((a) => {
                  const reasons = Array.isArray(a.reasons) ? a.reasons : []
                  return (
                    <TableRow key={a.id}>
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
                            {reasons.map((r, idx) => (
                              <Badge
                                key={idx}
                                variant='secondary'
                                className='text-[11px] font-normal'
                              >
                                {formatReason(r)}
                              </Badge>
                            ))}
                          </div>
                        ) : (
                          <span className='text-xs text-muted-foreground'>
                            –
                          </span>
                        )}
                      </TableCell>
                      <TableCell className='text-right font-mono text-xs tabular-nums'>
                        {a.tx_external_ids?.length ?? 0}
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
        )}
      </CardContent>
    </Card>
  )
}

function CaseTransactionsCard({ detail }: { detail: CaseDetailResponse }) {
  return (
    <Card>
      <CardHeader className='pb-3'>
        <CardTitle className='text-base'>
          Transactions ({detail.transactions.length})
        </CardTitle>
        <CardDescription>
          Stored tenant transactions referenced by the linked alerts.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {detail.transactions.length === 0 ? (
          <p className='text-sm text-muted-foreground'>
            No transactions referenced by the alerts in this case.
          </p>
        ) : (
          <div className='overflow-x-auto'>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>External ID</TableHead>
                  <TableHead>Timestamp</TableHead>
                  <TableHead>From</TableHead>
                  <TableHead>To</TableHead>
                  <TableHead className='text-right'>Amount</TableHead>
                  <TableHead className='text-right'>Received</TableHead>
                  <TableHead>Format</TableHead>
                  <TableHead>Counterparty</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {detail.transactions.map((tx) => (
                  <TableRow key={tx.external_id}>
                    <TableCell className='font-mono text-xs font-medium'>
                      {tx.external_id}
                    </TableCell>
                    <TableCell className='text-xs whitespace-nowrap text-muted-foreground tabular-nums'>
                      {formatUtcTimestamp(tx.ts)}
                    </TableCell>
                    <TableCell className='font-mono text-xs'>
                      {tx.from_account}
                    </TableCell>
                    <TableCell className='font-mono text-xs'>
                      {tx.to_account}
                    </TableCell>
                    <TableCell className='text-right font-mono text-xs whitespace-nowrap tabular-nums'>
                      {formatDecimalAmount(tx.amount, tx.currency)}
                    </TableCell>
                    <TableCell className='text-right font-mono text-xs whitespace-nowrap text-muted-foreground tabular-nums'>
                      {tx.amount_received !== null &&
                      tx.amount_received !== undefined
                        ? formatDecimalAmount(
                            tx.amount_received,
                            tx.currency_received
                          )
                        : '–'}
                    </TableCell>
                    <TableCell className='text-xs text-muted-foreground'>
                      {tx.payment_format ?? '–'}
                    </TableCell>
                    <TableCell className='text-xs'>
                      {tx.counterparty_name || tx.counterparty_country ? (
                        <span>
                          {tx.counterparty_name ?? ''}
                          {tx.counterparty_country
                            ? ` (${tx.counterparty_country})`
                            : ''}
                        </span>
                      ) : (
                        <span className='text-muted-foreground'>–</span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
    </Card>
  )
}

function CaseTimelineCard({
  events,
  userId,
}: {
  events: CaseEvent[]
  userId: string | null
}) {
  return (
    <Card>
      <CardHeader className='pb-3'>
        <CardTitle className='text-base'>
          Audit timeline ({events.length})
        </CardTitle>
        <CardDescription>
          Append-only history of every case state change, note, and decision.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {events.length === 0 ? (
          <p className='text-sm text-muted-foreground'>No events recorded.</p>
        ) : (
          <ol className='space-y-3'>
            {events.map((ev, index) => (
              <li key={ev.id}>
                <div className='flex flex-wrap items-start justify-between gap-2'>
                  <div className='space-y-1'>
                    <div className='flex flex-wrap items-center gap-2'>
                      <Badge variant='outline' className='text-xs'>
                        {formatEventLabel(ev.event_type)}
                      </Badge>
                      <RoleBadge role={ev.actor_role} />
                      <span
                        className='font-mono text-xs text-muted-foreground'
                        title={ev.actor_id}
                      >
                        {shortUuid(ev.actor_id, userId)}
                      </span>
                    </div>
                    <EventPayloadSummary event={ev} userId={userId} />
                  </div>
                  <span className='inline-flex items-center gap-1 text-xs whitespace-nowrap text-muted-foreground tabular-nums'>
                    <Clock className='size-3' />
                    {formatUtcTimestamp(ev.created_at)}
                  </span>
                </div>
                {index < events.length - 1 && <Separator className='mt-3' />}
              </li>
            ))}
          </ol>
        )}
      </CardContent>
    </Card>
  )
}

function EventPayloadSummary({
  event,
  userId,
}: {
  event: CaseEvent
  userId: string | null
}) {
  const p = event.payload ?? {}
  if (typeof p.note === 'string') {
    return (
      <p className='text-sm whitespace-pre-wrap text-foreground'>{p.note}</p>
    )
  }
  if (typeof p.assignee === 'string') {
    return (
      <p className='text-xs text-muted-foreground'>
        Assigned to{' '}
        <span className='font-mono text-foreground' title={p.assignee}>
          {shortUuid(p.assignee, userId)}
        </span>
      </p>
    )
  }
  if (typeof p.decision === 'string' || typeof p.reason === 'string') {
    return (
      <div className='space-y-1 text-sm'>
        {typeof p.decision === 'string' && (
          <div>
            Decision:{' '}
            <DecisionBadge
              decision={
                p.decision === 'str_filed' || p.decision === 'no_action'
                  ? p.decision
                  : null
              }
            />
          </div>
        )}
        {typeof p.reason === 'string' && (
          <p className='whitespace-pre-wrap text-muted-foreground'>
            {p.reason}
          </p>
        )}
      </div>
    )
  }
  if (Array.isArray(p.alert_ids)) {
    return (
      <p className='text-xs text-muted-foreground'>
        Opened with {p.alert_ids.length} alert
        {p.alert_ids.length === 1 ? '' : 's'}
        {typeof p.title === 'string' ? ` — “${p.title}”` : ''}
      </p>
    )
  }
  return null
}
