// A fleet charter: signed with my vault key over the statement canopy-web and every keeper
// rebuild; never signed for a key other than the one on the page; and the keepers' record
// (signed, v2) carried to a new vault key with me in it.
import { describe, expect, it, vi } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import type { ZkStateOut } from '@/api/vault'
import { carryRecord } from './agentKeyOps'
import { charterRsaMsg, signCharterRsa } from './charterRsa'
import { kid, type RsaJwk } from './registry'
import { type RecordBody, type SignedRecord, myCharters, recordMsg, verifyRecord, writeRecord } from './record'
import { charterMsg, decryptValue, generateKeyPair, jkt, randomBytes, signCharter, verifySignature } from './zk'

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

const RSA = (({ kty, n, e }) => ({ kty, n, e }))(JSON.parse(zkRaw).inputs.rsa_device_private_jwk) as RsaJwk

describe('signCharterRsa', () => {
  it('signs the statement canopy-web and the CLI build, and only for the key it is named', async () => {
    const c = { tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: 'EC', sig: 'S1' }
    // The same literal is pinned in tests/test_fleet_charters.py and in canopy's CLI tests.
    expect(charterRsaMsg(c, 'RK')).toBe('canopy-vault/v3/charter|dimagi|f1|EC|rsa-oaep-4096|RK|es256|S1')
    const me = await generateKeyPair()
    const { sig } = await signCharterRsa(me.scalar, me.publicJwk, c, await kid(RSA), RSA)
    expect(await verifySignature(me.publicJwk, sig, charterRsaMsg(c, await kid(RSA)))).toBe(true)
    await expect(signCharterRsa(me.scalar, me.publicJwk, c, 'another', RSA)).rejects.toThrow()
  })
})

describe('the signed record', () => {
  const unlocked = async (userId: string) => {
    const k = await generateKeyPair()
    return { userId, publicJwk: k.publicJwk, privateKey: k.privateKey, scalar: k.scalar }
  }
  const putter = () => vi.fn<(b: { kv: number; expected_version: number; value: string }) => Promise<object>>(async () => ({}))

  it('hashes the body to the same bytes canopy\'s keeper does', async () => {
    const body = { binding: '42', seq: 3, charters: [{ sig: 's', by: '7', scope: 'tree' }],
                   people: { 7: { jkt: 'abc', email: 'jé@x.org', role: 'admin', jwk: { kty: 'EC', crv: 'P-256', x: 'X', y: 'Y' } } } }
    // orchestrator.vault_record.record_msg('42', 3, body), in Python.
    expect(await recordMsg('42', 3, body as unknown as RecordBody))
      .toBe('canopy-vault/v1/record|42|3|Nlim-qkgZMpyvwUTLoSwoXa_42tYWjaRLFwmJEp6O8M')
  })

  it('carries to a new key the people who still hold a copy, its charters and revocations, signed by me', async () => {
    const oldVk = randomBytes(32)
    const vk = randomBytes(32)
    const me = await unlocked('9')
    const c = { tree_root: 't', fleet_id: 'f', ecdh_jkt: 'k', aws_account: '', role_arn: '', owner: '', issued_at: 'i',
                scope: 'tree', by: '9', by_email: '', by_jkt: await jkt(me.publicJwk), by_public_jwk: me.publicJwk, sig: 'c1' }
    const first = putter()
    const s1 = { agent: 'a', agent_id: '42', kv: 1, wraps: [], pending: [], pins: { value: '', kv: 0, version: 0 } } as unknown as ZkStateOut
    expect(await writeRecord(s1, oldVk, me, (b, rev) => {
      b.people['7'] = { jkt: 'jj', email: '', role: 'member' }
      b.people['8'] = { jkt: 'gone', email: '', role: 'member' }
      b.charters.push(c, { ...c, sig: 'c2', ecdh_jkt: 'k2' })
      rev.push('c2')
    }, first, async () => s1)).toBe(true)
    const old = first.mock.calls[0][0].value
    const before = { ...s1, pins: { value: old, kv: 1, version: 1 } } as unknown as ZkStateOut
    const after = { ...before, kv: 2 } as unknown as ZkStateOut
    const put = putter()
    expect(await carryRecord(before, oldVk, vk, me, put, async () => after, new Set(['7']))).toBe(true)
    const body = put.mock.calls[0][0]
    expect([body.kv, body.expected_version]).toEqual([2, 1])
    const rec = JSON.parse(await decryptValue(vk, '42', '~keeper-pins', 2, body.value)) as SignedRecord
    expect(await verifyRecord(rec, '42')).toBe(true)
    expect(Object.keys(rec.body.people).sort()).toEqual(['7', '9'])      // 8 was left out of the new key
    expect(rec.body.people['9'].role).toBe('admin')
    expect(rec.body.charters.map((x) => x.sig)).toEqual(['c1'])          // c2 was revoked
    expect(rec.revoked).toEqual(['c2'])
  })

  it('will not sign a record that does not name me as an owner or admin', async () => {
    const vk = randomBytes(32)
    const admin = await unlocked('7')
    const other = await unlocked('8')
    const s1 = { agent: 'a', agent_id: '42', kv: 1, wraps: [], pending: [], pins: { value: '', kv: 0, version: 0 } } as unknown as ZkStateOut
    const put = putter()
    expect(await writeRecord(s1, vk, admin, () => {}, put, async () => s1)).toBe(true)
    const s2 = { ...s1, pins: { value: put.mock.calls[0][0].value, kv: 1, version: 1 } } as unknown as ZkStateOut
    const put2 = putter()
    expect(await writeRecord(s2, vk, other, () => {}, put2, async () => s2)).toBe(false)
    expect(put2).not.toHaveBeenCalled()
  })

  it('takes into a new vault only my own approvals my key really signed', async () => {
    const me = await unlocked('9')
    const f = { tree_root: 't', fleet_id: 'f', ecdh_jkt: 'k', aws_account: '1', role_arn: 'r', owner: 'o', issued_at: 'i' }
    const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, { ...f, ecdh_jkt: await jkt(me.publicJwk) }, me.publicJwk)
    const mine = { ...f, ecdh_jkt: await jkt(me.publicJwk), scope: 'tree', by: '9', by_email: '', by_jkt, sig }
    const got = await myCharters(me, [mine, { ...mine, role_arn: 'swapped' }, { ...mine, by: '7' }])
    expect(got.map((c) => c.sig)).toEqual([sig])
  })

  it('keeps the RSA key my approval names only when my key signed for it on this very approval', async () => {
    const me = await unlocked('9')
    const ecdh_jkt = await jkt(me.publicJwk)
    const f = { tree_root: 't', fleet_id: 'f', ecdh_jkt, aws_account: '1', role_arn: 'r', owner: 'o', issued_at: 'i' }
    const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, f, me.publicJwk)
    const rsaKid = await kid(RSA)
    const rsa = await signCharterRsa(me.scalar, me.publicJwk, { ...f, sig }, rsaKid, RSA)
    const mine = { ...f, scope: 'tree', by: '9', by_email: '', by_jkt, sig, rsa_kid: rsaKid, rsa_sig: rsa.sig }
    const rows = [mine, { ...mine, rsa_kid: 'swapped' }, { ...mine, rsa_kid: '', rsa_sig: '' }]
    expect((await myCharters(me, rows)).map((c) => [c.sig, c.rsa_kid, c.rsa_sig]))
      .toEqual([[sig, rsaKid, rsa.sig], [sig, undefined, undefined], [sig, undefined, undefined]])
  })
})
