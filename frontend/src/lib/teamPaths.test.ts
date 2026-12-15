import { afterEach, describe, expect, it } from 'vitest'
import { UNSAFE_createMemoryHistory as createMemoryHistory } from 'react-router-dom'
import { canonicalPath, displayPath, registerTeams, teamHistory } from './teamPaths'
import { switcherWorkspaces } from '@/components/AppLayout/AppLayout'

const WS = [
  { slug: 'dimagi', kind: 'workspace', parent: null },
  { slug: 'strategy', kind: 'workspace', parent: 'dimagi' },
  { slug: 'strategy-virtual-board-94a5', kind: 'team', parent: 'strategy' },
]

afterEach(() => registerTeams([]))

describe('a team is addressed under its workspace', () => {
  it('shows a team path nested, and reads the nested path back as the team', () => {
    registerTeams(WS)
    expect(displayPath('/w/strategy-virtual-board-94a5/team')).toBe('/w/strategy/teams/virtual-board-94a5/team')
    expect(displayPath('/w/strategy-virtual-board-94a5')).toBe('/w/strategy/teams/virtual-board-94a5')
    expect(canonicalPath('/w/strategy/teams/virtual-board-94a5/agents/pg')).toBe('/w/strategy-virtual-board-94a5/agents/pg')
  })

  it('leaves a workspace, an unknown slug and a non-tenant path alone', () => {
    registerTeams(WS)
    for (const p of ['/w/strategy/agents', '/w/dimagi', '/w/elsewhere-x-1234/team', '/home', '/w/strategy/settings/teams']) {
      expect(displayPath(p)).toBe(p)
      expect(canonicalPath(p)).toBe(p)
    }
  })

  it('reads a nested path before the team list has loaded (an anonymous viewer)', () => {
    expect(canonicalPath('/w/strategy/teams/virtual-board-94a5/share/tok')).toBe('/w/strategy-virtual-board-94a5/share/tok')
  })

  it('gives the router canonical paths and the address bar nested ones', () => {
    registerTeams(WS)
    const inner = createMemoryHistory({ initialEntries: ['/canopy/w/strategy/teams/virtual-board-94a5/team'] })
    const h = teamHistory(inner, '/canopy')
    expect(h.location.pathname).toBe('/canopy/w/strategy-virtual-board-94a5/team')
    h.push('/canopy/w/strategy-virtual-board-94a5/agents?x=1')
    expect(inner.location.pathname).toBe('/canopy/w/strategy/teams/virtual-board-94a5/agents')
    expect(inner.location.search).toBe('?x=1')
    expect(h.location.pathname).toBe('/canopy/w/strategy-virtual-board-94a5/agents')
    expect(h.createHref({ pathname: '/canopy/w/strategy-virtual-board-94a5/mail' })).toBe('/canopy/w/strategy/teams/virtual-board-94a5/mail')
    h.push('/canopy/w/strategy/agents')
    expect(inner.location.pathname).toBe('/canopy/w/strategy/agents')
  })
})

it('rewrites an old flat address in place once the team list arrives', () => {
  const calls: string[] = []
  const win = {
    location: { pathname: '/w/strategy-virtual-board-94a5/team', search: '?a=1', hash: '' },
    history: { state: { idx: 3 }, replaceState: (_s: unknown, _t: string, url: string) => { calls.push(url) } },
  } as unknown as Pick<Window, 'location' | 'history'>
  teamHistory(createMemoryHistory(), '/', win)
  registerTeams(WS)
  expect(calls).toEqual(['/w/strategy/teams/virtual-board-94a5/team?a=1'])
})

describe('the workspace switcher', () => {
  it('lists workspaces and no team', () => {
    expect(switcherWorkspaces(WS).map((w) => w.slug)).toEqual(['dimagi', 'strategy'])
  })

  it('keeps a team whose workspace the caller is not in, as their only way to it', () => {
    expect(switcherWorkspaces(WS.filter((w) => w.slug !== 'strategy')).map((w) => w.slug))
      .toEqual(['dimagi', 'strategy-virtual-board-94a5'])
  })
})
