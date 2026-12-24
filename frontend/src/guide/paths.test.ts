import { describe, it, expect } from 'vitest'
// `?raw` rather than node:fs — the frontend tsconfig carries no Node types,
// and this is the pattern src/auth/publicLinkRoutes.test.ts already uses to
// compare source files.
import guideSrc from '../pages/GuidePage.tsx?raw'
import aboutSrc from '../pages/AboutPage.tsx?raw'
import { USER_ROLES } from './paths'
import { describedPaths } from './surfaces'

describe('USER_ROLES', () => {
  it('only references surfaces that are actually documented', () => {
    // The coupling that keeps the public page honest: it cannot promise a
    // surface the guide does not describe.
    const known = describedPaths()
    const dangling = USER_ROLES.flatMap((p) => p.surfaces.filter((s) => !known.has(s)))
    expect(dangling, `paths referencing undocumented surfaces: ${dangling.join(', ')}`).toEqual([])
  })

  it('every surface reference is a route, not an external entry point', () => {
    // Filtering to `s.startsWith('/')` here would let a non-route reference
    // (a bare command name, a domain) slip past the check above entirely —
    // silently exempting it from "must be documented" rather than deciding
    // that on purpose. If a genuinely external entry point is ever needed,
    // that is a deliberate exception to carve out here, not a default.
    const nonRoutes = USER_ROLES.flatMap((p) => p.surfaces.filter((s) => !s.startsWith('/')))
    expect(nonRoutes, `non-route surface references: ${nonRoutes.join(', ')}`).toEqual([])
  })

  it('renders every field it declares — no field guarded but invisible', () => {
    // The defect this catches, from experience: a required field plus a test
    // asserting it is non-empty, which no page ever renders. The test then
    // guards data no reader can see, and `enforcement` in particular exists to
    // stop these tiers reading as a clean ladder when they are only partly
    // enforced. A caveat nobody can see is not a caveat.
    for (const field of ['title', 'who', 'enforcement', 'startHere', 'surfaces'] as const) {
      expect(guideSrc, `GuidePage never renders UserRole.${field}`).toContain(`.${field}`)
      expect(aboutSrc, `AboutPage never renders UserRole.${field}`).toContain(`.${field}`)
    }
  })
})
