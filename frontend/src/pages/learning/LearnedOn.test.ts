import { describe, expect, it } from 'vitest'

import { topOf } from './LearnedOn'

describe('topOf', () => {
  const org = { slug: 'org', parent: null }, mid = { slug: 'mid', parent: 'org' }, low = { slug: 'low', parent: 'mid' }

  it('climbs only through workspaces the viewer is in, and never out of a team', () => {
    expect(topOf([org, mid, low], 'low')).toBe('org')
    expect(topOf([mid, low], 'low')).toBe('mid')
    expect(topOf([org, low], 'low')).toBe('low')
    expect(topOf([org, { slug: 'crew', parent: 'org', kind: 'team' }], 'crew')).toBe('crew')
  })
})
