// A person's keyset, v3 (zk-v3 §4): the RSA-4096 key beside the P-256 one — its binding, the v3
// seal and the transitional stash — against the NORMATIVE vectors in
// docs/vault/zk-v3/zk_v3_vectors.json, then the browser's writers by round trip; and the trust
// path that decides whom a writer may seal RSA to (docs/design/crypto-agility.md § Who a writer
// seals RSA to).
import { describe, expect, it } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import type { ZkRecipientsOut } from '@/api/vault'
import {
  bindRsaKey,
  generateRsaKey,
  keysetV3Aad,
  makeRsaStash,
  newPassphraseSeal,
  newPrfSeal,
  newRecoverySeal,
  openRsaStash,
  openWithKek,
  passphraseSealKek,
  prfSealKek,
  recoverySealKek,
  resealV3,
  rsaBindingMsg,
  rsaKeyFromPkcs8,
  sealVersion,
  verifyRsaBinding,
  type RsaKey,
} from './keysetV3'
import { assess } from './trust'
import { endorseMsgV3, RSA_PSS_4096, signRsaPss, type RsaJwk } from './registry'
import { b64u, endorse, generateKeyPair, gcmDecrypt, hexToBytes, jkt, randomBytes, sealUserKey, signWithScalar, unb64u, type PublicJwk, type UserKeySeal } from './zk'
import { rsaSigningKey } from './keysetV3'

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const V = JSON.parse(zkRaw) as { inputs: Record<string, any>; outputs: Record<string, any> }
const I = V.inputs, O = V.outputs
const enc = new TextEncoder()
const USER = I.user_id as string
const EC_USER = I.ec_user_pub_jwk as PublicJwk
const EC_SCALAR = hexToBytes(I.ec_user_priv_scalar_hex)
const U_PKCS8 = unb64u(I.rsa_user_pkcs8_b64u)
const U_JWK = { kty: 'RSA', n: I.rsa_user_private_jwk.n, e: I.rsa_user_private_jwk.e } as RsaJwk

describe('zk-v3 §4 vectors', () => {
  it('the binding: the P-256 key signs the RSA key, and only that RSA key for that person', async () => {
    const ecJkt = await jkt(EC_USER)
    expect(rsaBindingMsg(USER, ecJkt, I.rsa_user_kid)).toBe(O.rsa_binding_msg)
    expect(await verifyRsaBinding(USER, EC_USER, U_JWK, O.rsa_binding)).toBe(true)
    const deviceJwk = { kty: 'RSA', n: I.rsa_device_private_jwk.n, e: 'AQAB' } as RsaJwk
    expect(await verifyRsaBinding(USER, EC_USER, deviceJwk, O.rsa_binding)).toBe(false)  // another RSA key
    expect(await verifyRsaBinding('8', EC_USER, U_JWK, O.rsa_binding)).toBe(false)       // another person
    expect(await verifyRsaBinding(USER, (await generateKeyPair()).publicJwk, U_JWK, O.rsa_binding)).toBe(false)
    // Made here, it verifies the same way.
    const mine = await bindRsaKey(EC_SCALAR, EC_USER, USER, I.rsa_user_kid)
    expect(mine.by_kid).toBe(ecJkt)
    expect(await verifyRsaBinding(USER, EC_USER, U_JWK, mine)).toBe(true)
  })

  it('a v3 seal opens under the v1 seal\'s KEK to the scalar and the PKCS#8, with the v3 aad only', async () => {
    const kek = hexToBytes(O.keyset_v1_seal_kek_hex)
    const prf = hexToBytes(I.keyset_prf_output_hex)
    const seal = O.keyset_v3_seal as UserKeySeal
    const derived = await prfSealKek(seal, USER, prf)
    expect(Array.from(derived.kek)).toEqual(Array.from(kek))
    expect(new TextDecoder().decode(keysetV3Aad(derived.info))).toBe(O.keyset_v3_aad)
    const o = await openWithKek(seal, derived.kek, derived.info)
    expect(Array.from(o.scalar)).toEqual(Array.from(EC_SCALAR))
    expect(b64u(o.pkcs8!)).toBe(I.rsa_user_pkcs8_b64u)
    await expect(gcmDecrypt(kek, unb64u(seal.n), unb64u(seal.ct), enc.encode(derived.info))).rejects.toThrow()
    // The v1 seal it was made from still opens, to the scalar alone.
    const v1 = await openWithKek(O.keyset_v1_seal, derived.kek, derived.info)
    expect(Array.from(v1.scalar)).toEqual(Array.from(EC_SCALAR))
    expect(v1.pkcs8).toBeUndefined()
  })

  it('the stash opens with the scalar, for that person and that RSA key only', async () => {
    expect(b64u(await openRsaStash(O.rsa_stash, EC_SCALAR, USER, I.rsa_user_kid))).toBe(I.rsa_user_pkcs8_b64u)
    await expect(openRsaStash(O.rsa_stash, EC_SCALAR, '8', I.rsa_user_kid)).rejects.toThrow()
    await expect(openRsaStash(O.rsa_stash, EC_SCALAR, USER, I.rsa_device_kid)).rejects.toThrow()
    const made = await makeRsaStash(EC_SCALAR, U_PKCS8, USER, I.rsa_user_kid)
    expect(b64u(await openRsaStash(made, EC_SCALAR, USER, I.rsa_user_kid))).toBe(I.rsa_user_pkcs8_b64u)
  })
})

describe('the browser\'s v3 seals', () => {
  it('re-seals an opened v1 seal as v3 with the KEK its opening derived: no new touch', async () => {
    const prf = randomBytes(32)
    const v1 = await sealUserKey(EC_SCALAR, USER, 'cred-1', prf)
    const { kek, info } = await prfSealKek(v1, USER, prf)
    const opened = await openWithKek(v1, kek, info)
    const v3 = await resealV3(opened, U_PKCS8)
    expect(sealVersion(v3)).toBe(3)
    expect(v3.s).toBe(v1.s)
    const again = await openWithKek(v3, (await prfSealKek(v3 as UserKeySeal, USER, prf)).kek, info)
    expect(b64u(again.pkcs8!)).toBe(I.rsa_user_pkcs8_b64u)
  })

  it('makes every kind of new seal carry the RSA key, and a v1 one without it', async () => {
    const prf = randomBytes(32), sk = randomBytes(16), r = randomBytes(32)
    const p = await newPrfSeal(EC_SCALAR, USER, 'cred-2', prf, U_PKCS8)
    const q = await newPassphraseSeal(EC_SCALAR, USER, 'orchid lantern 42 vapor', sk, U_PKCS8)
    const c = await newRecoverySeal(EC_SCALAR, USER, r, U_PKCS8)
    for (const [seal, k] of [[p, await prfSealKek(p, USER, prf)],
                             [q, await passphraseSealKek(q, USER, 'orchid lantern 42 vapor', sk)],
                             [c, await recoverySealKek(c, USER, r)]] as const) {
      expect(sealVersion(seal)).toBe(3)
      const o = await openWithKek(seal, k.kek, k.info)
      expect(Array.from(o.scalar)).toEqual(Array.from(EC_SCALAR))
      expect(b64u(o.pkcs8!)).toBe(I.rsa_user_pkcs8_b64u)
    }
    expect(sealVersion(await newPrfSeal(EC_SCALAR, USER, 'cred-3', prf))).toBe(1)
  })

  it('reads an RSA key\'s public half from its PKCS#8, never from the server', async () => {
    const k = await rsaKeyFromPkcs8(U_PKCS8)
    expect(k.kid).toBe(I.rsa_user_kid)
    expect(k.publicJwk).toEqual(U_JWK)
  })

  it('makes an RSA-4096 key whose PKCS#8 names the same key', async () => {
    const k = await generateRsaKey()
    expect(unb64u(k.publicJwk.n).length).toBe(512)
    expect(k.publicJwk.e).toBe('AQAB')
    expect((await rsaKeyFromPkcs8(k.pkcs8)).kid).toBe(k.kid)
  }, 60_000)
})

// ---- the trust path: whom a writer seals RSA to ----------------------------------------------------

const AGENT = '42'

async function person(userId: string) {
  const k = await generateKeyPair()
  return { userId, ...k, jkt: await jkt(k.publicJwk) }
}

type Person = Awaited<ReturnType<typeof person>>

const DEVICE_RSA = { kty: 'RSA', n: I.rsa_device_private_jwk.n, e: 'AQAB' } as RsaJwk

async function machine() {
  const k = await generateKeyPair()
  return { publicJwk: k.publicJwk, jkt: await jkt(k.publicJwk) }
}

async function es256V3(by: Person, kind: string, target: string, keyKid: string, sigAlg = 'es256') {
  const sig = await signWithScalar(by.scalar, by.publicJwk, endorseMsgV3(AGENT, kind, target, 'rsa-oaep-4096', keyKid, sigAlg))
  return { kind, target, key_jkt: keyKid, by: by.userId, by_email: `${by.userId}@x`, by_jkt: by.jkt,
           by_public_jwk: by.publicJwk, sig, v: 3, key_alg: 'rsa-oaep-4096', sig_alg: sigAlg }
}

async function v1(by: Person, kind: 'device' | 'member', target: string, pub: PublicJwk) {
  const e = await endorse(by.scalar, by.publicJwk, AGENT, kind, target, pub)
  return { ...e, by: by.userId, by_email: `${by.userId}@x`, by_public_jwk: by.publicJwk }
}

function data(recipients: unknown[], endorsements: unknown[]): ZkRecipientsOut {
  return { agent: 'eva', agent_id: AGENT, kv: 1, recipients, endorsements, declared: [], stored: [] } as unknown as ZkRecipientsOut
}

describe('assess — RSA keys', () => {
  it('seals RSA to a machine only once a trusted person endorsed its RSA key (v3)', async () => {
    const jj = await person('7')
    const box = await machine()
    const rec = { kind: 'device', target: box.jkt, label: 'box', public_jwk: box.publicJwk, key_jkt: box.jkt,
                  rsa_public_jwk: DEVICE_RSA, rsa_kid: I.rsa_device_kid }
    const self = { userId: '7', publicJwk: jj.publicJwk }
    const only = await assess(data([rec], [await v1(jj, 'device', box.jkt, box.publicJwk)]), { self })
    expect(only.sealTo[0].rsa).toBeUndefined()  // its P-256 key is trusted, its RSA key not yet
    const both = await assess(data([rec], [await v1(jj, 'device', box.jkt, box.publicJwk),
                                            await es256V3(jj, 'device', I.rsa_device_kid, I.rsa_device_kid)]), { self })
    expect(both.sealTo[0].rsa?.kid).toBe(I.rsa_device_kid)
    // A server that swaps in another RSA key under the endorsed kid gets nothing.
    const swapped = { ...rec, rsa_public_jwk: U_JWK }
    const bad = await assess(data([swapped], [await v1(jj, 'device', box.jkt, box.publicJwk),
                                              await es256V3(jj, 'device', I.rsa_device_kid, I.rsa_device_kid)]), { self })
    expect(bad.sealTo[0].rsa).toBeUndefined()
    // A stranger's endorsement v3 is not enough.
    const stranger = await person('9')
    const theirs = await assess(data([rec], [await v1(jj, 'device', box.jkt, box.publicJwk),
                                             await es256V3(stranger, 'device', I.rsa_device_kid, I.rsa_device_kid)]), { self })
    expect(theirs.sealTo[0].rsa).toBeUndefined()
  })

  it('follows an rsa-pss-4096 endorsement to the endorser\'s P-256 key through their binding', async () => {
    const jj = await person('7')
    const box = await machine()
    const rec = { kind: 'device', target: box.jkt, label: 'box', public_jwk: box.publicJwk, key_jkt: box.jkt,
                  rsa_public_jwk: DEVICE_RSA, rsa_kid: I.rsa_device_kid }
    const mine: RsaKey = await rsaKeyFromPkcs8(U_PKCS8)
    const binding = await bindRsaKey(jj.scalar, jj.publicJwk, '7', mine.kid)
    const sig = await signRsaPss(await rsaSigningKey(mine),
      endorseMsgV3(AGENT, 'device', I.rsa_device_kid, 'rsa-oaep-4096', I.rsa_device_kid, RSA_PSS_4096))
    const pss = { kind: 'device', target: I.rsa_device_kid, key_jkt: I.rsa_device_kid, by: '7', by_email: '7@x',
                  by_jkt: mine.kid, by_public_jwk: mine.publicJwk, by_ec_public_jwk: jj.publicJwk,
                  by_rsa_binding: binding, sig, v: 3, key_alg: 'rsa-oaep-4096', sig_alg: RSA_PSS_4096 }
    const self = { userId: '7', publicJwk: jj.publicJwk }
    const ok = await assess(data([rec], [await v1(jj, 'device', box.jkt, box.publicJwk), pss]), { self })
    expect(ok.sealTo[0].rsa?.kid).toBe(I.rsa_device_kid)
    const unbound = { ...pss, by_rsa_binding: { ...binding, sig: binding.sig.replace(/^./, (c) => (c === 'A' ? 'B' : 'A')) } }
    const no = await assess(data([rec], [await v1(jj, 'device', box.jkt, box.publicJwk), unbound]), { self })
    expect(no.sealTo[0].rsa).toBeUndefined()
  }, 30_000)

  it('trusts a person\'s RSA key through their own binding, once their P-256 key is trusted', async () => {
    const [jj, ana] = [await person('7'), await person('8')]
    const anaRsa = await rsaKeyFromPkcs8(U_PKCS8)
    const binding = await bindRsaKey(ana.scalar, ana.publicJwk, '8', anaRsa.kid)
    const rec = { kind: 'member', target: '8', label: 'ana', public_jwk: ana.publicJwk, key_jkt: ana.jkt,
                  rsa_public_jwk: anaRsa.publicJwk, rsa_kid: anaRsa.kid, rsa_binding: binding }
    const self = { userId: '7', publicJwk: jj.publicJwk }
    const a = await assess(data([rec], [await v1(jj, 'member', '8', ana.publicJwk)]), { self })
    expect(a.sealTo[0].rsa?.kid).toBe(anaRsa.kid)
    // A binding by someone else's key, or none, leaves the RSA key out.
    const forged = await bindRsaKey(jj.scalar, jj.publicJwk, '8', anaRsa.kid)
    const b = await assess(data([{ ...rec, rsa_binding: forged }], [await v1(jj, 'member', '8', ana.publicJwk)]), { self })
    expect(b.sealTo[0].rsa).toBeUndefined()
    // And not before the person's P-256 key itself is trusted.
    const c = await assess(data([rec], []), { self })
    expect(c.sealTo).toEqual([])
  })
})

describe('an unlocked person opens RSA envelopes with the RSA key beside their P-256 key', () => {
  it('the vectors\' RSA member wrap opens through the EC key\'s `rsa`, and not without it', async () => {
    const { unwrapKey } = await import('./registry')
    const ec = await generateKeyPair()
    const rsa = await rsaKeyFromPkcs8(U_PKCS8)
    const me = { privateKey: ec.privateKey, publicJwk: ec.publicJwk, rsa }
    const v1Info = `canopy-vault/v1/wrap-member|${I.agent_id}|${I.kv}|${USER}`
    const vk = await unwrapKey(O.member_wrap, me, v1Info)
    expect(zkHex(vk)).toBe(I.vk_hex)
    await expect(unwrapKey(O.member_wrap, { privateKey: ec.privateKey, publicJwk: ec.publicJwk }, v1Info)).rejects.toThrow()
  })
})

function zkHex(b: Uint8Array): string {
  return Array.from(b).map((x) => x.toString(16).padStart(2, '0')).join('')
}
