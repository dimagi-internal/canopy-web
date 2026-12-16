/**
 * A person's keyset, v3 (zk-v3 §4, docs/vault/zk-v3/zk_v3_reference.py; design:
 * docs/architecture/vault-crypto.md § A person's keys): the RSA-4096 key beside the P-256 one.
 *
 * - The RSA key is made here, once (WebCrypto RSA-OAEP 4096, exported as PKCS#8). The same
 *   PKCS#8 is imported as RSA-PSS to sign: one key for both (zk-v3 §0).
 * - The P-256 key BINDS it (es256 over `rsaBindingMsg`): a writer that trusts the person's
 *   P-256 key trusts the RSA key through it, and a stolen session cannot add or swap one.
 * - A v3 SEAL is a v1 seal's object plus `v: 3`: the same KEK, the v3 aad, and the scalar
 *   followed by the PKCS#8 as plaintext. Opening a seal yields its KEK too, so it is re-sealed
 *   as v3 with no new touch, passphrase or code.
 * - The STASH keeps the RSA key reachable from seals still v1, under a key the scalar derives.
 *   Transitional: canopy-web drops it once every seal is v3.
 *
 * Nothing here talks to the server; `userKey.ts` decides when to register and upgrade.
 */
import {
  b64u,
  sealUserKey,
  sealUserKey2skd,
  sealUserKeyRecovery,
  gcmDecrypt,
  gcmEncrypt,
  hkdf,
  jkt,
  passphraseInfo,
  PBKDF2_ITERATIONS,
  randomBytes,
  signWithScalar,
  twoSecretKek,
  unb64u,
  userKeyInfo,
  userRecoveryInfo,
  type AnySeal,
  type Bytes,
  type PassphraseSeal,
  type PersonRecoverySeal,
  type UserKeySeal,
} from './zk'
import { RSA_OAEP_4096, importRsaOaepPrivate, importRsaPssPrivate, kid, verify, type RsaJwk } from './registry'

const enc = new TextEncoder()
const subtle = () => globalThis.crypto.subtle

/** The person's RSA key, as an unlock opened it (or as it was just made). Never sent anywhere. */
export interface RsaKey {
  publicJwk: RsaJwk
  kid: string
  pkcs8: Bytes
  /** Imported for RSA-OAEP decrypt: what opens an rsa-oaep-4096 wrap or entry. */
  privateKey: CryptoKey
}

export async function rsaKeyFrom(pkcs8: Uint8Array, publicJwk: RsaJwk): Promise<RsaKey> {
  const der = new Uint8Array(pkcs8) as Bytes
  return { publicJwk: { kty: 'RSA', n: publicJwk.n, e: publicJwk.e }, kid: await kid(publicJwk), pkcs8: der,
           privateKey: await importRsaOaepPrivate(der) }
}

/** The RSA key a PKCS#8 holds, its public half read from the key itself (never from the server). */
export async function rsaKeyFromPkcs8(pkcs8: Uint8Array): Promise<RsaKey> {
  const der = new Uint8Array(pkcs8) as Bytes
  const k = await subtle().importKey('pkcs8', der, { name: 'RSA-OAEP', hash: 'SHA-256' }, true, ['decrypt'])
  const jwk = await subtle().exportKey('jwk', k)
  return rsaKeyFrom(der, { kty: 'RSA', n: jwk.n!, e: jwk.e! })
}

/** The same key for signing (RSA-PSS, salt 32): imported when a flow signs, not at every unlock. */
export const rsaSigningKey = (k: RsaKey): Promise<CryptoKey> => importRsaPssPrivate(k.pkcs8)

/** A new RSA-4096 key. One to ten seconds in a browser: callers run it in the background. */
export async function generateRsaKey(): Promise<RsaKey> {
  const pair = (await subtle().generateKey(
    { name: 'RSA-OAEP', modulusLength: 4096, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' },
    true, ['encrypt', 'decrypt'])) as CryptoKeyPair
  const pkcs8 = new Uint8Array(await subtle().exportKey('pkcs8', pair.privateKey)) as Bytes
  const jwk = await subtle().exportKey('jwk', pair.publicKey)
  return rsaKeyFrom(pkcs8, { kty: 'RSA', n: jwk.n!, e: jwk.e! })
}

// ---- the binding ---------------------------------------------------------------------------

export const rsaBindingMsg = (userId: string, ecJkt: string, rsaKid: string) =>
  `canopy-vault/v3/rsa-key|${userId}|${ecJkt}|${RSA_OAEP_4096}|${rsaKid}`

export interface RsaBinding { sig_alg: 'es256'; by_kid: string; sig: string }

export async function bindRsaKey(scalar: Uint8Array, ecPub: { x?: string; y?: string }, userId: string,
                                 rsaKid: string): Promise<RsaBinding> {
  const ecJkt = await jkt(ecPub)
  return { sig_alg: 'es256', by_kid: ecJkt, sig: await signWithScalar(scalar, ecPub, rsaBindingMsg(userId, ecJkt, rsaKid)) }
}

/** Does `binding` say this P-256 key made `rsaJwk` this person's? Never throws. */
export async function verifyRsaBinding(userId: string, ecPub: { x?: string; y?: string }, rsaJwk: unknown,
                                       binding: unknown): Promise<boolean> {
  try {
    const b = binding as Partial<RsaBinding> | null
    if (!b || b.sig_alg !== 'es256' || typeof b.sig !== 'string') return false
    const ecJkt = await jkt(ecPub)
    if (b.by_kid !== ecJkt) return false
    return await verify('es256', ecPub, b.sig, rsaBindingMsg(userId, ecJkt, await kid(rsaJwk as RsaJwk)))
  } catch {
    return false
  }
}

// ---- seals ----------------------------------------------------------------------------------

/** zk-v1's info of a seal with "canopy-vault/v1/" replaced by "canopy-vault/v3/": a v3 seal's aad. */
export function keysetV3Aad(v1Info: string): Uint8Array {
  const v1 = 'canopy-vault/v1/'
  if (!v1Info.startsWith(v1)) throw new Error(`not a v1 info string: ${v1Info}`)
  return enc.encode(`canopy-vault/v3/${v1Info.slice(v1.length)}`)
}

/** What opening a seal gives: the scalar, the RSA PKCS#8 when the seal is v3, and the KEK and
 *  info it was opened with — what `resealV3` re-seals it with, asking nothing again. */
export interface OpenedSeal {
  scalar: Bytes
  pkcs8?: Bytes
  seal: AnySeal
  kek: Bytes
  info: string
}

export const sealVersion = (seal: { v?: unknown }): 1 | 3 => (seal.v === 3 ? 3 : 1)

export async function openWithKek(seal: AnySeal, kek: Bytes, info: string): Promise<OpenedSeal> {
  const v3 = sealVersion(seal) === 3
  const plain = await gcmDecrypt(kek, unb64u(seal.n), unb64u(seal.ct), v3 ? keysetV3Aad(info) : enc.encode(info))
  if (!v3) return { scalar: plain, seal, kek, info }
  return { scalar: plain.slice(0, 32) as Bytes, pkcs8: plain.slice(32) as Bytes, seal, kek, info }
}

/** A passkey seal's KEK (zk-v1 §4): HKDF(PRF output, s, info). An empty PRF output opens only the
 *  seals the old 1Password-extension misread made (`openEmptyPrfSeal`). */
export async function prfSealKek(seal: UserKeySeal, userId: string, prfOut: Uint8Array): Promise<{ kek: Bytes; info: string }> {
  const info = userKeyInfo(userId, seal.cred)
  return { kek: await hkdf(prfOut, unb64u(seal.s), info), info }
}

export async function passphraseSealKek(seal: PassphraseSeal, userId: string, passphrase: string,
                                        secretKey: Uint8Array): Promise<{ kek: Bytes; info: string }> {
  return { kek: await twoSecretKek(passphrase, secretKey, unb64u(seal.s), userId), info: passphraseInfo(userId) }
}

export async function recoverySealKek(seal: PersonRecoverySeal, userId: string, r: Uint8Array): Promise<{ kek: Bytes; info: string }> {
  const info = userRecoveryInfo(userId)
  return { kek: await hkdf(r, unb64u(seal.s), info), info }
}

/** `o.seal` again, as v3, carrying `pkcs8`: the same KEK and salt, a fresh nonce. */
export async function resealV3(o: OpenedSeal, pkcs8: Uint8Array): Promise<AnySeal> {
  return sealV3(o.seal, o.kek, o.info, o.scalar, pkcs8)
}

/** The v3 form of a (v1) seal object, under `kek`. `base`'s `n` / `ct` are replaced. */
export async function sealV3(base: AnySeal, kek: Uint8Array, info: string, scalar: Uint8Array, pkcs8: Uint8Array,
                             opts: { nonce?: Uint8Array } = {}): Promise<AnySeal> {
  if (scalar.length !== 32) throw new Error('a P-256 scalar is 32 bytes')
  const nonce = opts.nonce ?? randomBytes(12)
  const plain = new Uint8Array(32 + pkcs8.length)
  plain.set(scalar, 0)
  plain.set(pkcs8, 32)
  const ct = await gcmEncrypt(kek, nonce, plain, keysetV3Aad(info))
  plain.fill(0)
  return { ...base, v: 3, n: b64u(nonce), ct: b64u(ct) } as AnySeal
}

// ---- the stash --------------------------------------------------------------------------------

export interface RsaStash { alg: 'scalar-hkdf'; n: string; ct: string }

export const rsaStashInfo = (userId: string, rsaKid: string) => `canopy-vault/v3/rsa-stash|${userId}|${rsaKid}`

export async function makeRsaStash(scalar: Uint8Array, pkcs8: Uint8Array, userId: string, rsaKid: string,
                                   opts: { nonce?: Uint8Array } = {}): Promise<RsaStash> {
  const info = rsaStashInfo(userId, rsaKid)
  const nonce = opts.nonce ?? randomBytes(12)
  const ct = await gcmEncrypt(await hkdf(scalar, new Uint8Array(0), info), nonce, pkcs8, enc.encode(info))
  return { alg: 'scalar-hkdf', n: b64u(nonce), ct: b64u(ct) }
}

export async function openRsaStash(stash: RsaStash, scalar: Uint8Array, userId: string, rsaKid: string): Promise<Bytes> {
  const info = rsaStashInfo(userId, rsaKid)
  return gcmDecrypt(await hkdf(scalar, new Uint8Array(0), info), unb64u(stash.n), unb64u(stash.ct), enc.encode(info))
}

// ---- new seals ----------------------------------------------------------------------------------
//
// A seal made for a keyset that has an RSA key carries it (v3); without one it is v1, as before.
// canopy-web refuses a new v1 seal once the stash is gone (`zk._settle_rsa`).

export async function newPrfSeal(scalar: Uint8Array, userId: string, cred: string, prf: Uint8Array,
                                 pkcs8?: Uint8Array): Promise<UserKeySeal> {
  if (!pkcs8) return sealUserKey(scalar, userId, cred, prf)
  if (prf.length !== 32) throw new Error(`A passkey's PRF output must be 32 bytes, got ${prf.length}`)
  const base: UserKeySeal = { alg: 'prf', cred, s: b64u(randomBytes(16)), n: '', ct: '' }
  const { kek, info } = await prfSealKek(base, userId, prf)
  return (await sealV3(base, kek, info, scalar, pkcs8)) as UserKeySeal
}

export async function newPassphraseSeal(scalar: Uint8Array, userId: string, passphrase: string, secretKey: Uint8Array,
                                        pkcs8?: Uint8Array): Promise<PassphraseSeal> {
  if (!pkcs8) return sealUserKey2skd(scalar, userId, passphrase, secretKey)
  const base: PassphraseSeal = { alg: '2skd', kdf: 'pbkdf2-sha256', i: PBKDF2_ITERATIONS, s: b64u(randomBytes(16)), n: '', ct: '' }
  const { kek, info } = await passphraseSealKek(base, userId, passphrase, secretKey)
  return (await sealV3(base, kek, info, scalar, pkcs8)) as PassphraseSeal
}

export async function newRecoverySeal(scalar: Uint8Array, userId: string, r: Uint8Array,
                                      pkcs8?: Uint8Array): Promise<PersonRecoverySeal> {
  if (!pkcs8) return sealUserKeyRecovery(scalar, userId, r)
  const base: PersonRecoverySeal = { alg: 'recovery', s: b64u(randomBytes(16)), n: '', ct: '' }
  const { kek, info } = await recoverySealKek(base, userId, r)
  return (await sealV3(base, kek, info, scalar, pkcs8)) as PersonRecoverySeal
}
