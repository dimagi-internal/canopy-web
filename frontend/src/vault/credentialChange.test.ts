// @vitest-environment jsdom
//
// Approving an agent's request to change its own vault: ONE passkey touch approves, opens the
// approver's vault key, and the approval carries each value opened from its seal and written
// under the agent's vault key (`zk1`). Real keys; the passkey and the network are the only fakes.
import { describe, expect, it, vi } from 'vitest'
import type { CredentialChangeSealedOut, VaultKeysetOut, ZkStateOut } from '@/api/vault'
import type { Unlocked } from './userKey'
import { decryptValue, generateKeyPair, memberInfo, randomBytes, sealValue, wrapEcdhEs } from './zk'
import { approveCredentialChange, CredentialChangeError, type CredentialChangeDeps } from './credentialChange'

const AGENT = '42'

async function world(opts: { wrapped?: boolean; sealedToMe?: boolean; sealedKv?: number; prf?: boolean } = {}) {
  const me = await generateKeyPair()
  const other = await generateKeyPair()
  const unlocked = { userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar } as Unlocked
  const vk = randomBytes(32)
  const wraps = opts.wrapped === false ? [] : [{
    kind: 'member', target: '7', kv: 3, current: true,
    wrap: await wrapEcdhEs(vk, me.publicJwk, memberInfo(AGENT, 3, '7')),
  }]
  const state = { agent_id: AGENT, kv: 3, wraps, pending: [] } as unknown as ZkStateOut
  const to = opts.sealedToMe === false ? { kind: 'member' as const, target: '8', publicJwk: other.publicJwk }
    : { kind: 'member' as const, target: '7', publicJwk: me.publicJwk }
  const sealed = { id: 5, agent: 'ace', kv: opts.sealedKv ?? 3, values: {
    NEW_KEY: await sealValue('sk-live-1', AGENT, 'NEW_KEY', opts.sealedKv ?? 3, [to]),
    PIN: await sealValue('2.65.0', AGENT, 'PIN', opts.sealedKv ?? 3, [to]),
  } } as CredentialChangeSealedOut
  const ks = { exists: true, user_id: '7', public_jwk: me.publicJwk, prf_input: 'cHJm',
               seals: opts.prf === false ? [{ alg: '2skd' }] : [{ alg: 'prf', cred: 'cred-1' }] } as unknown as VaultKeysetOut
  const order: string[] = []
  const deps: CredentialChangeDeps = {
    keyset: async () => ks,
    state: async () => state,
    sealed: async () => sealed,
    unlockByPassphrase: async () => { order.push('passphrase'); return unlocked },
    begin: vi.fn(async () => { order.push('begin'); return { challenge: 'c' } }),
    touch: vi.fn(async () => {
      order.push('touch')
      return { cred: 'cred-1', prf: new Uint8Array(32), credential: { id: 'cred-1' } }
    }),
    unlock: vi.fn(async () => { order.push('unlock'); return opts.prf === false ? null : unlocked }),
    finish: vi.fn<NonNullable<CredentialChangeDeps['finish']>>(async () => {
      order.push('finish'); return { id: 9, status: 'done' } as never
    }),
  }
  return { deps, order, vk }
}

type Sent = [number, Record<string, unknown>, { comment: string; attachment: { kv: number; values: { name: string; value_zk: string }[] } }]

describe('approving an agent\'s credential change', () => {
  it('is one passkey touch, and the approval carries each value under the vault key', async () => {
    const w = await world()
    const card = await approveCredentialChange(9, 'ok', w.deps)
    expect(card.status).toBe('done')
    expect(w.order).toEqual(['begin', 'touch', 'unlock', 'finish'])
    expect(vi.mocked(w.deps.touch!).mock.calls[0][2]).toEqual({ allow: ['cred-1'] })
    const [id, credential, body] = vi.mocked(w.deps.finish!).mock.calls[0] as Sent
    expect([id, credential.id, body.comment, body.attachment.kv]).toEqual([9, 'cred-1', 'ok', 3])
    const got = Object.fromEntries(await Promise.all(body.attachment.values.map(async (v) => {
      expect(v.value_zk.startsWith('zk1:')).toBe(true)
      return [v.name, await decryptValue(w.vk, AGENT, v.name, 3, v.value_zk)]
    })))
    expect(got).toEqual({ NEW_KEY: 'sk-live-1', PIN: '2.65.0' })
    // Nothing in plaintext left the browser.
    expect(JSON.stringify(body)).not.toContain('sk-live-1')
  })

  it('opens a keyset no passkey opens with the passphrase first', async () => {
    const w = await world({ prf: false })
    await approveCredentialChange(9, '', w.deps)
    expect(w.order).toEqual(['passphrase', 'begin', 'touch', 'finish'])
  })

  it.each([
    ['the approver holds no copy of the vault key', { wrapped: false }, /hold no copy/],
    ['a value was not sealed to the approver', { sealedToMe: false }, /not sealed to your vault key/],
    ['the vault key rotated since it was asked', { sealedKv: 2 }, /rotated/],
  ])('approves nothing when %s', async (_why, opts, said) => {
    const w = await world(opts)
    await expect(approveCredentialChange(9, '', w.deps)).rejects.toThrow(CredentialChangeError)
    await expect(approveCredentialChange(9, '', w.deps)).rejects.toThrow(said)
    expect(w.deps.finish).not.toHaveBeenCalled()
  })
})
