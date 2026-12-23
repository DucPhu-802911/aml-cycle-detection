import {
  type AlertSeverity,
  type MonitoringAlert,
  type AlertSource,
  type CaseDecision,
  type CaseStatus,
  type MonitoringAlertStatus,
  type TenantRole,
} from '@/lib/monitoring-api'
import { cn } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'
import { formatReason, sanctionsMatch } from '../format'

const SOURCE_LABELS: Record<AlertSource, string> = {
  tx_model: 'TX model',
  typology: 'Typology',
  sanctions: 'Sanctions',
}

export function SourceBadge({ source }: { source: AlertSource }) {
  return (
    <Badge
      variant='outline'
      className={cn(
        'font-mono text-[11px]',
        source === 'sanctions' &&
          'border-status-critical/50 text-status-critical',
        source === 'typology' && 'border-viz-method/50 text-viz-method',
        source === 'tx_model' && 'border-viz-baseline/50 text-viz-baseline'
      )}
    >
      {SOURCE_LABELS[source] ?? source}
    </Badge>
  )
}

export function SeverityBadge({ severity }: { severity: AlertSeverity }) {
  const dotColor =
    severity === 'high'
      ? 'bg-status-critical'
      : severity === 'medium'
        ? 'bg-status-warning'
        : 'bg-status-good'
  const label =
    severity === 'high' ? 'High' : severity === 'medium' ? 'Medium' : 'Low'
  return (
    <span className='inline-flex items-center gap-1.5 text-xs font-medium capitalize'>
      <span className={cn('size-2 rounded-full', dotColor)} />
      {label}
    </span>
  )
}

export function AlertStatusBadge({ status }: { status: MonitoringAlertStatus }) {
  const label =
    status === 'open' ? 'Open' : status === 'in_case' ? 'In case' : 'Closed'
  return (
    <Badge
      variant='outline'
      className={cn(
        'text-[11px]',
        status === 'open' && 'border-status-warning/60 text-status-warning',
        status === 'in_case' && 'border-viz-method/60 text-viz-method',
        status === 'closed' && 'text-muted-foreground'
      )}
    >
      {label}
    </Badge>
  )
}

export function CaseStatusBadge({ status }: { status: CaseStatus }) {
  const label =
    status === 'open'
      ? 'Open'
      : status === 'under_review'
        ? 'Under review'
        : 'Closed'
  return (
    <Badge
      variant='outline'
      className={cn(
        'text-[11px]',
        status === 'open' && 'border-status-warning/60 text-status-warning',
        status === 'under_review' && 'border-viz-method/60 text-viz-method',
        status === 'closed' && 'border-status-good/60 text-status-good'
      )}
    >
      {label}
    </Badge>
  )
}

export function DecisionBadge({
  decision,
}: {
  decision: CaseDecision | null | undefined
}) {
  if (!decision) return <span className='text-xs text-muted-foreground'>–</span>
  return (
    <Badge
      variant='outline'
      className={cn(
        'text-[11px]',
        decision === 'str_filed'
          ? 'border-status-critical/60 text-status-critical'
          : 'border-status-good/60 text-status-good'
      )}
    >
      {decision === 'str_filed' ? 'STR filed' : 'No action'}
    </Badge>
  )
}

export function RoleBadge({ role }: { role: TenantRole | string }) {
  return (
    <Badge
      variant='secondary'
      className='text-[11px] font-medium capitalize'
    >
      {role}
    </Badge>
  )
}

/** Why an alert was raised, in full: long reasons wrap. Sanctions alerts start with the listed name. */
export function AlertReasons({
  alert,
  max = Infinity,
}: {
  alert: Pick<MonitoringAlert, 'source' | 'evidence' | 'reasons'>
  max?: number
}) {
  const reasons = Array.isArray(alert.reasons)
    ? alert.reasons.map(formatReason)
    : []
  const match = sanctionsMatch(alert)
  if (!reasons.length && !match) {
    return <span className='text-xs text-muted-foreground'>–</span>
  }
  const hidden = reasons.slice(max)
  return (
    <div className='max-w-sm min-w-56 space-y-1 text-xs whitespace-normal'>
      {match && (
        <div>
          <div className='font-medium'>{match.listed}</div>
          {match.screened && (
            <div className='text-muted-foreground'>
              Screened name: {match.screened}
            </div>
          )}
        </div>
      )}
      {reasons.length > 0 && (
        <div className='flex flex-wrap items-center gap-1'>
          {reasons.slice(0, max).map((r, idx) => (
            <Badge
              key={idx}
              variant='secondary'
              className='max-w-full shrink justify-start text-start text-[11px] font-normal whitespace-normal'
            >
              {r}
            </Badge>
          ))}
          {hidden.length > 0 && (
            <span
              className='text-[11px] text-muted-foreground'
              title={hidden.join('\n')}
            >
              +{hidden.length} more
            </span>
          )}
        </div>
      )}
    </div>
  )
}
