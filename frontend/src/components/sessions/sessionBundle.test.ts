import { describe, expect, it } from 'vitest'

import { DEFAULT_FILTERS, buildTree, type IdeSession } from '@/pages/ide/ideTree'
import { bundleTitle, gatherBundles, isFolded, replySnippet, withFold } from './sessionBundle'

const bundle = { key: 'k1', address: 'virtual-board@dimagi.ai', team: 'Virtual board' }
const s = (id: string, over: Partial<IdeSession> = {}): IdeSession => ({
  id, title: 'Fwd: Q3', status: 'active', agent_slug: id, emdash_project: id, last_activity_at: '2026-12-21T19:00:00Z', ...over,
})

describe('team email bundles', () => {
  it('gathers one email to a team into one /ide folder, whatever agent each session is', () => {
    const tree = buildTree([s('ben', { bundle }), s('hal'), s('eric', { bundle })], DEFAULT_FILTERS)
    expect(tree.map((f) => [f.label, f.isBundle, f.isAgent, f.sessions.map((r) => r.id)])).toEqual([
      ['hal', false, true, ['hal']],
      ['Virtual board · Fwd: Q3', true, false, ['ben', 'eric']],
    ])
  })

  it('keeps two emails to the same team apart', () => {
    const tree = buildTree([s('ben', { bundle }), s('eric', { bundle: { ...bundle, key: 'k2' } })], DEFAULT_FILTERS)
    expect(tree).toHaveLength(2)
  })

  it('finds a bundled session by its team or its agent, not by the key', () => {
    const find = (query: string) => buildTree([s('ben', { bundle })], { ...DEFAULT_FILTERS, query }).length
    expect([find('virtual'), find('ben'), find('bundle:')]).toEqual([1, 1, 0])
  })

  it('gathers a flat list where the first of the bundle sorts', () => {
    const groups = gatherBundles([s('ben', { bundle }), s('hal'), s('eric', { bundle })])
    expect(groups.map((g) => g.rows.map((r) => r.id))).toEqual([['ben', 'eric'], ['hal']])
  })

  it('starts a bundle folded and a folder open, and folds either way', () => {
    const none = new Set<string>()
    expect([isFolded(none, 'bundle:k1'), isFolded(none, 'hal')]).toEqual([true, false])
    const opened = withFold(none, 'bundle:k1', false)
    expect(isFolded(opened, 'bundle:k1')).toBe(false)
    expect(isFolded(withFold(opened, 'bundle:k1', true), 'bundle:k1')).toBe(true)
    expect(isFolded(withFold(none, 'hal', true), 'hal')).toBe(true)
  })

  it('never puts a private session\'s title in the heading', () => {
    expect(bundleTitle([{ bundle, title: 'secret', sensitive: true }])).toBe('Virtual board')
  })

  it('shortens a reply to one plain line', () => {
    expect(replySnippet('**Keep** the bet.\n\n- one')).toBe('Keep the bet. - one')
  })
})
