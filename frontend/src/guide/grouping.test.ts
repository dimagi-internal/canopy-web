import { describe, it, expect } from 'vitest'
import { guideGroups } from './grouping'
import { SURFACES } from './surfaces'

describe('guideGroups', () => {
  it('places every surface in exactly one group', () => {
    const grouped = guideGroups().flatMap((g) => g.surfaces.map((s) => s.path))
    expect(grouped.length).toBe(SURFACES.length)
    expect(new Set(grouped).size).toBe(SURFACES.length)
  })

  it('never drops a surface, even one nothing claims', () => {
    const groups = guideGroups([
      { path: '/nowhere-at-all', title: 'Orphan', use: 'Never.' },
    ])
    expect(groups).toEqual([
      { label: 'Elsewhere', surfaces: [expect.objectContaining({ path: '/nowhere-at-all' })] },
    ])
  })

  it('groups the agent rail rather than letting Agents absorb it', () => {
    // The rail sits under /w/:workspace/agents/:slug/, and nav has
    // /w/:workspace/agents — so without group-first assignment every rail
    // section would land in Agents and this group would be empty.
    const rail = guideGroups().find((g) => g.label === 'Agent workspace')
    expect(rail?.surfaces.map((s) => s.path)).toContain('/w/:workspace/agents/:slug/tasks')
    const fleet = guideGroups().find((g) => g.label === 'Agents')
    expect(fleet?.surfaces.map((s) => s.path)).toContain('/w/:workspace/agents')
    expect(fleet?.surfaces.map((s) => s.path)).not.toContain('/w/:workspace/agents/:slug/tasks')
  })

  it('files every page under a menu, its home, or its own group', () => {
    // Elsewhere is the safety net, not a place: a page lands there only when the
    // registry forgot to say where it lives.
    const elsewhere = guideGroups().find((g) => g.label === 'Elsewhere')
    const lost = elsewhere?.surfaces.map((s) => s.path) ?? []
    expect(lost, `give these a home or group in guide/surfaces.ts: ${lost.join(', ')}`).toEqual([])
  })

  it('files every agent-console section in the agent workspace', () => {
    const rail = SURFACES.filter((s) => s.path.startsWith('/w/:workspace/agents/:slug/'))
    expect(rail.filter((s) => s.group !== 'Agent workspace').map((s) => s.path)).toEqual([])
  })
})
