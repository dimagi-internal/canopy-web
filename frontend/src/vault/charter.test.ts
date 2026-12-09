// A fleet charter: signed with my vault key over the statement canopy-web and every keeper
// rebuild; never signed for a key other than the one on the page; and the keepers' record
// carried to a new vault key with me in it.
import { describe, expect, it, vi } from 'vitest'
import type { ZkStateOut } from '@/api/vault'
import { carryRecord } from './agentKeyOps'
import { charterMsg, decryptValue, encryptValue, generateKeyPair, jkt, randomBytes, signCharter, verifySignature } from './zk'

describe('signCharter', () => {
  it('signs the statement every keeper rebuilds, with my key', async () => {
    const me = await generateKeyPair()
    const fleet = await generateKeyPair()
    const f = { tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: await jkt(fleet.publicJwk), aws_account: '1',
                role_arn: 'arn:aws:iam::1:role/r', owner: 'o@x', issued_at: '2026-12-09T12:00:00Z' }
    expect(charterMsg(f)).toBe(`canopy-vault/v1/charter|dimagi|f1|${f.ecdh_jkt}|1|arn:aws:iam::1:role/r|o@x|scope=tree|2026-12-09T12:00:00Z`)
    const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, f, fleet.publicJwk)
    expect(by_jkt).toBe(await jkt(me.publicJwk))
    expect(await verifySignature(me.publicJwk, sig, charterMsg(f))).toBe(true)
  })

  it('refuses to sign for a key that is not the one shown', async () => {
    const me = await generateKeyPair()
    const f = { tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: 'not-it', aws_account: '', role_arn: '', owner: '',
                issued_at: 'x' }
    await expect(signCharter(me.scalar, me.publicJwk, f, (await generateKeyPair()).publicJwk)).rejects.toThrow()
  })
})

describe('carryRecord', () => {
  it('moves who the record trusted and still holds a copy to the new key, and adds me', async () => {
    const oldVk = randomBytes(32)
    const vk = randomBytes(32)
    const me = await generateKeyPair()
    const old = await encryptValue(oldVk, '42', '~keeper-pins', 1,
      JSON.stringify({ v: 1, people: { 7: { jkt: 'jj' }, 8: { jkt: 'removed' } } }))
    const before = { agent: 'a', agent_id: '42', kv: 1, wraps: [], pending: [],
                     pins: { value: old, kv: 1, version: 3 } } as unknown as ZkStateOut
    const after = { ...before, kv: 2, pins: { value: old, kv: 1, version: 3 } } as unknown as ZkStateOut
    const put = vi.fn<(b: { kv: number; expected_version: number; value: string }) => Promise<object>>(async () => ({}))
    const ok = await carryRecord(before, oldVk, vk,
      { userId: '9', publicJwk: me.publicJwk, privateKey: me.privateKey, scalar: me.scalar }, put, async () => after,
      new Set(['7']))
    expect(ok).toBe(true)
    const body = put.mock.calls[0][0]
    expect([body.kv, body.expected_version]).toEqual([2, 3])
    const people = JSON.parse(await decryptValue(vk, '42', '~keeper-pins', 2, body.value)).people
    expect(people['7']).toEqual({ jkt: 'jj' })
    expect(people['8']).toBeUndefined()   // left out of the new key: not carried
    expect(people['9'].jkt).toBe(await jkt(me.publicJwk))
  })
})
