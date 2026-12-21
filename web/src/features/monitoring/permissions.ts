import { type MonitoringCase, type TenantRole } from '@/lib/monitoring-api'

export type CaseActionPermissions = {
  canNote: boolean
  canAssign: boolean
  canPropose: boolean
  canSeeReview: boolean
  canApprove: boolean
  canReturn: boolean
  isProposer: boolean
  approveDisabledReason: string | null
  returnDisabledReason: string | null
}

export function getCaseActionPermissions(input: {
  role: TenantRole | null | undefined
  userId: string | null | undefined
  caseData: Pick<MonitoringCase, 'status' | 'proposed_by'>
}): CaseActionPermissions {
  const { role, userId, caseData } = input
  const isMember =
    role === 'analyst' || role === 'reviewer' || role === 'admin'
  const isReviewer = role === 'reviewer' || role === 'admin'
  const isProposer = Boolean(
    userId && caseData.proposed_by && caseData.proposed_by === userId
  )

  if (!isMember) {
    return {
      canNote: false,
      canAssign: false,
      canPropose: false,
      canSeeReview: false,
      canApprove: false,
      canReturn: false,
      isProposer,
      approveDisabledReason: null,
      returnDisabledReason: null,
    }
  }

  const canNote = true
  const canAssign = caseData.status !== 'closed'
  const canPropose = caseData.status === 'open'
  const canSeeReview = isReviewer && caseData.status === 'under_review'
  // Four-eyes fails closed: without both identities known, nobody may review.
  const identitiesKnown = Boolean(userId && caseData.proposed_by)
  const canApprove = canSeeReview && identitiesKnown && !isProposer
  const canReturn = canSeeReview && identitiesKnown && !isProposer

  const approveDisabledReason =
    canSeeReview && isProposer
      ? 'Four-eyes rule: you proposed this decision, so a different reviewer must approve it.'
      : null
  const returnDisabledReason =
    canSeeReview && isProposer
      ? 'Four-eyes rule: you proposed this decision, so a different reviewer must review it.'
      : null

  return {
    canNote,
    canAssign,
    canPropose,
    canSeeReview,
    canApprove,
    canReturn,
    isProposer,
    approveDisabledReason,
    returnDisabledReason,
  }
}
