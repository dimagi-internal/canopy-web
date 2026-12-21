/**
 * The algorithm registry, the browser's half: every public-key step a reader meets names
 * its algorithm, and every reader dispatches on that name HERE, never on a hard-coded P-256.
 *
 * The server's twin is `apps/common/crypto_registry.py`; the formats are
 * `docs/vault/zk-v3/zk_v3_reference.py` (the registry envelope, `rsa-oaep-4096` wraps,
 * `zks3` with an alg per recipient entry, endorsement v3) and
 * `docs/vault/chat-v3/chat_v3_reference.py` (`cc3`, `cf3`, `cfb3`), checked by
 * `registry.test.ts` against their vectors. Design: docs/architecture/vault-crypto.md.
 *
 *   KEMs (wrap a key / seal a value to one recipient), an ENVELOPE {alg, <fields>, n, ct}:
 *     rsa-oaep-4096       {alg, kid, wk, n, ct}     WebCrypto RSA-OAEP (SHA-256, 4096 bits)   preferred
 *     ecdh-es             {alg, epk, n, ct}         WebCrypto ECDH P-256 (zk-v1 §3)            hardware-bound keys
 *     ecdh-es+mlkem1024   {alg, epk, kct, n, ct}    @noble/post-quantum (zk-v2 §1)             dormant
 *   signatures: rsa-pss-4096 (WebCrypto RSA-PSS, saltLength 32), es256 (ECDSA P-256, P1363)
 *
 * There is no default: an unknown name is refused. Which alg may be WRITTEN for whom is
 * the server's policy (`CRYPTO_POLICY`); a reader reads whatever is stored. The writers
 * here (`sealEnvelope`) exist for the tests' round trips: no product path writes RSA yet.
 *
 * RSA-OAEP is randomized and WebCrypto cannot fix its seed, so the vectors are checked
 * from the DECRYPT side: the fixed private key opens the stored wk to the vector's secret,
 * the KEK and the plaintext.
 */

import {
  b64u,
  concat,
  ecdhZ,
  gcmDecrypt,
  gcmEncrypt,
  hkdf,
  jkt,
  jwkToPoint,
  openHybridKek,
  openSealedValue as openSealedValueV1V2,
  pointToJwk,
  publicJwk,
  randomBytes,
  sha256,
  unb64u,
  v2Info,
  valueAad,
  verifyEndorsement as verifyEndorsementV1V2,
  verifySignature,
  type Bytes,
} from './zk'

// Literals, not imports from zk.ts: this table is read while modules load.
export const RSA_OAEP_4096 = 'rsa-oaep-4096'
export const ECDH_ES = 'ecdh-es'
export const ECDH_ES_MLKEM1024 = 'ecdh-es+mlkem1024'
export const RSA_PSS_4096 = 'rsa-pss-4096'
export const ES256 = 'es256'

const RSA_BYTES = 512
const SECRET_LEN = 32
const KCT_LEN = 1568
const enc = new TextEncoder()
const dec = new TextDecoder()
const subtle = () => globalThis.crypto.subtle

export type KemAlg = typeof RSA_OAEP_4096 | typeof ECDH_ES | typeof ECDH_ES_MLKEM1024
export type SigAlg = typeof RSA_PSS_4096 | typeof ES256
export interface EcJwk { kty?: 'EC'; crv?: 'P-256'; x?: string; y?: string }
export interface RsaJwk { kty: 'RSA'; n: string; e: string }
export type AnyJwk = EcJwk | RsaJwk

interface KemEntry { keyKty: 'RSA' | 'EC'; fields: readonly string[]; status: 'preferred' | 'restricted' | 'dormant';
                     infoVersion: 'v1' | 'v2' | 'v3' }
export const KEMS: Readonly<Record<KemAlg, KemEntry>> = {
  [RSA_OAEP_4096]: { keyKty: 'RSA', fields: ['kid', 'wk'], status: 'preferred', infoVersion: 'v3' },
  [ECDH_ES]: { keyKty: 'EC', fields: ['epk'], status: 'restricted', infoVersion: 'v1' },
  [ECDH_ES_MLKEM1024]: { keyKty: 'EC', fields: ['epk', 'kct'], status: 'dormant', infoVersion: 'v2' },
}
export const SIGS: Readonly<Record<SigAlg, { keyKty: 'RSA' | 'EC'; sigLen: number }>> = {
  [RSA_PSS_4096]: { keyKty: 'RSA', sigLen: RSA_BYTES },
  [ES256]: { keyKty: 'EC', sigLen: 64 },
}

/** An envelope as stored: `alg`, its fields, `n`, `ct` (plus whatever its container binds). */
export interface Envelope { alg: string; n: string; ct: string; kid?: string; wk?: string; epk?: string; kct?: string }

/** What a reader opens with: its private key and its OWN public key (every KEK's salt is
 *  made from it, never from the envelope). A P-256 key may carry an ML-KEM seed (dormant).
 *  `Unlocked` and `ConversationKey` are P-256 keys of this shape. */
export type OpenKey =
  | { kty?: 'EC'; privateKey: CryptoKey; publicJwk: EcJwk; kemSeed?: Uint8Array;
      /** The same person's RSA key (`Unlocked.rsa`, zk-v3 §4): what opens an rsa-oaep-4096
       *  envelope made to them. */
      rsa?: { privateKey: CryptoKey; publicJwk: RsaJwk } }
  | { kty: 'RSA'; privateKey: CryptoKey; publicJwk: RsaJwk }

/** The key of `key` that opens an `alg` envelope: a person's RSA key for rsa-oaep-4096 when
 *  they hold one beside their P-256 key, else `key` itself. */
function keyForAlg(alg: string, key: OpenKey): OpenKey {
  if (alg !== RSA_OAEP_4096 || isRsaJwk(key.publicJwk)) return key
  const rsa = (key as { rsa?: { privateKey: CryptoKey; publicJwk: RsaJwk } }).rsa
  return rsa ? { kty: 'RSA', privateKey: rsa.privateKey, publicJwk: rsa.publicJwk } : key
}

export function kem(alg: unknown): KemEntry {
  if (typeof alg !== 'string' || !Object.prototype.hasOwnProperty.call(KEMS, alg)) {
    throw new Error(`unknown key-encapsulation alg ${JSON.stringify(alg)}`)
  }
  return KEMS[alg as KemAlg]
}

export const isRsaJwk = (jwk: unknown): jwk is RsaJwk =>
  typeof jwk === 'object' && jwk !== null && (jwk as { kty?: unknown }).kty === 'RSA'

/** The KEM a recipient key receives: an RSA key rsa-oaep-4096, a P-256 key ecdh-es. */
export const kemForKey = (jwk: AnyJwk): KemAlg => (isRsaJwk(jwk) ? RSA_OAEP_4096 : ECDH_ES)

/** Can an `alg` envelope be opened with (or made to) this key at all? */
export const keyTakes = (alg: string, jwk: AnyJwk): boolean =>
  Object.prototype.hasOwnProperty.call(KEMS, alg) && KEMS[alg as KemAlg].keyKty === (isRsaJwk(jwk) ? 'RSA' : 'EC')

// ---- keys ---------------------------------------------------------------------------------

/** An RSA public JWK this registry accepts: 4096 bits, e = 65537 (zk-v3 §0). */
export function checkRsaJwk(jwk: RsaJwk): RsaJwk {
  const n = unb64u(jwk.n)
  if (jwk.kty !== 'RSA' || n.length !== RSA_BYTES || n[0] < 0x80) throw new Error('an RSA key here is 4096 bits')
  if (jwk.e !== 'AQAB') throw new Error('an RSA key here has e = 65537')
  return { kty: 'RSA', n: jwk.n, e: jwk.e }
}

/** RFC 7638 thumbprint of an EC or RSA public JWK (an EC key's is zk-v1's jkt). */
export async function kid(jwk: AnyJwk): Promise<string> {
  if (!isRsaJwk(jwk)) return jkt(jwk)
  const { e, n } = checkRsaJwk(jwk)
  return b64u(await sha256(enc.encode(JSON.stringify({ e, kty: 'RSA', n }))))
}

const OAEP = { name: 'RSA-OAEP', hash: 'SHA-256' } as const
const PSS = { name: 'RSA-PSS', hash: 'SHA-256' } as const

/** A person's (or a test's) RSA private key for OPENING: PKCS#8 bytes or a private JWK. */
export async function importRsaOaepPrivate(key: Uint8Array | JsonWebKey): Promise<CryptoKey> {
  return key instanceof Uint8Array
    ? subtle().importKey('pkcs8', key as Bytes, OAEP, false, ['decrypt'])
    : subtle().importKey('jwk', { ...key, alg: 'RSA-OAEP-256', key_ops: ['decrypt'] }, OAEP, false, ['decrypt'])
}

/** The same RSA key for SIGNING (RSA-PSS): one person key serves both (zk-v3 §0). */
export async function importRsaPssPrivate(key: Uint8Array | JsonWebKey): Promise<CryptoKey> {
  return key instanceof Uint8Array
    ? subtle().importKey('pkcs8', key as Bytes, PSS, false, ['sign'])
    : subtle().importKey('jwk', { ...key, alg: 'PS256', key_ops: ['sign'] }, PSS, false, ['sign'])
}

async function rsaPublic(jwk: RsaJwk, alg: typeof OAEP | typeof PSS, use: KeyUsage): Promise<CryptoKey> {
  const { n, e } = checkRsaJwk(jwk)
  return subtle().importKey('jwk', { kty: 'RSA', n, e, alg: alg === OAEP ? 'RSA-OAEP-256' : 'PS256', ext: true },
    alg, false, [use])
}

// ---- info strings -------------------------------------------------------------------------

/** zk-v3 §2: the info every v3 container (zks3, cc3, cf3, cfb3) uses, for every alg. */
export function v3Info(v1Info: string, alg: string): string {
  for (const [v1, v3] of [['canopy-vault/v1/', 'canopy-vault/v3/'], ['canopy-chat/v1/', 'canopy-chat/v3/']]) {
    if (v1Info.startsWith(v1)) return `${v3}${v1Info.slice(v1.length)}|${alg}`
  }
  throw new Error(`not a v1 info string: ${v1Info}`)
}

/** A bare key wrap's info, decided by its alg: ecdh-es keeps v1's, the dormant hybrid
 *  zk-v2's, every alg added since v3's. */
export function bareInfo(alg: string, v1Info: string): string {
  const version = kem(alg).infoVersion
  if (version === 'v1') return v1Info
  if (version === 'v2') return v2Info(v1Info)
  return v3Info(v1Info, alg)
}

// ---- the envelope -------------------------------------------------------------------------

/** KEK = HKDF-SHA256(s, salt = SHA-256(wk) || kid_raw, info) (zk-v3 §1). */
export async function rsaKek(secret: Uint8Array, wk: Uint8Array, ownKid: string, info: string): Promise<Bytes> {
  if (secret.length !== SECRET_LEN || wk.length !== RSA_BYTES) throw new Error('s is 32 bytes and wk 512')
  const kidRaw = unb64u(ownKid)
  if (kidRaw.length !== 32) throw new Error('a kid is a SHA-256 thumbprint')
  return hkdf(secret, concat(await sha256(wk), kidRaw), info)
}

const NOT_YOUR_KEY_TYPE = 'This was sealed to a kind of key this browser does not hold for you.'

/** The KEK of an envelope sealed to `key`, by the envelope's own alg. */
export async function envelopeKek(env: Envelope, info: string, opener: OpenKey): Promise<Bytes> {
  const entry = kem(env.alg)
  const key = keyForAlg(env.alg, opener)
  if (!keyTakes(env.alg, key.publicJwk)) throw new Error(NOT_YOUR_KEY_TYPE)
  for (const f of entry.fields) if (typeof (env as unknown as Record<string, unknown>)[f] !== 'string') {
    throw new Error(`an ${env.alg} envelope has ${entry.fields.join(', ')}`)
  }
  if (env.alg === RSA_OAEP_4096) {
    const own = await kid(key.publicJwk as RsaJwk)
    if (env.kid !== own) throw new Error('This was sealed to another RSA key of yours.')
    const wk = unb64u(env.wk!)
    if (wk.length !== RSA_BYTES) throw new Error('wk must be 512 bytes')
    const secret = new Uint8Array(await subtle().decrypt(OAEP, key.privateKey, wk))
    try {
      return await rsaKek(secret, wk, own, info)
    } finally {
      secret.fill(0)
    }
  }
  const epk = unb64u(env.epk!)
  if (epk.length !== 65 || epk[0] !== 4) throw new Error('epk must be an uncompressed P-256 point')
  const ec = key as Extract<OpenKey, { publicJwk: EcJwk }>
  if (env.alg === ECDH_ES_MLKEM1024) {
    const kct = unb64u(env.kct!)
    if (kct.length !== KCT_LEN) throw new Error('kct must be 1568 bytes')
    return openHybridKek(ec.privateKey, ec.publicJwk, ec.kemSeed, epk, kct, info)
  }
  return hkdf(await ecdhZ(ec.privateKey, pointToJwk(epk)), concat(epk, jwkToPoint(ec.publicJwk)), info)
}

/** Open a registry envelope (`ct` under its KEK, `aad`). Throws on a wrong key, binding or tampering. */
export async function openEnvelope(env: Envelope, info: string, aad: Uint8Array, key: OpenKey): Promise<Bytes> {
  return gcmDecrypt(await envelopeKek(env, info, key), unb64u(env.n), unb64u(env.ct), aad)
}

/** Open a bare key wrap (a vault key to a device or member, a conversation key to a person),
 *  given the v1 info its format names: the wrap's alg decides the info actually used. */
export async function unwrapKey(wrap: Envelope, key: OpenKey, v1Info: string): Promise<Bytes> {
  const info = bareInfo(wrap.alg, v1Info)
  return openEnvelope(wrap, info, enc.encode(info), key)
}

/** `plaintext` in an `alg` envelope to `recipient`. Randomized (WebCrypto's OAEP and ECDH);
 *  for the tests' round trips — no product path writes RSA yet. */
export async function sealEnvelope(alg: KemAlg, plaintext: Uint8Array, recipient: AnyJwk, info: string,
                                   aad: Uint8Array, opts: { nonce?: Uint8Array } = {}): Promise<Envelope> {
  const nonce = opts.nonce ?? randomBytes(12)
  if (!keyTakes(alg, recipient)) throw new Error(`an ${alg} envelope cannot be made to this key`)
  if (alg === RSA_OAEP_4096) {
    const rsa = recipient as RsaJwk
    const secret = randomBytes(SECRET_LEN)
    const wk = new Uint8Array(await subtle().encrypt(OAEP, await rsaPublic(rsa, OAEP, 'encrypt'), secret))
    const k = await kid(rsa)
    const kek = await rsaKek(secret, wk, k, info)
    secret.fill(0)
    return { alg, kid: k, wk: b64u(wk), n: b64u(nonce), ct: b64u(await gcmEncrypt(kek, nonce, plaintext, aad)) }
  }
  if (alg === ECDH_ES) {
    const pair = (await subtle().generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits'])) as CryptoKeyPair
    const epk = jwkToPoint(publicJwk(await subtle().exportKey('jwk', pair.publicKey)))
    const q = recipient as EcJwk
    const kek = await hkdf(await ecdhZ(pair.privateKey, q), concat(epk, jwkToPoint(q)), info)
    return { alg, epk: b64u(epk), n: b64u(nonce), ct: b64u(await gcmEncrypt(kek, nonce, plaintext, aad)) }
  }
  throw new Error(`${alg} is dormant: nothing writes it`)
}

/** The envelope part of a container's body (zks3 entry, cc3 / cf3 body, cfb3 header). */
export function envelopeOf(body: Record<string, unknown>, ct?: string): Envelope {
  const entry = kem(body.alg)
  const out: Record<string, unknown> = { alg: body.alg, n: body.n, ct: ct ?? body.ct }
  for (const f of entry.fields) out[f] = body[f]
  return out as unknown as Envelope
}

// ---- zks3 (zk-v3 §6) ----------------------------------------------------------------------

export const SEALED_V3_PREFIX = 'zks3:'

export const sealInfoV3 = (agentId: string, name: string, kv: number, kind: string, target: string, alg: string) =>
  v3Info(`canopy-vault/v1/seal-value|${agentId}|${name}|${kv}|${kind}:${target}`, alg)

/** Open the entry of a sealed value made to (kind, target): `zks3` through the registry by
 *  the entry's own alg, `zks1` / `zks2` as zk-v1 / zk-v2 define them. */
export async function openSealedValue(stored: string, agentId: string, name: string, kind: string, target: string,
                                      key: OpenKey): Promise<string> {
  if (!stored.startsWith(SEALED_V3_PREFIX)) {
    if (isRsaJwk(key.publicJwk)) throw new Error(NOT_YOUR_KEY_TYPE)
    // zks1 / zks2 are P-256 only: a person's RSA key, if any, plays no part.
    const ec = key as Extract<OpenKey, { publicJwk: EcJwk }>
    return openSealedValueV1V2(stored, agentId, name, kind, target, ec.privateKey,
      { publicJwk: ec.publicJwk, kemSeed: ec.kemSeed })
  }
  const body = JSON.parse(dec.decode(unb64u(stored.slice(SEALED_V3_PREFIX.length)))) as
    { v: number; kv: number; r: (Record<string, unknown> & { kind: string; target: string; alg: string })[] }
  if (body.v !== 3) throw new Error('unsupported zks3 value')
  const entry = body.r.find((e) => e.kind === kind && String(e.target) === target)
  if (!entry) throw new Error(`${name} was sealed before you could read it — only those it was sealed to can open it.`)
  const plain = await openEnvelope(envelopeOf(entry), sealInfoV3(agentId, name, body.kv, kind, target, entry.alg),
    valueAad(agentId, name, body.kv), key)
  return dec.decode(plain)
}

// ---- signatures and endorsement v3 (zk-v3 §7) ---------------------------------------------

/** Is `sig` (b64u) `pub`'s `sigAlg` signature over `message`? Never throws. */
export async function verify(sigAlg: string, pub: AnyJwk, sig: string, message: string): Promise<boolean> {
  try {
    if (!Object.prototype.hasOwnProperty.call(SIGS, sigAlg)) return false
    const entry = SIGS[sigAlg as SigAlg]
    if (entry.keyKty !== (isRsaJwk(pub) ? 'RSA' : 'EC')) return false
    const raw = unb64u(sig)
    if (raw.length !== entry.sigLen) return false
    if (sigAlg === ES256) return verifySignature(pub as EcJwk, sig, message)
    const key = await rsaPublic(pub as RsaJwk, PSS, 'verify')
    return await subtle().verify({ name: 'RSA-PSS', saltLength: 32 }, key, raw, enc.encode(message))
  } catch {
    return false
  }
}

/** Sign with an RSA-PSS key (a person's RSA key imported by `importRsaPssPrivate`). */
export async function signRsaPss(key: CryptoKey, message: string): Promise<string> {
  return b64u(new Uint8Array(await subtle().sign({ name: 'RSA-PSS', saltLength: 32 }, key, enc.encode(message))))
}

export const endorseMsgV3 = (agentId: string, kind: string, target: string, keyAlg: string, keyKid: string,
                             sigAlg: string) =>
  `canopy-vault/v3/endorse|${agentId}|${kind}|${target}|${keyAlg}|${keyKid}|${sigAlg}`

export interface EndorsementV3 { v: 3; kind: string; target: string; key_alg: string; key_kid: string; by?: string;
                                 by_kid: string; sig_alg: string; sig: string }

/** Is `e` a valid endorsement by `endorserPub` for this agent? `v: 3` through the registry
 *  under its own `sig_alg`; anything else as zk-v1 §7 / zk-v2 §7 (`zk.verifyEndorsement`).
 *  Never throws. */
export async function verifyEndorsement(e: Record<string, unknown>, agentId: string,
                                        endorserPub: AnyJwk): Promise<boolean> {
  try {
    if (e.v !== 3) {
      if (isRsaJwk(endorserPub)) return false
      return await verifyEndorsementV1V2(e as Parameters<typeof verifyEndorsementV1V2>[0], agentId, endorserPub)
    }
    const v3 = e as unknown as EndorsementV3
    if (!Object.prototype.hasOwnProperty.call(KEMS, v3.key_alg)) return false
    if (v3.by_kid !== (await kid(endorserPub))) return false
    return await verify(v3.sig_alg, endorserPub, v3.sig,
      endorseMsgV3(agentId, v3.kind, v3.target, v3.key_alg, v3.key_kid, v3.sig_alg))
  } catch {
    return false
  }
}
