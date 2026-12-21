import { describe, expect, it } from 'vitest'
import { getCaseActionPermissions } from './permissions'

const ANALYST_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const REVIEWER_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

describe('getCaseActionPermissions', () => {
  it('allows analyst note, assign, and propose on open cases, and hides review', () => {
    const perms = getCaseActionPermissions({
      role: 'analyst',
      userId: ANALYST_ID,
      caseData: { status: 'open', proposed_by: null },
    })

    expect(perms.canNote).toBe(true)
    expect(perms.canAssign).toBe(true)
    expect(perms.canPropose).toBe(true)
    expect(perms.canSeeReview).toBe(false)
    expect(perms.canApprove).toBe(false)
    expect(perms.canReturn).toBe(false)
  })

  it('hides propose and review for analyst when case is under_review', () => {
    const perms = getCaseActionPermissions({
      role: 'analyst',
      userId: ANALYST_ID,
      caseData: { status: 'under_review', proposed_by: ANALYST_ID },
    })

    expect(perms.canNote).toBe(true)
    expect(perms.canAssign).toBe(true)
    expect(perms.canPropose).toBe(false)
    expect(perms.canSeeReview).toBe(false)
    expect(perms.canApprove).toBe(false)
    expect(perms.canReturn).toBe(false)
  })

  it('allows a different reviewer to approve or return a case under_review', () => {
    const perms = getCaseActionPermissions({
      role: 'reviewer',
      userId: REVIEWER_ID,
      caseData: { status: 'under_review', proposed_by: ANALYST_ID },
    })

    expect(perms.canSeeReview).toBe(true)
    expect(perms.canApprove).toBe(true)
    expect(perms.canReturn).toBe(true)
    expect(perms.isProposer).toBe(false)
    expect(perms.approveDisabledReason).toBeNull()
  })

  it('enforces four-eyes rule by disabling approve when reviewer is the proposer', () => {
    const perms = getCaseActionPermissions({
      role: 'reviewer',
      userId: REVIEWER_ID,
      caseData: { status: 'under_review', proposed_by: REVIEWER_ID },
    })

    expect(perms.canSeeReview).toBe(true)
    expect(perms.isProposer).toBe(true)
    expect(perms.canApprove).toBe(false)
    expect(perms.canReturn).toBe(false)
    expect(perms.approveDisabledReason).toMatch(/four-eyes/i)
  })

  it('enforces four-eyes rule for admin proposers too', () => {
    const selfPerms = getCaseActionPermissions({
      role: 'admin',
      userId: REVIEWER_ID,
      caseData: { status: 'under_review', proposed_by: REVIEWER_ID },
    })
    expect(selfPerms.canSeeReview).toBe(true)
    expect(selfPerms.canApprove).toBe(false)
    expect(selfPerms.canReturn).toBe(false)

    const otherPerms = getCaseActionPermissions({
      role: 'admin',
      userId: REVIEWER_ID,
      caseData: { status: 'under_review', proposed_by: ANALYST_ID },
    })
    expect(otherPerms.canSeeReview).toBe(true)
    expect(otherPerms.canApprove).toBe(true)
    expect(otherPerms.canReturn).toBe(true)
  })

  it('hides assign, propose, and review on closed cases', () => {
    const perms = getCaseActionPermissions({
      role: 'reviewer',
      userId: REVIEWER_ID,
      caseData: { status: 'closed', proposed_by: ANALYST_ID },
    })

    expect(perms.canAssign).toBe(false)
    expect(perms.canPropose).toBe(false)
    expect(perms.canSeeReview).toBe(false)
    expect(perms.canApprove).toBe(false)
    expect(perms.canReturn).toBe(false)
    expect(perms.canNote).toBe(true)
  })

  it('hides all actions when role is missing', () => {
    const perms = getCaseActionPermissions({
      role: null,
      userId: REVIEWER_ID,
      caseData: { status: 'open', proposed_by: null },
    })

    expect(perms.canNote).toBe(false)
    expect(perms.canAssign).toBe(false)
    expect(perms.canPropose).toBe(false)
    expect(perms.canSeeReview).toBe(false)
    expect(perms.canApprove).toBe(false)
    expect(perms.canReturn).toBe(false)
  })
})

describe('four-eyes fails closed', () => {
  it('blocks review when the proposer or the user is unknown', () => {
    for (const [userId, proposedBy] of [
      [null, 'u1'],
      ['u1', null],
      [undefined, null],
    ] as const) {
      const p = getCaseActionPermissions({
        role: 'reviewer',
        userId,
        caseData: { status: 'under_review', proposed_by: proposedBy },
      })
      expect(p.canApprove).toBe(false)
      expect(p.canReturn).toBe(false)
    }
  })
})
