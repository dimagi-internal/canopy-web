import { describe, expect, it, vi } from 'vitest'

const disconnectMine = vi.fn<typeof ConnectionsApi.disconnectMine>()
const listMyConnections = vi.fn<typeof ConnectionsApi.listMyConnections>()
const endTemporaryAccess = vi.fn<typeof ConnectionsApi.endTemporaryAccess>()
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  disconnectMine: (...a) => disconnectMine(...a),
  listMyConnections: (...a) => listMyConnections(...a),
  endTemporaryAccess: (...a) => endTemporaryAccess(...a),
}))

import { checkConnect, connectOutcome, disconnectLent, lendStartPath } from './connections'
import type * as ConnectionsApi from '@/api/connections'
import { partial } from '@/testing/partial'

describe('disconnectLent', () => {
  it('answers the outcome alone, which is what a view is promised', async () => {
    listMyConnections.mockResolvedValue(partial({ connections: [{ id: 'c1', state: 'active', statement: { agents: ['bailey'] } }] }))
    disconnectMine.mockResolvedValue({ outcome: 'revoked', machine_revokes: false })
    await expect(disconnectLent('c1', 'bailey', ['bailey'])).resolves.toBe('revoked')
  })
  it('ends short-lived access through its own route, only for the agent it was lent to', async () => {
    listMyConnections.mockResolvedValue(partial({ connections: [], temporary: [{ id: 't1', agent: 'bailey' }] }))
    endTemporaryAccess.mockResolvedValue({ outcome: 'revoked' })
    await expect(disconnectLent('t1', 'bailey', ['bailey'])).resolves.toBe('revoked')
    await expect(disconnectLent('t1', 'eva', ['bailey', 'eva'])).rejects.toThrow(/not lent to eva/)
  })
})

describe('checkConnect', () => {
  it('refuses an agent the view does not declare', () => {
    expect(checkConnect({ agent: 'eva', provider: 'google' }, ['bailey'])).toMatch(/declares no task/)
  })
  it('refuses a time limit out of range rather than dropping it', () => {
    expect(checkConnect({ agent: 'bailey', provider: 'google', minutes: 1 }, ['bailey'])).toMatch(/5 to 10080/)
    expect(checkConnect({ agent: 'bailey', provider: 'google', minutes: 20000 }, ['bailey'])).toMatch(/5 to 10080/)
  })
  it('keeps the limits it was given', () => {
    expect(checkConnect({ agent: 'bailey', provider: 'google', minutes: 240, ownerTurnsOnly: true }, ['bailey']))
      .toEqual({ agent: 'bailey', provider: 'google', minutes: 240, ownerTurnsOnly: true })
  })
})

describe('temporary access', () => {
  it('asks for it, always kept to turns the viewer starts, and any time limit is dropped', () => {
    expect(checkConnect({ agent: 'bailey', provider: 'google', temporary: true, minutes: 240 }, ['bailey']))
      .toEqual({ agent: 'bailey', provider: 'google', ownerTurnsOnly: true, temporary: true })
  })
  it('starts with temporary=1 and no lend limits', () => {
    const path = lendStartPath({ agent: 'bailey', provider: 'google', ownerTurnsOnly: true, temporary: true }, 'w', '/w/w/views/2')
    expect(path).toContain('temporary=1')
    expect(path).toContain('for_agent=bailey')
    expect(path).not.toContain('lend_minutes')
    expect(path).not.toContain('owner_turns_only')
  })
})

describe('lendStartPath', () => {
  it('starts the connect with the limits, coming back to the page', () => {
    const url = lendStartPath({ agent: 'bailey', provider: 'google', minutes: 240, ownerTurnsOnly: true }, 'marshellis', '/w/marshellis/views/2')
    const q = new URL(url, 'https://x.invalid').searchParams
    expect(url).toContain('/auth/connections/google/marshellis/start/')
    expect(Object.fromEntries(q)).toEqual({
      return_to: '/w/marshellis/views/2', for_agent: 'bailey', lend_minutes: '240', owner_turns_only: '1',
    })
  })
})

describe('connectOutcome', () => {
  it('reads what the server added, and nothing when it added nothing', () => {
    expect(connectOutcome('?connection=google&status=error&reason=no_vault_key'))
      .toEqual({ provider: 'google', status: 'error', reason: 'no_vault_key' })
    expect(connectOutcome('?tab=x')).toBeNull()
  })
})
