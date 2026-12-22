// The machines I approved vouch for their new key (canopy `fleet_vouch.py`), and one touch approves it.
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { FleetCharterOfferOut } from '@/api/runnerFleets'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import { charterRsaMsg } from './charterRsa'
import { vouchedFor, vouchMsg, type VouchedCharter } from './charterVouch'
import { approveFleetNewKey, NOT_PROVEN, type FleetNewKeyDeps } from './fleetNewKey'
import { kid, type RsaJwk } from './registry'
import type { Unlocked } from './userKey'
import { b64u, concat, ecdhZ, generateKeyPair, hkdf, importPrivateScalar, jkt, jwkToPoint, signCharter, verifySignature,
         type PublicJwk } from './zk'

const inputs = JSON.parse(zkRaw).inputs
const pub = ({ kty, n, e }: RsaJwk) => ({ kty, n, e }) as RsaJwk
const RSA = pub(inputs.rsa_device_private_jwk), OTHER = pub(inputs.rsa_user_private_jwk)

/** What a fleet's machine computes, by its own half of the exchange. */
async function mac(z: Uint8Array, fleetPub: PublicJwk, signerPub: PublicJwk, msg: string): Promise<string> {
  const raw = await hkdf(z, concat(jwkToPoint(fleetPub), jwkToPoint(signerPub)), 'canopy-vault/v3/charter-rsa-vouch-key')
  const key = await crypto.subtle.importKey('raw', raw, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'])
  return b64u(new Uint8Array(await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(msg))))
}

async function world(tree_root = 'dimagi', person?: Awaited<ReturnType<typeof generateKeyPair>>) {
  const fleet = await generateKeyPair()
  const p = person ?? await generateKeyPair()
  const me: Unlocked = { userId: '9', privateKey: p.privateKey, publicJwk: p.publicJwk, scalar: p.scalar }
  const f = { tree_root, fleet_id: 'f1', ecdh_jkt: await jkt(fleet.publicJwk), aws_account: '1', role_arn: 'r',
              owner: 'o', issued_at: 'i' }
  const signed = await signCharter(p.scalar, p.publicJwk, f, fleet.publicJwk)
  const rsaKid = await kid(RSA)
  const vouch = async (k: string, over = {}) =>
    mac(await ecdhZ(fleet.privateKey, p.publicJwk), fleet.publicJwk, p.publicJwk, vouchMsg({ ...f, ...signed, ...over }, k))
  const c: VouchedCharter & { id: string } = { ...f, ...signed, id: `c-${tree_root}`, rsa_vouch_kid: rsaKid, rsa_vouch: await vouch(rsaKid) }
  return { fleet, person: p, me, f, c, rsaKid, vouch }
}

describe('vouchedFor', () => {
  it('computes what the canopy CLI computes', async () => {
    // The same fixed values as canopy's tests/test_fleet_vouch.py (private keys 0x1111 and 0x2222).
    const FLEET = { kty: 'EC', crv: 'P-256', x: 'Dcx2SMeKMRjyYShm_oPvGfQDBPYjOZ4SEaEPKz0cBc8', y: 'MOgCdne8uRKUPpn_cRQOqbwkcTvht1wx_0BUckxPnQA' } as PublicJwk
    const SIGNER = { kty: 'EC', crv: 'P-256', x: 'pi8EjzZzWYCcLUbCBJ19e_Jow8BzxHJ1PLGKJKitILE', y: 'ysz4EEtmZ5XH812sncREs8LGGXgZjEmFmVW5mVbaXts' } as PublicJwk
    const scalar = new Uint8Array(32)
    scalar.set([0x22, 0x22], 30)
    const c = { tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: await jkt(FLEET), by_jkt: await jkt(SIGNER), sig: 'S1' }
    expect(vouchMsg(c, 'RK')).toBe(
      `canopy-vault/v3/charter-rsa-vouch|dimagi|f1|${c.ecdh_jkt}|rsa-oaep-4096|RK|${c.by_jkt}|S1`)
    expect(await mac(await ecdhZ(await importPrivateScalar(scalar, SIGNER), FLEET), FLEET, SIGNER, vouchMsg(c, 'RK')))
      .toBe('sF0M4FrSs-FCh6h5rQkPtIp6ONe1XOpk4-jYRso7Xus')
  })

  it('believes the machines whose key I approved, about the key they named', async () => {
    const w = await world()
    expect(await vouchedFor(w.me, w.c, w.fleet.publicJwk, w.rsaKid, RSA)).toBe(true)
  })

  it('believes nothing canopy-web could have changed or made up', async () => {
    const w = await world()
    const other = await world()
    const otherKid = await kid(OTHER)
    const no = async (c: VouchedCharter, fleetPub = w.fleet.publicJwk, k = w.rsaKid, rsa = RSA, me = w.me) =>
      expect(await vouchedFor(me, c, fleetPub, k, rsa)).toBe(false)
    await no({ ...w.c, rsa_vouch: '' })
    await no({ ...w.c, rsa_vouch: 'A'.repeat(43) })
    // Another RSA key under the old proof, or shown under the vouched key's name.
    await no({ ...w.c, rsa_vouch_kid: otherKid }, w.fleet.publicJwk, otherKid, OTHER)
    await no(w.c, w.fleet.publicJwk, w.rsaKid, OTHER)
    // A fleet key I never approved, though it vouches perfectly well for the RSA key.
    const z = await ecdhZ(other.fleet.privateKey, w.person.publicJwk)
    const theirs = await mac(z, other.fleet.publicJwk, w.person.publicJwk, vouchMsg(w.c, w.rsaKid))
    await no({ ...w.c, rsa_vouch: theirs }, other.fleet.publicJwk)
    const ecdh_jkt = other.c.ecdh_jkt
    await no({ ...w.c, ecdh_jkt, rsa_vouch: await mac(z, other.fleet.publicJwk, w.person.publicJwk,
      vouchMsg({ ...w.c, ecdh_jkt }, w.rsaKid)) }, other.fleet.publicJwk)
    // My approval of another organisation, or someone else's approval.
    await no({ ...w.c, tree_root: 'x', rsa_vouch: await w.vouch(w.rsaKid, { tree_root: 'x' }) })
    await no(w.c, w.fleet.publicJwk, w.rsaKid, RSA, other.me)
  })
})

describe('approveFleetNewKey', () => {
  const order: string[] = []
  let a: Awaited<ReturnType<typeof world>>, b: Awaited<ReturnType<typeof world>>
  let finish: ReturnType<typeof vi.fn>, write: ReturnType<typeof vi.fn>
  const offer = (w: typeof a, tree: string | null) => ({ tree, tree_root: w.f.tree_root, ecdh_public_jwk: w.fleet.publicJwk,
    rsa_kid: w.rsaKid, rsa_public_jwk: RSA, mine: w.c }) as unknown as FleetCharterOfferOut
  const deps = (offers: FleetCharterOfferOut[]): FleetNewKeyDeps => ({
    keyset: async () => ({ exists: true, prf_input: 'p', seals: [{ alg: 'prf', cred: 'k' }] }) as never,
    offers: async () => offers, vaults: async () => [], unlockByPassphrase: async () => { throw new Error('no') },
    progress: () => {}, begin: async () => { order.push('begin'); return {} },
    touch: (async () => { order.push('touch'); return { credential: { id: 'k' }, cred: 'k' } }) as never,
    unlock: (async () => a.me) as never, finish: finish as never, write: write as never })

  beforeEach(async () => {
    order.length = 0
    a = await world()
    b = await world('partner', a.person)
    finish = vi.fn(async () => { order.push('finish'); return { status: 'done' } })
    write = vi.fn(async () => { order.push('write'); return { skipped: ['s'], failed: [] } })
  })

  it('approves every organisation with one touch, each with my signature over the vouched key', async () => {
    const done = await approveFleetNewKey(7, [a.c.id, b.c.id], '', deps([offer(a, null), offer(b, 't2')]))
    expect(order).toEqual(['begin', 'touch', 'finish', 'write', 'write'])
    const [id, , body] = finish.mock.calls[0] as unknown as
      [number, unknown, { attachment: { signatures: { charter: string; sig: string }[] } }]
    expect(id).toBe(7)
    const sigs = body.attachment.signatures
    expect(sigs.map((s) => s.charter)).toEqual([a.c.id, b.c.id])
    expect(await verifySignature(a.me.publicJwk, sigs[0].sig, charterRsaMsg(a.c, a.rsaKid))).toBe(true)
    expect(await verifySignature(a.me.publicJwk, sigs[1].sig, charterRsaMsg(b.c, b.rsaKid))).toBe(true)
    expect(done.left).toEqual({ skipped: ['s', 's'], failed: [] })
  })

  it('approves nothing at all when one organisation’s proof does not check out', async () => {
    b.c = { ...b.c, rsa_vouch: a.c.rsa_vouch }
    await expect(approveFleetNewKey(7, [a.c.id, b.c.id], '', deps([offer(a, null), offer(b, 't2')]))).rejects.toThrow(NOT_PROVEN)
    expect(finish).not.toHaveBeenCalled()
    expect(write).not.toHaveBeenCalled()
  })

  it('stops when the approval it was asked about is no longer mine', async () => {
    await expect(approveFleetNewKey(7, ['gone'], '', deps([offer(a, null)]))).rejects.toThrow(/changed since this was asked/)
    expect(finish).not.toHaveBeenCalled()
  })

  it('says which vaults are left when they cannot be listed, the approval standing', async () => {
    write.mockRejectedValue(new Error('x'))
    const done = await approveFleetNewKey(7, [a.c.id], '', deps([offer(a, null)]))
    expect(done.left.failed).toEqual(['every vault of dimagi'])
  })
})
