import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { MyVaultGrantOut, ZkStateOut, ZkTargetOut } from '@/api/vault'

const grantPending = vi.fn()
const grantWorkspaceVaultPending = vi.fn()
vi.mock('./agentVault', async (orig) => ({ ...(await orig<typeof import('./agentVault')>()), grantPending: (...a: unknown[]) => grantPending(...a) }))
vi.mock('./workspaceVault', () => ({ grantWorkspaceVaultPending: (...a: unknown[]) => grantWorkspaceVaultPending(...a) }))

import { grantEveryPending, planOf } from './grantEveryPending'

const machine = (id: string, extra: Partial<ZkTargetOut> = {}): ZkTargetOut => ({
  kind: 'device', target: id, public_jwk: { kty: 'EC', crv: 'P-256', x: 'x', y: 'y' }, ecdh_jkt: `jkt-${id}`,
  runner_name: `box-${id}`, ...extra } as ZkTargetOut)

const vault = (name: string, pending: ZkTargetOut[], extra: Partial<MyVaultGrantOut> = {}): MyVaultGrantOut => ({
  kind: 'agent', vault_id: `v-${name}`, workspace: 'dimagi', agent: name, name, kv: 1, can_grant: true, reason: '',
  granters: ['jj@dimagi.com'], pending, ...extra } as MyVaultGrantOut)

const state = (pending: ZkTargetOut[]) => ({ pending } as unknown as ZkStateOut)

describe('grantEveryPending', () => {
  beforeEach(() => {
    grantPending.mockReset()
    grantWorkspaceVaultPending.mockReset()
  })

  it('unlocks once for every vault and grants each only what its plan showed', async () => {
    const a = vault('budgy', [machine('1')])
    const b = vault('rivet', [machine('2')])
    const ws = vault('Shared', [machine('3')], { kind: 'workspace', agent: null })
    const me = { userId: '1' }
    const unlock = vi.fn(async () => me as never)
    grantPending.mockImplementation(async (_slug: string, u: () => Promise<unknown>, only: (t: ZkTargetOut) => boolean) => {
      await u()
      // A target that appeared after the plan is never granted by this run.
      expect(only(machine('99'))).toBe(false)
      return state([])
    })
    grantWorkspaceVaultPending.mockResolvedValue(state([]))
    const out = await grantEveryPending([a, b, ws].map(planOf), unlock)
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(grantPending.mock.calls.map((c) => c[0])).toEqual(['budgy', 'rivet'])
    expect(grantWorkspaceVaultPending.mock.calls[0][0]).toBe('v-Shared')
    expect(grantWorkspaceVaultPending.mock.calls[0][1]).toBe(me)
    expect(out.map((r) => [r.vault.name, r.granted.map((t) => t.target), r.waiting.length])).toEqual([
      ['budgy', ['1'], 0], ['rivet', ['2'], 0], ['Shared', ['3'], 0]])
  })

  it('says why a vault stays blocked and goes on with the rest', async () => {
    const noCopy = vault('neo', [machine('4')], { can_grant: false, reason: 'no_copy', granters: ['ann@dimagi.com'] })
    const held = vault('oolong', [machine('5', { blocked: 'rotation campaign' })])
    const broken = vault('alafia-test', [machine('6')])
    const fine = vault('budgy', [machine('7')])
    grantPending.mockImplementation(async (slug: string, u: () => Promise<unknown>) => {
      await u()
      if (slug === 'alafia-test') throw new Error('Could not grant access')
      return state([])
    })
    const out = await grantEveryPending([noCopy, held, broken, fine].map(planOf), async () => ({}) as never)
    const by = Object.fromEntries(out.map((r) => [r.vault.name, r]))
    expect(by.neo.why).toContain('You hold no copy')
    expect(by.neo.why).toContain('ann@dimagi.com')
    expect(by.oolong.why).toContain('rotation campaign')
    expect(by['alafia-test'].why).toBe('Could not grant access')
    expect(by.budgy.granted.map((t) => t.target)).toEqual(['7'])
    expect(grantPending.mock.calls.map((c) => c[0])).toEqual(['alafia-test', 'budgy'])
  })

  it('stops when the unlock is refused, naming every vault not tried', async () => {
    grantPending.mockImplementation(async (_s: string, u: () => Promise<unknown>) => { await u(); return state([]) })
    const out = await grantEveryPending([vault('budgy', [machine('1')]), vault('rivet', [machine('2')])].map(planOf),
      async () => { throw new Error('The passkey prompt was dismissed.') })
    expect(out.map((r) => r.vault.name)).toEqual(['budgy', 'rivet'])
    expect(out[1].why).toMatch(/Not tried/)
    expect(grantPending).toHaveBeenCalledTimes(1)
  })
})
