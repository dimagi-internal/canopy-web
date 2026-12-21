import { describe, expect, it } from 'vitest'

import { grantPageFor, pageAppFor, tokenUrlFor } from './grantPage'

/**
 * The keys must match `apps/host_grants/self_host.py::PAGE_SCOPES` exactly — a key
 * the server does not know is silently no grant, so a typo here would look
 * like an agent that simply cannot read the page.
 */
describe('which page the widget names when it mints', () => {
  it('names the pages canopy grants on', () => {
    expect(grantPageFor('/w/connect/agents/ace/tasks')).toBe('agent.tasks')
    expect(grantPageFor('/w/connect/agents/ace/skills/history')).toBe('agent.skill_history')
    expect(grantPageFor('/ide')).toBe('ide')
    expect(grantPageFor('/supervisor')).toBe('supervisor')
    expect(grantPageFor('/ide/0b6f5a1e-2c3d-4e5f-8a9b-0c1d2e3f4a5b')).toBe('ide')
  })

  it('names nothing anywhere else, so those mints carry no grant', () => {
    for (const path of ['/', '/w/connect', '/w/connect/agents/ace/work', '/w/connect/agents/ace/inbox', '/w/connect/agents/ace/skills',
      '/w/connect/settings/members', '/w/connect/agents/ace/tasks/extra', '/w/connect/sessions/123',
      // The retired Insights feed: no longer a grant page.
      '/insights', '/ide/a/b', '/ideas', '/supervisor/x']) {
      expect(grantPageFor(path)).toBe('')
    }
  })

  it('adds ?page= only when there is a page to name, and ?workspace= when the page is in one', () => {
    expect(tokenUrlFor('/canopy/api/embed/token', '/w/connect/agents/ace/tasks'))
      .toBe('/canopy/api/embed/token?page=agent.tasks&workspace=connect')
    expect(tokenUrlFor('/canopy/api/embed/token', '/w/marshellis/views/gmail-clean-up'))
      .toBe('/canopy/api/embed/token?workspace=marshellis')
    expect(tokenUrlFor('/canopy/api/embed/token', '/ide')).toBe('/canopy/api/embed/token?page=ide')
    expect(tokenUrlFor('/canopy/api/embed/token', '/')).toBe('/canopy/api/embed/token')
  })

  it('adds ?app= on a workspace app\'s page, so a conversation started there is held in that app', () => {
    expect(pageAppFor('/w/marshellis/apps/household/week')).toBe('household')
    expect(pageAppFor('/w/marshellis/apps/household')).toBe('household')
    expect(pageAppFor('/w/marshellis/apps')).toBe('')
    expect(pageAppFor('/w/marshellis/views/household')).toBe('')
    expect(tokenUrlFor('/canopy/api/embed/token', '/w/marshellis/apps/household/week'))
      .toBe('/canopy/api/embed/token?workspace=marshellis&app=household')
  })
})
