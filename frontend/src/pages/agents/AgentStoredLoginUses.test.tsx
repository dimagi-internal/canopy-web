// @vitest-environment jsdom
// The stored login's uses on the Security tab: a total for 30 days and, per route, the
// client, the reason it gave and when it was last seen. Nothing for someone who may not read it.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import type * as StoredLoginApi from '@/api/storedLogin'

const api = vi.hoisted(() => ({ listStoredLoginUses: vi.fn<typeof StoredLoginApi.listStoredLoginUses>() }))
vi.mock(import('@/api/storedLogin'), () => api)

const { AgentStoredLoginUses } = await import('./AgentStoredLoginUses')

const ROW = {
  agent: 'echo', agent_name: 'Echo', workspace: 'dimagi', token_id: 1, token_label: 'canopy-pat',
  day: '2026-12-21', method: 'GET', route: 'api/me/', via: 'rest', client: 'canopy-cli/1.0',
  ip: '10.0.0.1', reason: 'turn-token-refused-409', turn_id: '', first_seen: '2026-12-21T10:00:00Z',
  last_seen: '2026-12-21T11:00:00Z', count: 4, last_status: 200,
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentStoredLoginUses', () => {
  it('shows the total and each route with its client and reason', async () => {
    api.listStoredLoginUses.mockResolvedValue([ROW, { ...ROW, route: 'api/agents/<slug>/', reason: '', count: 1, via: 'mcp' }])
    render(<AgentStoredLoginUses slug="echo" />)
    expect((await screen.findByTestId('stored-login-uses-total')).textContent).toBe(
      'Stored login used 5 times in the last 30 days.')
    expect(screen.getByText('turn-token-refused-409')).toBeTruthy()
    expect(screen.getByText('not given')).toBeTruthy()
    expect(screen.getByText('(MCP)', { exact: false })).toBeTruthy()
    expect(api.listStoredLoginUses).toHaveBeenCalledWith('echo')
  })

  it('shows nothing to someone the route refuses', async () => {
    api.listStoredLoginUses.mockRejectedValue(new Error('404'))
    render(<AgentStoredLoginUses slug="echo" />)
    await new Promise((r) => setTimeout(r, 0))
    expect(screen.queryByTestId('stored-login-uses')).toBeNull()
  })
})
