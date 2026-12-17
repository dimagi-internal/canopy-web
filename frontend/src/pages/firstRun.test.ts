import { describe, it, expect } from 'vitest'
import { firstRunState, shouldOfferCreateForm } from './firstRun'

describe('firstRunState', () => {
  it('is loading while the workspace list is unresolved, regardless of eligibility', () => {
    // Two cases with opposite `canCreate` values, both loading — this is the
    // mutation guard: deleting the `loading` check entirely would make the
    // first of these return 'can-create' instead.
    expect(firstRunState({ loading: true, workspaceCount: 0, canCreate: true })).toBe('loading')
    expect(firstRunState({ loading: true, workspaceCount: 0, canCreate: false })).toBe('loading')
  })

  it.each([
    ['is ready once the user has at least one workspace', false, 1, false, 'ready'],
    ['offers creation to an eligible user with no workspace', false, 0, true, 'can-create'],
    ['asks an ineligible user for an invite instead of offering a button that 403s', false, 0, false, 'needs-invite'],
    // Guards the ordering: an eligible user WITH a workspace must be routed on,
    // not parked on the first-run screen.
    ['prefers ready over creation when the user already belongs somewhere', false, 2, true, 'ready'],
    // Even though workspaceCount > 0 would normally mean 'ready', a still-loading
    // list means that count isn't trustworthy yet.
    ['prefers loading over ready when the workspace list has not resolved yet', true, 1, true, 'loading'],
  ] as const)('%s', (_, loading, workspaceCount, canCreate, state) => {
    expect(firstRunState({ loading, workspaceCount, canCreate })).toBe(state)
  })
})

describe('shouldOfferCreateForm', () => {
  it('respects eligibility even when alwaysOfferForm is true (the F1 gate)', () => {
    // An invite-admitted user holding no membership may not create a workspace.
    // On /new-workspace, passing alwaysOfferForm=true should NOT bypass the
    // eligibility check — offering a form would 403.
    expect(shouldOfferCreateForm({ state: 'ready', canCreate: false, alwaysOfferForm: true })).toBe(
      false,
    )
  })

  it.each([
    ['offers the form on /new-workspace to an eligible user who already belongs somewhere', 'ready', true, true, true],
    ['offers the form to an eligible user with no workspace', 'can-create', true, false, true],
    ['does not offer the form to an ineligible user with no workspace', 'needs-invite', false, false, false],
  ] as const)('%s', (_, state, canCreate, alwaysOfferForm, offered) => {
    expect(shouldOfferCreateForm({ state, canCreate, alwaysOfferForm })).toBe(offered)
  })
})
