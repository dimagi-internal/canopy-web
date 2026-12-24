import { describe, expect, it } from 'vitest'
import {
  DEFAULT_FILTERS,
  buildTree,
  childLinks,
  collapsedIds,
  handedToMe,
  matches,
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
const ids = (tree: ReturnType<typeof buildTree>) => tree.flatMap((f) => f.sessions.map((r) => r.id)).sort()

describe('child-session ownership on /ide', () => {
  it('keeps the default list as it was: every session, not only yours', () => {
    expect(DEFAULT_FILTERS.mineOnly).toBe(false)
    expect(matches(s({}), DEFAULT_FILTERS, ME)).toBe(true)
  })

  it('"Started by me" also keeps the sessions handed to you', () => {
    const mine = { ...DEFAULT_FILTERS, mineOnly: true }
    expect(matches(s({ ownership: 'handoff', handoff_to: 'JJ@dimagi.com' }), mine, ME)).toBe(true)
    expect(matches(s({ ownership: 'handoff', handoff_to: 'mate@dimagi.com' }), mine, ME)).toBe(false)
    expect(handedToMe(s({ ownership: 'handoff', handoff_to: ME }), null)).toBe(false)
  })

  it('shows a managed child only as its link under the parent; a handoff child keeps its own row too', () => {
    const parent = s({ id: 'p', emdash_project: 'ada' })
    const kid = s({ id: 'k', ownership: 'managed', parent_session_id: 'p', emdash_project: 'hal' })
    const handed = s({ id: 'h', ownership: 'handoff', handoff_to: ME, parent_session_id: 'p', emdash_project: 'hal' })
    const legacy = s({ id: 'l', parent_session_id: 'p', emdash_project: 'hal' })
    const all = [parent, kid, handed, legacy]
    expect(ids(buildTree(all, DEFAULT_FILTERS, undefined, ME))).toEqual(['h', 'l', 'p'])
    // The link rows under the parent are unchanged: all three children, managed included.
    expect((childLinks(all, DEFAULT_FILTERS).get('p') ?? []).map((c) => c.id).sort()).toEqual(['h', 'k', 'l'])
  })

  it('never hides a managed child whose parent has no row of its own', () => {
    const orphan = s({ id: 'k', ownership: 'managed', parent_session_id: 'gone' })
    expect(ids(buildTree([orphan], DEFAULT_FILTERS))).toEqual(['k'])
    const archivedParent = s({ id: 'p', status: 'archived' })
    const kid = s({ id: 'k2', ownership: 'managed', parent_session_id: 'p' })
    expect(ids(buildTree([archivedParent, kid], DEFAULT_FILTERS))).toEqual(['k2'])
    const mine = { ...DEFAULT_FILTERS, mineOnly: true }
    const othersParent = s({ id: 'p2' })
    const myKid = s({ id: 'k3', ownership: 'managed', parent_session_id: 'p2', started_by_you: true })
    expect(ids(buildTree([othersParent, myKid], mine))).toEqual(['k3'])
  })

  it('folds a managed grandchild under the top row, linked there with its parent', () => {
    const root = s({ id: 'r' })
    const kid = s({ id: 'k', ownership: 'managed', parent_session_id: 'r' })
    const grandkid = s({ id: 'g', ownership: 'managed', parent_session_id: 'k' })
    expect([...collapsedIds([root, kid, grandkid], DEFAULT_FILTERS)].sort()).toEqual(['g', 'k'])
    expect(ids(buildTree([root, kid, grandkid], DEFAULT_FILTERS))).toEqual(['r'])
    const links = childLinks([root, kid, grandkid], DEFAULT_FILTERS, new Set(['k', 'g']))
    expect([...links.keys()]).toEqual(['r'])
    expect(links.get('r')?.map((c) => c.id).sort()).toEqual(['g', 'k'])
  })

  it('keeps a managed grandchild on its own row when its parent is not shown', () => {
    const kid = s({ id: 'k', ownership: 'managed', parent_session_id: 'r', status: 'archived' })
    const grandkid = s({ id: 'g', ownership: 'managed', parent_session_id: 'k' })
    expect(ids(buildTree([s({ id: 'r' }), kid, grandkid], DEFAULT_FILTERS))).toEqual(['g', 'r'])
  })

  it('never hides sessions whose parents go round in a circle', () => {
    const a = s({ id: 'a', ownership: 'managed', parent_session_id: 'b' })
    const b = s({ id: 'b', ownership: 'managed', parent_session_id: 'a' })
    const c = s({ id: 'c', ownership: 'managed', parent_session_id: 'a' })
    expect(ids(buildTree([a, b, c], DEFAULT_FILTERS))).toEqual(['a', 'b', 'c'])
  })
})
