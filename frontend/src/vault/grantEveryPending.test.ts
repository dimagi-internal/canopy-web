import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { MyVaultGrantOut, ZkStateOut, ZkTargetOut } from '@/api/vault'

const grantPending = vi.fn()
const grantWorkspaceVaultPending = vi.fn()
vi.mock('./agentVault', async (orig) => ({ ...(await orig<typeof import('./agentVault')>()), grantPending: (...a: unknown[]) => grantPending(...a) }))
vi.mock('./workspaceVault', () => ({ grantWorkspaceVaultPending: (...a: unknown[]) => grantWorkspaceVaultPending(...a) }))
const stepUp = vi.hoisted(() => ({ held: 0, holdStepUpPrompts: vi.fn(), requestStepUp: vi.fn() }))
vi.mock('@/auth/stepUp', async (orig) => ({
  ...(await orig<typeof import('@/auth/stepUp')>()),
  holdStepUpPrompts: () => { stepUp.held++; return () => { stepUp.held-- } },
  requestStepUp: (...a: unknown[]) => stepUp.requestStepUp(...a),
}))
const passkeys = vi.hoisted(() => ({ getStepUpStatus: vi.fn<typeof PasskeysApi.getStepUpStatus>() }))
vi.mock(import('@/api/passkeys'), () => passkeys)

import { ApiError } from '@/api/problem'
import { freshStepUp, grantEveryPending, planOf } from './grantEveryPending'
import type * as PasskeysApi from '@/api/passkeys'
import { partial } from '@/testing/partial'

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
    stepUp.requestStepUp.mockReset()
    stepUp.held = 0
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
    expect(by['alafia-test'].failed).toBe(true)
    expect(by.neo.failed).toBe(false)
    expect(by.budgy.granted.map((t) => t.target)).toEqual(['7'])
    expect(grantPending.mock.calls.map((c) => c[0])).toEqual(['alafia-test', 'budgy'])
  })

  it('stops before any vault when the unlock is refused, naming every vault not tried', async () => {
    const out = await grantEveryPending([vault('budgy', [machine('1')]), vault('rivet', [machine('2')])].map(planOf),
      async () => { throw new Error('The passkey prompt was dismissed.') })
    expect(out.map((r) => [r.vault.name, r.failed])).toEqual([['budgy', true], ['rivet', true]])
    expect(out[1].why).toMatch(/Not tried/)
    expect(grantPending).not.toHaveBeenCalled()
  })

  it('never blocks on one vault: one that does not answer is failed in time and the rest go on', async () => {
    // A grant that never settles (the run that stopped at neo): before, every vault after it waited forever.
    grantPending.mockImplementation(async (slug: string) => (slug === 'neo' ? new Promise(() => {}) : state([])))
    const started: string[] = []
    const seen: string[] = []
    const plans = ['labsdata-nozdr', 'neo', 'oolong', 'rivet'].map((n) => planOf(vault(n, [machine(n)])))
    const out = await grantEveryPending(plans, async () => ({}) as never, {
      timeoutMs: 1500,
      onStart: (v, i, total) => started.push(`${v.name} ${i + 1}/${total}`),
      onResult: (r) => seen.push(r.vault.name),
    })
    expect(started).toEqual(['labsdata-nozdr 1/4', 'neo 2/4', 'oolong 3/4', 'rivet 4/4'])
    expect(seen).toEqual(['labsdata-nozdr', 'neo', 'oolong', 'rivet'])
    const by = Object.fromEntries(out.map((r) => [r.vault.name, r]))
    expect(by.neo.failed).toBe(true)
    expect(by.neo.why).toMatch(/No answer within/)
    expect([by.oolong, by.rivet].map((r) => [r.failed, r.granted.length])).toEqual([[false, 1], [false, 1]])
  })

  it('asks for the step-up once, up front, and holds every prompt while the vaults are granted', async () => {
    const order: string[] = []
    const heldDuring: number[] = []
    grantPending.mockImplementation(async (slug: string) => {
      order.push(slug)
      heldDuring.push(stepUp.held)
      if (slug === 'rivet') throw new ApiError(403, 'Passkey confirmation required', { error: 'step_up_required' })
      return state([])
    })
    const out = await grantEveryPending([vault('budgy', [machine('1')]), vault('rivet', [machine('2')])].map(planOf),
      async () => { order.push('unlock'); return {} as never },
      { stepUp: async () => { order.push('step-up') } })
    expect(order).toEqual(['unlock', 'step-up', 'budgy', 'rivet'])
    expect(heldDuring).toEqual([1, 1])
    expect(stepUp.held).toBe(0)
    expect(out[1].failed).toBe(true)
    expect(out[1].why).toMatch(/passkey confirmation ran out/)
  })

  it('pins each vault\'s grant to its own workspace', async () => {
    grantPending.mockResolvedValue(state([]))
    grantWorkspaceVaultPending.mockResolvedValue(state([]))
    await grantEveryPending([vault('oolong', [machine('1')], { workspace: 'operations' }),
      vault('Shared', [machine('2')], { kind: 'workspace', agent: null, workspace: 'sureadhere' })].map(planOf),
    async () => ({}) as never)
    expect(grantPending.mock.calls[0][3]).toBe('operations')
    expect(grantWorkspaceVaultPending.mock.calls[0][3]).toBe('sureadhere')
  })
})

describe('freshStepUp', () => {
  beforeEach(() => stepUp.requestStepUp.mockReset())

  it('asks only when no step-up with enough time left is in force', async () => {
    passkeys.getStepUpStatus.mockResolvedValueOnce(partial({ active: true, until: new Date(Date.now() + 290_000).toISOString(),
                                                     has_passkey: true }))
    await freshStepUp()
    expect(stepUp.requestStepUp).not.toHaveBeenCalled()
    passkeys.getStepUpStatus.mockResolvedValueOnce(partial({ active: true, until: new Date(Date.now() + 30_000).toISOString(),
                                                     has_passkey: true }))
    await freshStepUp()
    expect(stepUp.requestStepUp).toHaveBeenCalledTimes(1)
  })
})
