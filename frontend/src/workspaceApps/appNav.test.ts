import { describe, expect, it } from 'vitest'
import { buildMenu, fitCount, groupOf, splitTabs } from './appNav'

const page = (slug: string) => ({ slug, title: slug.toUpperCase() })
const PAGES = ['today', 'meeting-logger', 'email-logger', 'compose', 'coach', 'settings'].map(page)
const slugs = (ps: { slug: string }[]) => ps.map((p) => p.slug)

describe('buildMenu', () => {
  it('without a declared menu, every page is a tab', () => {
    const m = buildMenu(PAGES, null)
    expect(slugs(m.primary)).toEqual(slugs(PAGES))
    expect(m.groups).toEqual([])
    expect(m.more).toEqual([])
    expect(slugs(buildMenu(PAGES, { primary: [], groups: [] }).primary)).toEqual(slugs(PAGES))
  })

  it('puts primary pages first, groups as menus, and what it leaves out under More', () => {
    const m = buildMenu(PAGES, { primary: ['compose', 'today'], groups: [{ label: 'Log', pages: ['email-logger', 'meeting-logger'] }] })
    expect(slugs(m.primary)).toEqual(['compose', 'today'])
    expect(m.groups.map((g) => [g.label, slugs(g.pages)])).toEqual([['Log', ['email-logger', 'meeting-logger']]])
    expect(slugs(m.more)).toEqual(['coach', 'settings'])
  })

  it("skips a listed page the viewer does not have, and drops a group left empty", () => {
    const m = buildMenu(PAGES.filter((p) => p.slug !== 'compose'), {
      primary: ['today', 'compose'], groups: [{ label: 'Write', pages: ['compose'] }, { label: 'Log', pages: ['email-logger'] }],
    })
    expect(slugs(m.primary)).toEqual(['today'])
    expect(m.groups.map((g) => g.label)).toEqual(['Log'])
  })

  it('merges a group the manifest calls More with the leftovers', () => {
    const m = buildMenu(PAGES, { primary: ['today'], groups: [{ label: 'more', pages: ['settings'] }] })
    expect(m.groups).toEqual([])
    expect(slugs(m.more)).toEqual(['settings', 'meeting-logger', 'email-logger', 'compose', 'coach'])
  })
})

describe('fitCount', () => {
  it('fits everything when it all fits, with no room kept for More', () => {
    expect(fitCount([50, 50, 50], 158, 40, 4)).toBe(3)
  })

  it('keeps room for More once anything folds', () => {
    // 3 x 50 + 2 gaps = 158 > 150: More (40) + 50 + 4 + 50 = 144 fits two, a third would be 198.
    expect(fitCount([50, 50, 50], 150, 40, 4)).toBe(2)
    expect(fitCount([50, 50, 50], 60, 40, 4)).toBe(0)
  })

  it('stops at the first tab that does not fit (order is kept)', () => {
    expect(fitCount([30, 200, 30], 120, 20, 0)).toBe(1)
  })
})

describe('splitTabs', () => {
  const tabs = ['a', 'b', 'c', 'd', 'e'].map(page)

  it('shows the first n and folds the rest', () => {
    const { shown, folded } = splitTabs(tabs, 3)
    expect(slugs(shown)).toEqual(['a', 'b', 'c'])
    expect(slugs(folded)).toEqual(['d', 'e'])
  })

  it('keeps the page you are on a tab, folding the one it displaces', () => {
    const { shown, folded } = splitTabs(tabs, 3, 'e')
    expect(slugs(shown)).toEqual(['a', 'b', 'e'])
    expect(slugs(folded)).toEqual(['c', 'd'])
  })

  it('with no room at all, everything folds', () => {
    const { shown, folded } = splitTabs(tabs, 0, 'e')
    expect(shown).toEqual([])
    expect(folded).toHaveLength(5)
  })
})

describe('groupOf', () => {
  it('names the group a page is under, or null', () => {
    const m = buildMenu(PAGES, { primary: ['today'], groups: [{ label: 'Log', pages: ['email-logger'] }] })
    expect(groupOf(m, 'email-logger')).toBe('Log')
    expect(groupOf(m, 'today')).toBeNull()
    expect(groupOf(m, undefined)).toBeNull()
  })
})
