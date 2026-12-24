// The signed record after an admin replaced their vault key: their old key, still named in
// the record, counts as them only through a succession their old key signed.
import { describe, expect, it, vi } from 'vitest'
import type { ZkStateOut } from '@/api/vault'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const { getKeyset } = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>() }))
vi.mock(import('@/api/vault'), async (orig) => ({ ...(await orig()), getKeyset }))

const { writeRecord } = await import('./record')
const zk = await import('./zk')

const unlocked = async (userId: string) => {
  const k = await zk.generateKeyPair()
  return { userId, publicJwk: k.publicJwk, privateKey: k.privateKey, scalar: k.scalar }
}
const putter = () => vi.fn<(b: { kv: number; expected_version: number; value: string }) => Promise<object>>(async () => ({}))

describe('writeRecord after a key succession', () => {
  it('lets an admin sign with the key their recorded one vouched for, and only that', async () => {
    const vk = zk.randomBytes(32)
    const old = await unlocked('7')
    const s1 = { agent: 'a', agent_id: '42', kv: 1, wraps: [], pending: [], pins: { value: '', kv: 0, version: 0 } } as unknown as ZkStateOut
    const first = putter()
    expect(await writeRecord(s1, vk, old, () => {}, first, async () => s1)).toBe(true)
    const s2 = { ...s1, pins: { value: first.mock.calls[0][0].value, kv: 1, version: 1 } } as unknown as ZkStateOut

    const next = await unlocked('7')
    const succession = await zk.signSuccession(old, next.publicJwk)
    const link = { user_id: '7', old_jkt: await zk.jkt(old.publicJwk), new_jkt: await zk.jkt(next.publicJwk),
                   old_jwk: old.publicJwk, ...succession }
    getKeyset.mockResolvedValue(partial({ successions: [link] }))
    const put = putter()
    expect(await writeRecord(s2, vk, next, () => {}, put, async () => s2)).toBe(true)
    const rec = JSON.parse(await zk.decryptValue(vk, '42', '~keeper-pins', 1, put.mock.calls[0][0].value))
    expect(rec.body.people['7'].jkt).toBe(await zk.jkt(next.publicJwk))

    // A new key with no succession from the recorded one is not an admin of the record.
    getKeyset.mockResolvedValue(partial({ successions: [{ ...link, sig: succession.sig.replace(/^./, (c) => (c === 'A' ? 'B' : 'A')) }] }))
    const put2 = putter()
    expect(await writeRecord(s2, vk, next, () => {}, put2, async () => s2)).toBe(false)
    expect(put2).not.toHaveBeenCalled()
  })
})

describe('writeRecord over an unsigned record', () => {
  it('signs a sequence above the stored version, so keepers that saw an earlier signed one accept it', async () => {
    const vk = zk.randomBytes(32)
    const me = await unlocked('7')
    // A signed record a keeper accepted at some sequence was later replaced by an unsigned one:
    // its own numbering is gone, but the stored version kept counting every write.
    const unsigned = await zk.encryptValue(vk, '42', '~keeper-pins', 1,
      JSON.stringify({ v: 1, people: { '9': { jkt: 'abc', email: 'x@example.com' } } }))
    const s = { agent: 'a', agent_id: '42', kv: 1, wraps: [], pending: [],
                pins: { value: unsigned, kv: 1, version: 43 } } as unknown as ZkStateOut
    const put = putter()
    expect(await writeRecord(s, vk, me, () => {}, put, async () => s)).toBe(true)
    const rec = JSON.parse(await zk.decryptValue(vk, '42', '~keeper-pins', 1, put.mock.calls[0][0].value))
    expect(rec.v).toBe(2)
    expect(rec.body.seq).toBe(44)
    expect(rec.body.people['9'].role).toBe('member')
  })
})
