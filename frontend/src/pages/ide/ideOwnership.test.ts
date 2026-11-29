import { describe, expect, it } from 'vitest'
import {
  DEFAULT_FILTERS,
  buildTree,
  collapsesUnderParent,
  handedToMe,
  managedSummary,
  matches,
  ownershipBadge,
  type IdeSession,
} from './ideTree'

const s = (over: Partial<IdeSession>): IdeSession => ({
  id: over.id ?? Math.random().toString(36),
  title: 't',
  status: 'active',
  last_activity_at: '2026-10-16T12:00:00Z',
  ...over,
})
const ME = 'jj@dimagi.com'

describe('child-session ownership on /ide', () => {
  it('lists your own sessions and those handed to you by default, nothing else', () => {
    expect(DEFAULT_FILTERS.mineOnly).toBe(true)
    expect(matches(s({ started_by_you: true }), DEFAULT_FILTERS, ME)).toBe(true)
    expect(matches(s({ ownership: 'handoff', handoff_to: 'JJ@dimagi.com' }), DEFAULT_FILTERS, ME)).toBe(true)
    expect(matches(s({ ownership: 'handoff', handoff_to: 'mate@dimagi.com' }), DEFAULT_FILTERS, ME)).toBe(false)
    expect(matches(s({}), DEFAULT_FILTERS, ME)).toBe(false)
  })

  it('collapses a managed child under its listed parent, and only then', () => {
    const parent = s({ id: 'p', started_by_you: true, emdash_project: 'ada' })
    const kid = s({ id: 'k', ownership: 'managed', parent_session_id: 'p', started_by_you: true, emdash_project: 'hal' })
    const handed = s({ id: 'h', ownership: 'handoff', handoff_to: ME, parent_session_id: 'p', emdash_project: 'hal' })
    const tree = buildTree([parent, kid, handed], DEFAULT_FILTERS, undefined, ME)
    expect(tree.flatMap((f) => f.sessions.map((r) => r.id)).sort()).toEqual(['h', 'p'])
    expect(collapsesUnderParent(kid, new Set(['k']))).toBe(false)
  })

  it('counts managed children, running ones apart', () => {
    const kids = [s({ ownership: 'managed', running: true }), s({ ownership: 'managed' }), s({ ownership: 'handoff' })]
    expect(managedSummary(kids)).toBe('2 managed · 1 running')
    expect(managedSummary([s({})])).toBe('')
  })

  it('badges a row by who owns it', () => {
    expect(ownershipBadge(s({ ownership: 'managed', owner_agent_slug: 'ada' }), ME)).toBe('managed by ada')
    expect(ownershipBadge(s({ ownership: 'handoff', handoff_to: ME, handoff_reason: 'review the PR' }), ME)).toBe(
      'handed to you — review the PR',
    )
    expect(ownershipBadge(s({}), ME)).toBeNull()
    expect(handedToMe(s({ ownership: 'handoff', handoff_to: ME }), null)).toBe(false)
  })
})
