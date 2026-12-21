/**
 * Canopy Vault zero-knowledge v1 — the browser's half.
 *
 * The NORMATIVE definition of every byte is `docs/vault/zk-v1/zk_v1_reference.py`;
 * `zk.test.ts` reproduces every output of `zk_v1_vectors.json` byte for byte.
 * WebCrypto only: ECDH P-256 (deriveBits → the 32-byte x-coordinate Z),
 * HKDF-SHA256 (L = 32), AES-256-GCM (12-byte nonce, 16-byte tag appended).
 * Encoding: base64url without padding. Points: X9.62 uncompressed (65 bytes).
 *
 * The randomness every operation needs (ephemeral keys, nonces, salts) is drawn
 * here; `opts` exists ONLY so the vector test can pin it — production callers
 * never pass it.
 *
 * Nothing in this file talks to the server, and no secret it produces may be
 * sent to one: canopy-web stores only what these functions call ciphertext,
 * wraps and seals.
 *
 * zk-v2 (hybrid post-quantum, `docs/vault/zk-v2/zk_v2_reference.py`, vectors in
 * `zk_v2_vectors.json`, checked by `zk.v2.test.ts`): a wrap with `alg`
 * "ecdh-es+mlkem1024", `zks2:` values and endorsement v2 are READ here. ML-KEM-1024
 * is @noble/post-quantum (pinned exactly; WebCrypto has none). The writers below are
 * for the vectors: nothing in the product writes v2 yet.
 *
 * The primitives here are zk-v1's and zk-v2's. A product READER does not call them by
 * alg: it opens every wrap, sealed value and endorsement through the algorithm registry
 * (./registry.ts, docs/architecture/vault-crypto.md), which dispatches on the stored `alg` —
 * "rsa-oaep-4096" (zk-v3), "ecdh-es" (here), the dormant hybrid (here) — and reads `zks3`.
 */

import { ml_kem1024 } from '@noble/post-quantum/ml-kem.js'

export const ZK_PREFIX = 'zk1:'
const enc = new TextEncoder()
const dec = new TextDecoder()
const subtle = () => globalThis.crypto.subtle

export type Bytes = Uint8Array<ArrayBuffer>
export interface EcdhWrap { alg: 'ecdh-es'; epk: string; n: string; ct: string }
/** zk-v2 §3: P-256 ECDH and ML-KEM-1024, the KEK from both. */
export interface HybridWrap { alg: 'ecdh-es+mlkem1024'; epk: string; kct: string; n: string; ct: string }
/** Any wrap a reader may be handed: it dispatches on `alg`, with no default. */
export type VaultWrap = EcdhWrap | HybridWrap
export interface RecoveryWrap { alg: 'recovery'; s: string; n: string; ct: string }
export interface UserKeySeal { alg: 'prf'; cred: string; s: string; n: string; ct: string; v?: 3 }
export interface PublicJwk { kty: 'EC'; crv: 'P-256'; x: string; y: string }
/** An injected ephemeral key — the vector test's only. */
export interface Ephemeral { privateKey: CryptoKey; publicJwk: PublicJwk }

// ---- encoding -------------------------------------------------------------------

export function b64u(bytes: Uint8Array): string {
  let bin = ''
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i])
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export function unb64u(value: string): Bytes {
  if (!/^[A-Za-z0-9_-]*$/.test(value)) throw new Error('not base64url')
  const b64 = value.replace(/-/g, '+').replace(/_/g, '/')
  const bin = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4))
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i)
  return out
}

export function hexToBytes(hex: string): Bytes {
  const out = new Uint8Array(hex.length / 2)
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(2 * i, 2 * i + 2), 16)
  return out
}

export function bytesToHex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

export function concat(...parts: Uint8Array[]): Bytes {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0))
  let at = 0
  for (const p of parts) {
    out.set(p, at)
    at += p.length
  }
  return out
}

export function randomBytes(n: number): Bytes {
  return globalThis.crypto.getRandomValues(new Uint8Array(n))
}

// ---- primitives -----------------------------------------------------------------

export async function hkdf(ikm: Uint8Array, salt: Uint8Array, info: string): Promise<Bytes> {
  const key = await subtle().importKey('raw', ikm as Bytes, 'HKDF', false, ['deriveBits'])
  const bits = await subtle().deriveBits(
    { name: 'HKDF', hash: 'SHA-256', salt: salt as Bytes, info: enc.encode(info) }, key, 256)
  return new Uint8Array(bits)
}

async function aesKey(raw: Uint8Array, usage: KeyUsage): Promise<CryptoKey> {
  return subtle().importKey('raw', raw as Bytes, { name: 'AES-GCM' }, false, [usage])
}

export async function gcmEncrypt(key: Uint8Array, nonce: Uint8Array, plaintext: Uint8Array,
                                 aad: Uint8Array): Promise<Bytes> {
  const ct = await subtle().encrypt({ name: 'AES-GCM', iv: nonce as Bytes, additionalData: aad as Bytes },
    await aesKey(key, 'encrypt'), plaintext as Bytes)
  return new Uint8Array(ct)
}

export async function gcmDecrypt(key: Uint8Array, nonce: Uint8Array, ciphertext: Uint8Array,
                                 aad: Uint8Array): Promise<Bytes> {
  const pt = await subtle().decrypt({ name: 'AES-GCM', iv: nonce as Bytes, additionalData: aad as Bytes },
    await aesKey(key, 'decrypt'), ciphertext as Bytes)
  return new Uint8Array(pt)
}

export async function sha256(data: Uint8Array): Promise<Bytes> {
  return new Uint8Array(await subtle().digest('SHA-256', data as Bytes))
}

// ---- P-256 keys -------------------------------------------------------------------

export function jwkToPoint(jwk: { x?: string; y?: string }): Bytes {
  const x = unb64u(jwk.x ?? ''), y = unb64u(jwk.y ?? '')
  if (x.length !== 32 || y.length !== 32) throw new Error('not a P-256 public key')
  return concat(Uint8Array.of(4), x, y)
}

export function pointToJwk(point: Uint8Array): PublicJwk {
  if (point.length !== 65 || point[0] !== 4) throw new Error('not an uncompressed P-256 point')
  return { kty: 'EC', crv: 'P-256', x: b64u(point.slice(1, 33)), y: b64u(point.slice(33)) }
}

export function publicJwk(jwk: { x?: string; y?: string }): PublicJwk {
  return { kty: 'EC', crv: 'P-256', x: jwk.x ?? '', y: jwk.y ?? '' }
}

const ECDH = { name: 'ECDH', namedCurve: 'P-256' } as const

export async function importPublic(jwk: { x?: string; y?: string }): Promise<CryptoKey> {
  return subtle().importKey('jwk', publicJwk(jwk), ECDH, true, [])
}

/** A private key from its 32-byte big-endian scalar `d` and its public half. */
export async function importPrivateScalar(scalar: Uint8Array, pub: { x?: string; y?: string }): Promise<CryptoKey> {
  if (scalar.length !== 32) throw new Error('a P-256 scalar is 32 bytes')
  return subtle().importKey('jwk', { ...publicJwk(pub), d: b64u(scalar) }, ECDH, false, ['deriveBits'])
}

/** The public half that `scalar` really has — computed here, never taken from the
 *  server: a PKCS#8 P-256 key with no public point, which WebCrypto completes where it
 *  can. Chromium refuses one (DataError), so there `claimed` (the public half the key
 *  came with) is PROVEN to be `scalar`'s instead (`provenPublic`); without a claim it throws. */
export async function publicJwkOfScalar(scalar: Uint8Array, claimed?: { x?: string; y?: string }): Promise<PublicJwk> {
  if (scalar.length !== 32) throw new Error('a P-256 scalar is 32 bytes')
  const prefix = hexToBytes('308141020100301306072a8648ce3d020106082a8648ce3d030107042730250201010420')
  const der = new Uint8Array(prefix.length + 32)
  der.set(prefix)
  der.set(scalar, prefix.length)
  let k: CryptoKey
  try {
    k = await subtle().importKey('pkcs8', der, ECDH, true, ['deriveBits'])
  } catch (e) {
    if (!claimed) throw e
    return provenPublic(scalar, claimed)
  } finally {
    der.fill(0)
  }
  return publicJwk(await subtle().exportKey('jwk', k))
}

/** `claimed`, once an ECDH round trip shows it is `scalar`'s public half: a fresh key agrees
 *  with (scalar, claimed) only when claimed = scalar·G. Not left to how a browser checks an
 *  imported pair. */
async function provenPublic(scalar: Uint8Array, claimed: { x?: string; y?: string }): Promise<PublicJwk> {
  const mismatch = () => new Error('This vault key’s public half is not its private half’s.')
  let mine: CryptoKey, theirs: CryptoKey
  try {
    mine = await importPrivateScalar(scalar, claimed)
    theirs = await importPublic(claimed)
  } catch {
    throw mismatch()
  }
  const probe = (await subtle().generateKey(ECDH, false, ['deriveBits'])) as CryptoKeyPair
  const a = new Uint8Array(await subtle().deriveBits({ name: 'ECDH', public: probe.publicKey }, mine, 256))
  const b = new Uint8Array(await subtle().deriveBits({ name: 'ECDH', public: theirs }, probe.privateKey, 256))
  if (a.length !== b.length || a.some((x, i) => x !== b[i])) throw mismatch()
  return publicJwk(claimed)
}

/** A fresh key pair whose scalar can be sealed (the person's keyset). */
export async function generateKeyPair(): Promise<{ privateKey: CryptoKey; publicJwk: PublicJwk; scalar: Bytes }> {
  const pair = (await subtle().generateKey(ECDH, true, ['deriveBits'])) as CryptoKeyPair
  const jwk = await subtle().exportKey('jwk', pair.privateKey)
  const scalar = unb64u(jwk.d ?? '')
  const pub = publicJwk(jwk)
  return { privateKey: await importPrivateScalar(scalar, pub), publicJwk: pub, scalar }
}

export async function ecdhZ(priv: CryptoKey, pub: { x?: string; y?: string }): Promise<Bytes> {
  return new Uint8Array(await subtle().deriveBits({ name: 'ECDH', public: await importPublic(pub) }, priv, 256))
}

/** RFC 7638 thumbprint of an EC public JWK (as canopy-web computes `jkt`). */
export async function jkt(jwk: { x?: string; y?: string }): Promise<string> {
  const j = publicJwk(jwk)
  const canon = `{"crv":"${j.crv}","kty":"${j.kty}","x":"${j.x}","y":"${j.y}"}`
  return b64u(await sha256(enc.encode(canon)))
}

// ---- 2. values ---------------------------------------------------------------------

export function valueAad(agentId: string, name: string, kv: number): Bytes {
  return enc.encode(`canopy-vault/v1/value|${agentId}|${name}|${kv}`)
}

export async function encryptValue(vk: Uint8Array, agentId: string, name: string, kv: number,
                                   plaintext: string, opts: { nonce?: Uint8Array } = {}): Promise<string> {
  const nonce = opts.nonce ?? randomBytes(12)
  const ct = await gcmEncrypt(vk, nonce, enc.encode(plaintext), valueAad(agentId, name, kv))
  return ZK_PREFIX + b64u(concat(nonce, ct))
}

export async function decryptValue(vk: Uint8Array, agentId: string, name: string, kv: number,
                                   stored: string): Promise<string> {
  if (!stored.startsWith(ZK_PREFIX)) throw new Error('not a zk1 value')
  const blob = unb64u(stored.slice(ZK_PREFIX.length))
  return dec.decode(await gcmDecrypt(vk, blob.slice(0, 12), blob.slice(12), valueAad(agentId, name, kv)))
}

// ---- 6. sealed to recipients (zks1) ------------------------------------------------------
//
// What anyone writes before an agent born zero-knowledge has a vault key (kv 0), or a
// secret request's answer from someone with no copy of the key, is sealed straight to
// each recipient's public key. It opens only for the readers of that moment; making the
// key, or a holder re-locking it (`convertLocked`), turns it into an ordinary zk1 value.

export const SEALED_PREFIX = 'zks1:'
export interface SealedEntry { kind: 'device' | 'member'; target: string; epk: PublicJwk; ct: string }
export interface Recipient { kind: 'device' | 'member'; target: string; publicJwk: { x?: string; y?: string } }

export const SEALED_V2_PREFIX = 'zks2:'
/** A value sealed to recipients: `zks1`, (zk-v2 §6) `zks2`, or (zk-v3 §6) `zks3`, which
 *  `registry.openSealedValue` opens. */
export const isSealed = (stored: string) =>
  stored.startsWith(SEALED_PREFIX) || stored.startsWith(SEALED_V2_PREFIX) || stored.startsWith('zks3:')

export const sealInfo = (agentId: string, name: string, kv: number, kind: string, target: string) =>
  `canopy-vault/v1/seal-value|${agentId}|${name}|${kv}|${kind}:${target}`

export async function sealValue(plaintext: string, agentId: string, name: string, kv: number,
                                recipients: Recipient[],
                                opts: { ephemerals?: Ephemeral[]; nonces?: Uint8Array[] } = {}): Promise<string> {
  if (!recipients.length) throw new Error('Nobody can read this agent yet: approve a device or set up your vault key.')
  const r: SealedEntry[] = []
  for (let i = 0; i < recipients.length; i++) {
    const { kind, target, publicJwk: q } = recipients[i]
    let eph = opts.ephemerals?.[i]
    if (!eph) {
      const pair = (await subtle().generateKey(ECDH, true, ['deriveBits'])) as CryptoKeyPair
      eph = { privateKey: pair.privateKey, publicJwk: publicJwk(await subtle().exportKey('jwk', pair.publicKey)) }
    }
    const nonce = opts.nonces?.[i] ?? randomBytes(12)
    const key = await hkdf(await ecdhZ(eph.privateKey, q), new Uint8Array(0), sealInfo(agentId, name, kv, kind, target))
    const ct = await gcmEncrypt(key, nonce, enc.encode(plaintext), valueAad(agentId, name, kv))
    r.push({ kind, target, epk: publicJwk(eph.publicJwk), ct: b64u(concat(nonce, ct)) })
  }
  return SEALED_PREFIX + b64u(enc.encode(JSON.stringify({ kv, r })))
}

/** Open the entry sealed to (kind, target) with that recipient's private key. A `zks2`
 *  value also needs `pq`: the recipient's P-256 public half (bound into the salt) and
 *  ML-KEM seed. */
export async function openSealedValue(stored: string, agentId: string, name: string, kind: string, target: string,
                                      priv: CryptoKey, pq?: PqRecipient): Promise<string> {
  if (stored.startsWith(SEALED_V2_PREFIX)) return openSealedValueV2(stored, agentId, name, kind, target, priv, pq)
  if (!stored.startsWith(SEALED_PREFIX)) throw new Error('not a zks1 value')
  const body = JSON.parse(dec.decode(unb64u(stored.slice(SEALED_PREFIX.length)))) as { kv: number; r: SealedEntry[] }
  const entry = body.r.find((e) => e.kind === kind && String(e.target) === target)
  if (!entry) throw new Error(`${name} was sealed before you could read it — only those it was sealed to can open it.`)
  const key = await hkdf(await ecdhZ(priv, entry.epk), new Uint8Array(0), sealInfo(agentId, name, body.kv, kind, target))
  const blob = unb64u(entry.ct)
  return dec.decode(await gcmDecrypt(key, blob.slice(0, 12), blob.slice(12), valueAad(agentId, name, body.kv)))
}

/** The compare-and-swap digest PUT /values `expect` names: hex SHA-256. */
export async function valueDigest(stored: string): Promise<string> {
  return stored ? bytesToHex(await sha256(enc.encode(stored))) : ''
}

// ---- 7. endorsements --------------------------------------------------------------------
//
// A person's signature, by their own vault key, that a recipient's key may read
// an agent — the publicly checkable twin of a wrap. A writer with no vault key
// seals a zks1 value only to recipients endorsed by a key it already trusts.
// The person key is the §4 ECDH scalar, imported as ECDSA for this one use; the
// fixed prefix keeps every signed message out of any ECDH derivation.

export interface Endorsement { kind: 'device' | 'member'; target: string; key_jkt: string; by_jkt: string; sig: string }

export const endorseMsg = (agentId: string, kind: string, target: string, keyJkt: string) =>
  `canopy-vault/v1/endorse|${agentId}|${kind}|${target}|${keyJkt}`

const ECDSA = { name: 'ECDSA', namedCurve: 'P-256' } as const
const ECDSA_SHA256 = { name: 'ECDSA', hash: 'SHA-256' } as const

/** The person's ECDSA P-256 signature over a message that carries its own fixed
 *  prefix: IEEE P1363 r||s (64 bytes), b64u. */
export async function signWithScalar(scalar: Uint8Array, signerPub: { x?: string; y?: string },
                                     message: string): Promise<string> {
  if (scalar.length !== 32) throw new Error('a P-256 scalar is 32 bytes')
  const key = await subtle().importKey('jwk', { ...publicJwk(signerPub), d: b64u(scalar) }, ECDSA, false, ['sign'])
  return b64u(new Uint8Array(await subtle().sign(ECDSA_SHA256, key, enc.encode(message))))
}

/** Is `sig` (64-byte P1363, b64u) the signature of `message` by `pub`? Never throws. */
export async function verifySignature(pub: { x?: string; y?: string }, sig: string, message: string): Promise<boolean> {
  try {
    const raw = unb64u(sig)
    if (raw.length !== 64) return false
    const key = await subtle().importKey('jwk', publicJwk(pub), ECDSA, false, ['verify'])
    return await subtle().verify(ECDSA_SHA256, key, raw, enc.encode(message))
  } catch {
    return false
  }
}

/** Sign "this key may read this agent" with the person's scalar. */
export async function endorse(scalar: Uint8Array, signerPub: { x?: string; y?: string }, agentId: string,
                              kind: 'device' | 'member', target: string,
                              recipientPub: { x?: string; y?: string }): Promise<Endorsement> {
  const keyJkt = await jkt(recipientPub)
  const sig = await signWithScalar(scalar, signerPub, endorseMsg(agentId, kind, target, keyJkt))
  return { kind, target, key_jkt: keyJkt, by_jkt: await jkt(signerPub), sig }
}

// ---- fleet charters: one approval of a fleet for an organisation's vaults ----
//
// Signed after the person compares the fleet key's fingerprint with the one `fleet.sh up`
// printed from KMS. Every keeper verifies it again before it gives the fleet a vault.

export interface CharterFields {
  tree_root: string; fleet_id: string; ecdh_jkt: string; aws_account: string; role_arn: string
  owner: string; issued_at: string
}

/** What a person's OLD vault key signs to vouch for their new one (canopy-web
 *  `zk.succession_msg`, canopy `vault_record.succession_msg`). */
export const successionMsg = (userId: string, oldJkt: string, newJkt: string, issuedAt: string) =>
  `canopy-vault/v1/succession|${userId}|${oldJkt}|${newJkt}|${issuedAt}`

/** The old key's signature over the new one, for `PUT /api/vault/keyset` (`succession`). */
export async function signSuccession(old: { userId: string; publicJwk: { x?: string; y?: string }; scalar: Uint8Array },
                                     newPub: { x?: string; y?: string }): Promise<{ issued_at: string; sig: string }> {
  const issued_at = new Date().toISOString()
  const msg = successionMsg(old.userId, await jkt(old.publicJwk), await jkt(newPub), issued_at)
  return { issued_at, sig: await signWithScalar(old.scalar, old.publicJwk, msg) }
}

/** Does `end` follow from `start` through `links` (each signed by the key it replaced)? */
export async function successionReaches(start: string, end: string, userId: string,
                                        links: readonly Record<string, unknown>[]): Promise<boolean> {
  if (!start || !end) return false
  let at = start
  const seen = new Set([start])
  while (at !== end) {
    let next = ''
    for (const l of links) {
      if (String(l.user_id) !== userId || l.old_jkt !== at) continue
      const oldJwk = l.old_jwk as { x?: string; y?: string }
      if (!oldJwk || (await jkt(oldJwk)) !== at) continue
      const msg = successionMsg(userId, at, String(l.new_jkt), String(l.issued_at))
      if (await verifySignature(oldJwk, String(l.sig), msg)) { next = String(l.new_jkt); break }
    }
    if (!next || seen.has(next)) return false
    seen.add(next)
    at = next
  }
  return true
}

export const charterMsg = (f: CharterFields) =>
  `canopy-vault/v1/charter|${f.tree_root}|${f.fleet_id}|${f.ecdh_jkt}|${f.aws_account}|${f.role_arn}|${f.owner}` +
  `|scope=tree|${f.issued_at}`

/** Sign a charter with my vault key, after checking the key it names is the one I compared. */
export async function signCharter(scalar: Uint8Array, signerPub: { x?: string; y?: string }, f: CharterFields,
                                  fleetPub: { x?: string; y?: string }): Promise<{ by_jkt: string; sig: string }> {
  if ((await jkt(fleetPub)) !== f.ecdh_jkt) throw new Error('The fleet key shown is not the key this would approve.')
  return { by_jkt: await jkt(signerPub), sig: await signWithScalar(scalar, signerPub, charterMsg(f)) }
}

/** Is `e` the endorser's valid §7 signature for this agent? Never throws. An endorsement
 *  with `v: 2` (zk-v2 §7) is checked only against the v2 statement, which also names the
 *  ML-KEM key (`kem_kt`); one without is v1 and endorses no ML-KEM key. */
export async function verifyEndorsement(e: { kind: string; target: string; key_jkt: string; by_jkt: string; sig: string;
                                             v?: number | null; kem_kt?: string | null },
                                        agentId: string, endorserPub: { x?: string; y?: string }): Promise<boolean> {
  if (e.by_jkt !== (await jkt(endorserPub))) return false
  // A v1 endorsement comes from the API with `v: null` (the schema's None), not without `v`:
  // only a number makes it v2, or every v1 endorsement would be refused.
  if (e.v != null) {
    if (e.v !== 2 || !e.kem_kt) return false
    return verifySignature(endorserPub, e.sig, endorseMsgV2(agentId, e.kind, e.target, e.key_jkt, e.kem_kt))
  }
  return verifySignature(endorserPub, e.sig, endorseMsg(agentId, e.kind, e.target, e.key_jkt))
}

export const endorseMsgV2 = (agentId: string, kind: string, target: string, keyJkt: string, kemKt: string) =>
  `canopy-vault/v2/endorse|${agentId}|${kind}|${target}|${keyJkt}|${kemKt}`

/** A thumbprint as a person compares it: groups of four, upper case, 8 groups. */
export function fingerprint(thumbprint: string): string {
  return (thumbprint.replace(/[^A-Za-z0-9]/g, '').toUpperCase().slice(0, 32).match(/.{1,4}/g) ?? []).join(' ')
}

// ---- 3. ECDH-ES wraps -------------------------------------------------------------------

export const deviceInfo = (agentId: string, kv: number, deviceJkt: string) =>
  `canopy-vault/v1/wrap-device|${agentId}|${kv}|${deviceJkt}`
export const memberInfo = (agentId: string, kv: number, userId: string) =>
  `canopy-vault/v1/wrap-member|${agentId}|${kv}|${userId}`

export async function wrapEcdhEs(vk: Uint8Array, recipient: { x?: string; y?: string }, info: string,
                                 opts: { ephemeral?: Ephemeral; nonce?: Uint8Array } = {}): Promise<EcdhWrap> {
  let eph = opts.ephemeral
  if (!eph) {
    const pair = (await subtle().generateKey(ECDH, true, ['deriveBits'])) as CryptoKeyPair
    eph = { privateKey: pair.privateKey, publicJwk: publicJwk(await subtle().exportKey('jwk', pair.publicKey)) }
  }
  const nonce = opts.nonce ?? randomBytes(12)
  const z = await ecdhZ(eph.privateKey, recipient)
  const epk = jwkToPoint(eph.publicJwk)
  const kek = await hkdf(z, concat(epk, jwkToPoint(recipient)), info)
  const ct = await gcmEncrypt(kek, nonce, vk, enc.encode(info))
  return { alg: 'ecdh-es', epk: b64u(epk), n: b64u(nonce), ct: b64u(ct) }
}

/** Open a wrap with the recipient's keys. `info` is the v1 info string; a hybrid wrap
 *  (zk-v2 §1) derives under `v2Info(info)` and needs the recipient's ML-KEM seed too. */
export async function unwrapEcdhEs(wrap: VaultWrap, recipientPriv: CryptoKey,
                                   recipientPub: { x?: string; y?: string }, info: string,
                                   kemSeed?: Uint8Array): Promise<Bytes> {
  if (wrap.alg === ALG_HYBRID) return unwrapHybrid(wrap, recipientPriv, recipientPub, kemSeed, v2Info(info))
  if (wrap.alg !== 'ecdh-es') throw new Error('not an ecdh-es wrap')
  const epk = unb64u(wrap.epk)
  const z = await ecdhZ(recipientPriv, pointToJwk(epk))
  const kek = await hkdf(z, concat(epk, jwkToPoint(recipientPub)), info)
  return gcmDecrypt(kek, unb64u(wrap.n), unb64u(wrap.ct), enc.encode(info))
}

// ---- 4. user keyset seal -------------------------------------------------------------------

export async function prfInput(userId: string): Promise<Bytes> {
  return sha256(enc.encode(`canopy-vault/v1/prf|${userId}`))
}

export const userKeyInfo = (userId: string, cred: string) => `canopy-vault/v1/user-key|${userId}|${cred}`

/** A passkey seal is keyed by its 32-byte PRF output, never by anything shorter. */
function requirePrf32(prfOut: Uint8Array): void {
  if (prfOut.length !== 32) throw new Error(`A passkey's PRF output must be 32 bytes, got ${prfOut.length}`)
}

export async function sealUserKey(scalar: Uint8Array, userId: string, cred: string, prfOut: Uint8Array,
                                  opts: { salt?: Uint8Array; nonce?: Uint8Array } = {}): Promise<UserKeySeal> {
  requirePrf32(prfOut)
  const salt = opts.salt ?? randomBytes(16)
  const nonce = opts.nonce ?? randomBytes(12)
  const info = userKeyInfo(userId, cred)
  const kek = await hkdf(prfOut, salt, info)
  const ct = await gcmEncrypt(kek, nonce, scalar, enc.encode(info))
  return { alg: 'prf', cred, s: b64u(salt), n: b64u(nonce), ct: b64u(ct) }
}

export async function openUserKey(seal: UserKeySeal, userId: string, prfOut: Uint8Array): Promise<Bytes> {
  requirePrf32(prfOut)
  return openSealWith(seal, userId, prfOut)
}

async function openSealWith(seal: UserKeySeal, userId: string, ikm: Uint8Array): Promise<Bytes> {
  const info = userKeyInfo(userId, seal.cred)
  const kek = await hkdf(ikm, unb64u(seal.s), info)
  return gcmDecrypt(kek, unb64u(seal.n), unb64u(seal.ct), enc.encode(info))
}

/** Open a seal made with an EMPTY PRF output: what canopy made when the 1Password browser extension
 *  returned its PRF result as a plain array. Such a seal protects nothing (its key derives from
 *  stored, public values), so it is opened only to re-seal it at once under the real output. */
export async function openEmptyPrfSeal(seal: UserKeySeal, userId: string): Promise<Bytes> {
  return openSealWith(seal, userId, new Uint8Array(0))
}

// ---- 4c. the person's recovery code -----------------------------------------------------------
// ONE code per person: it opens their key, and so every agent they hold.

export const userRecoveryInfo = (userId: string) => `canopy-vault/v1/user-key|${userId}|recovery`

export async function sealUserKeyRecovery(scalar: Uint8Array, userId: string, r: Uint8Array,
                                          opts: { salt?: Uint8Array; nonce?: Uint8Array } = {}): Promise<PersonRecoverySeal> {
  const salt = opts.salt ?? randomBytes(16)
  const nonce = opts.nonce ?? randomBytes(12)
  const info = userRecoveryInfo(userId)
  const kek = await hkdf(r, salt, info)
  const ct = await gcmEncrypt(kek, nonce, scalar, enc.encode(info))
  return { alg: 'recovery', s: b64u(salt), n: b64u(nonce), ct: b64u(ct) }
}

export async function openUserKeyRecovery(seal: PersonRecoverySeal, userId: string, r: Uint8Array): Promise<Bytes> {
  const info = userRecoveryInfo(userId)
  const kek = await hkdf(r, unb64u(seal.s), info)
  return gcmDecrypt(kek, unb64u(seal.n), unb64u(seal.ct), enc.encode(info))
}

// ---- 5. recovery ------------------------------------------------------------------------------

export const recoveryInfo = (agentId: string, kv: number) => `canopy-vault/v1/wrap-recovery|${agentId}|${kv}`

export async function wrapRecovery(vk: Uint8Array, agentId: string, kv: number, r: Uint8Array,
                                   opts: { salt?: Uint8Array; nonce?: Uint8Array } = {}): Promise<RecoveryWrap> {
  const salt = opts.salt ?? randomBytes(16)
  const nonce = opts.nonce ?? randomBytes(12)
  const info = recoveryInfo(agentId, kv)
  const kek = await hkdf(r, salt, info)
  const ct = await gcmEncrypt(kek, nonce, vk, enc.encode(info))
  return { alg: 'recovery', s: b64u(salt), n: b64u(nonce), ct: b64u(ct) }
}

export async function unwrapRecovery(wrap: RecoveryWrap, agentId: string, kv: number, r: Uint8Array): Promise<Bytes> {
  const info = recoveryInfo(agentId, kv)
  const kek = await hkdf(r, unb64u(wrap.s), info)
  return gcmDecrypt(kek, unb64u(wrap.n), unb64u(wrap.ct), enc.encode(info))
}

const CROCKFORD = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'

/** 256 bits → 52 Crockford chars (the last carries 1 bit, low bits zero), groups of 4. */
export function recoveryCode(r: Uint8Array): string {
  const n = r.length * 8
  let v = BigInt('0x' + (bytesToHex(r) || '0'))
  v <<= BigInt((5 - (n % 5)) % 5)
  const chars = Math.floor((n + 4) / 5)
  let s = ''
  for (let i = chars - 1; i >= 0; i--) s += CROCKFORD[Number((v >> BigInt(5 * i)) & 31n)]
  return s.match(/.{1,4}/g)!.join('-')
}

/** The code as typed: dashes/spaces ignored, case-insensitive, O→0, I/L→1. */
export function parseRecoveryCode(code: string): Bytes {
  const s = code.replace(/[-\s]/g, '').toUpperCase().replace(/O/g, '0').replace(/[IL]/g, '1')
  if (s.length !== 52) throw new Error('A recovery code is 52 characters (13 groups of 4)')
  let v = 0n
  for (const ch of s) {
    const i = CROCKFORD.indexOf(ch)
    if (i < 0) throw new Error('A recovery code has only letters and digits, and that one has a character it cannot contain')
    v = (v << 5n) | BigInt(i)
  }
  v >>= BigInt(5 * s.length - 256)
  return hexToBytes(v.toString(16).padStart(64, '0'))
}

// ---- 4b. passphrase + Secret Key seal (2SKD) ------------------------------------------------

export const PBKDF2_ITERATIONS = 650000
export interface PassphraseSeal { alg: '2skd'; kdf: 'pbkdf2-sha256'; i: number; s: string; n: string; ct: string; v?: 3 }
export interface PersonRecoverySeal { alg: 'recovery'; s: string; n: string; ct: string; v?: 3 }
export type AnySeal = UserKeySeal | PassphraseSeal | PersonRecoverySeal

export const passphraseInfo = (userId: string) => `canopy-vault/v1/user-key|${userId}|passphrase`

/** The KEK of a passphrase + Secret Key seal (§4b); a v3 seal (zk-v3 §4) uses the same one. */
export async function twoSecretKek(passphrase: string, secretKey: Uint8Array, salt: Uint8Array, userId: string): Promise<Bytes> {
  if (secretKey.length !== 16) throw new Error('A Secret Key is 16 bytes')
  const pw = await subtle().importKey('raw', enc.encode(passphrase.normalize('NFKC')), 'PBKDF2', false, ['deriveBits'])
  const k1 = new Uint8Array(await subtle().deriveBits(
    { name: 'PBKDF2', hash: 'SHA-256', salt: salt as Bytes, iterations: PBKDF2_ITERATIONS }, pw, 256))
  const k2 = await hkdf(secretKey, salt, `canopy-vault/v1/secret-key|${userId}`)
  const mixed = k1.map((b, i) => b ^ k2[i])
  return hkdf(mixed, salt, passphraseInfo(userId))
}

export async function sealUserKey2skd(scalar: Uint8Array, userId: string, passphrase: string, secretKey: Uint8Array,
                                      opts: { salt?: Uint8Array; nonce?: Uint8Array } = {}): Promise<PassphraseSeal> {
  const salt = opts.salt ?? randomBytes(16)
  const nonce = opts.nonce ?? randomBytes(12)
  const kek = await twoSecretKek(passphrase, secretKey, salt, userId)
  const ct = await gcmEncrypt(kek, nonce, scalar, enc.encode(passphraseInfo(userId)))
  return { alg: '2skd', kdf: 'pbkdf2-sha256', i: PBKDF2_ITERATIONS, s: b64u(salt), n: b64u(nonce), ct: b64u(ct) }
}

export async function openUserKey2skd(seal: PassphraseSeal, userId: string, passphrase: string,
                                      secretKey: Uint8Array): Promise<Bytes> {
  if (seal.alg !== '2skd' || seal.i !== PBKDF2_ITERATIONS) throw new Error('unsupported seal')
  const kek = await twoSecretKek(passphrase, secretKey, unb64u(seal.s), userId)
  return gcmDecrypt(kek, unb64u(seal.n), unb64u(seal.ct), enc.encode(passphraseInfo(userId)))
}

/** 16 bytes → "CV1-" + 26 Crockford chars in groups of 4. */
export function secretKeyCode(sk: Uint8Array): string {
  if (sk.length !== 16) throw new Error('A Secret Key is 16 bytes')
  const v = BigInt('0x' + bytesToHex(sk)) << 2n
  let s = ''
  for (let i = 25; i >= 0; i--) s += CROCKFORD[Number((v >> BigInt(5 * i)) & 31n)]
  return 'CV1-' + s.match(/.{1,4}/g)!.join('-')
}

export function parseSecretKeyCode(code: string): Bytes {
  let s = code.trim().toUpperCase()
  s = s.replace(/^CV1[-\s]*/, '')
  s = s.replace(/[-\s]/g, '').replace(/O/g, '0').replace(/[IL]/g, '1')
  if (s.length !== 26) throw new Error('A Secret Key is "CV1-" and 26 characters')
  let v = 0n
  for (const ch of s) {
    const i = CROCKFORD.indexOf(ch)
    if (i < 0) throw new Error('A Secret Key has only letters and digits, and that one has a character it cannot contain')
    v = (v << 5n) | BigInt(i)
  }
  return hexToBytes((v >> 2n).toString(16).padStart(32, '0'))
}

/** Minimum strength for a vault passphrase: long, and not one repeated character. */
export function passphraseProblem(p: string): string | null {
  const s = p.normalize('NFKC')
  if (s.length < 12) return 'Use at least 12 characters — a few unrelated words works well.'
  if (new Set(s).size < 5) return 'That passphrase repeats too few characters.'
  return null
}

// ---- zk-v2: the hybrid post-quantum KEM (docs/vault/zk-v2/zk_v2_reference.py) ----------------
//
// A recipient has two public keys: its P-256 point Q and its ML-KEM-1024 encapsulation
// key ek (named by kem_kt = b64u(SHA-256(ek))). The ML-KEM private key is kept as its
// 64-byte FIPS 203 seed (d || z). Readers here; writers only for the vectors.

export const ALG_HYBRID = 'ecdh-es+mlkem1024'
export const KCT_LEN = 1568
export const KEM_SEED_LEN = 64

/** What a reader needs besides its P-256 private key to open a hybrid entry. */
export interface PqRecipient { publicJwk: { x?: string; y?: string }; kemSeed?: Uint8Array }

/** ML-KEM-1024 keys from a 64-byte seed: the encapsulation key `ek` (public) and the
 *  expanded decapsulation key (never stored; derived again from the seed). */
export function kemKeys(seed: Uint8Array): { ek: Bytes; dk: Bytes } {
  if (seed.length !== KEM_SEED_LEN) throw new Error('an ML-KEM-1024 seed is 64 bytes')
  const { publicKey, secretKey } = ml_kem1024.keygen(seed)
  return { ek: new Uint8Array(publicKey), dk: new Uint8Array(secretKey) }
}

export async function kemKt(ek: Uint8Array): Promise<string> {
  if (ek.length !== 1568) throw new Error('an ML-KEM-1024 encapsulation key is 1568 bytes')
  return b64u(await sha256(ek))
}

/** The hybrid derivation's info: the v1 info string with its version segment replaced. */
export function v2Info(info: string): string {
  for (const [v1, v2] of [['canopy-vault/v1/', 'canopy-vault/v2/'], ['canopy-chat/v1/', 'canopy-chat/v2/']]) {
    if (info.startsWith(v1)) return v2 + info.slice(v1.length)
  }
  throw new Error(`not a v1 info string: ${info}`)
}

/** KEK = HKDF-SHA256(Z || ss, salt = E_pub || Q || SHA-256(kct) || SHA-256(ek), info). */
export async function hybridKek(z: Uint8Array, ss: Uint8Array, epk: Uint8Array, q: Uint8Array, kct: Uint8Array,
                                ek: Uint8Array, info: string): Promise<Bytes> {
  if (z.length !== 32 || ss.length !== 32) throw new Error('Z and ss are 32 bytes each')
  if (epk.length !== 65 || q.length !== 65 || kct.length !== KCT_LEN || ek.length !== 1568) {
    throw new Error('hybrid salt inputs have the wrong length')
  }
  return hkdf(concat(z, ss), concat(epk, q, await sha256(kct), await sha256(ek)), info)
}

const NO_PQ_KEY = 'This was sealed with post-quantum protection, and this browser has no post-quantum key for you yet.'

/** (Z, ss, ek) for an entry `epk` / `kct` sealed to me. */
async function hybridSecrets(priv: CryptoKey, epk: Uint8Array, kct: Uint8Array, kemSeed?: Uint8Array) {
  if (!kemSeed) throw new Error(NO_PQ_KEY)
  if (kct.length !== KCT_LEN) throw new Error('kct must be 1568 bytes')
  const { ek, dk } = kemKeys(kemSeed)
  try {
    const ss = new Uint8Array(ml_kem1024.decapsulate(kct, dk))
    return { z: await ecdhZ(priv, pointToJwk(epk)), ss, ek }
  } finally {
    dk.fill(0)
  }
}

/** The KEK of a hybrid entry sealed to me (epk, kct as stored; `info` already v2): for a
 *  reader that holds the ciphertext as raw bytes (a sealed file) rather than in a wrap. */
export async function openHybridKek(priv: CryptoKey, pub: { x?: string; y?: string }, kemSeed: Uint8Array | undefined,
                                    epk: Uint8Array, kct: Uint8Array, info: string): Promise<Bytes> {
  const { z, ss, ek } = await hybridSecrets(priv, epk, kct, kemSeed)
  return hybridKek(z, ss, epk, jwkToPoint(pub), kct, ek, info)
}

async function unwrapHybrid(wrap: HybridWrap, priv: CryptoKey, pub: { x?: string; y?: string },
                            kemSeed: Uint8Array | undefined, info: string): Promise<Bytes> {
  const kek = await openHybridKek(priv, pub, kemSeed, unb64u(wrap.epk), unb64u(wrap.kct), info)
  return gcmDecrypt(kek, unb64u(wrap.n), unb64u(wrap.ct), enc.encode(info))
}

/** One hybrid encapsulation to (Q, ek): the ephemeral's point, Z, ss and kct. `m` is the
 *  32-byte ML-KEM randomness — the vector test's only. */
async function encapsulate(recipient: { x?: string; y?: string }, ek: Uint8Array,
                           opts: { ephemeral?: Ephemeral; m?: Uint8Array }) {
  let eph = opts.ephemeral
  if (!eph) {
    const pair = (await subtle().generateKey(ECDH, true, ['deriveBits'])) as CryptoKeyPair
    eph = { privateKey: pair.privateKey, publicJwk: publicJwk(await subtle().exportKey('jwk', pair.publicKey)) }
  }
  const { cipherText, sharedSecret } = ml_kem1024.encapsulate(ek, opts.m)
  return { eph, epk: jwkToPoint(eph.publicJwk), z: await ecdhZ(eph.privateKey, recipient),
           ss: new Uint8Array(sharedSecret), kct: new Uint8Array(cipherText) }
}

/** zk-v2 §3: `plaintext` wrapped to (Q, ek) under `v2Info(info)`. No product path calls
 *  it yet (writers come after every reader can open it); the vectors do. */
export async function wrapHybrid(plaintext: Uint8Array, recipient: { x?: string; y?: string }, ek: Uint8Array,
                                 info: string, opts: { ephemeral?: Ephemeral; m?: Uint8Array; nonce?: Uint8Array } = {}):
    Promise<HybridWrap> {
  const info2 = v2Info(info)
  const { epk, z, ss, kct } = await encapsulate(recipient, ek, opts)
  const nonce = opts.nonce ?? randomBytes(12)
  const kek = await hybridKek(z, ss, epk, jwkToPoint(recipient), kct, ek, info2)
  const ct = await gcmEncrypt(kek, nonce, plaintext, enc.encode(info2))
  return { alg: ALG_HYBRID, epk: b64u(epk), kct: b64u(kct), n: b64u(nonce), ct: b64u(ct) }
}

// ---- zk-v2 §6: zks2 -----------------------------------------------------------------------------

export interface SealedEntryV2 { kind: 'device' | 'member'; target: string; kem_kt: string; epk: PublicJwk; kct: string; ct: string }
export interface RecipientV2 extends Recipient { ek: Uint8Array }

/** zk-v2 §6 sealing, for the vectors (no product path writes zks2 yet). */
export async function sealValueV2(plaintext: string, agentId: string, name: string, kv: number, recipients: RecipientV2[],
                                  opts: { ephemerals?: Ephemeral[]; ms?: Uint8Array[]; nonces?: Uint8Array[] } = {}):
    Promise<string> {
  if (!recipients.length) throw new Error('Nobody can read this agent yet: approve a device or set up your vault key.')
  const r: SealedEntryV2[] = []
  for (let i = 0; i < recipients.length; i++) {
    const { kind, target, publicJwk: q, ek } = recipients[i]
    const { eph, epk, z, ss, kct } = await encapsulate(q, ek, { ephemeral: opts.ephemerals?.[i], m: opts.ms?.[i] })
    const nonce = opts.nonces?.[i] ?? randomBytes(12)
    const key = await hybridKek(z, ss, epk, jwkToPoint(q), kct, ek, v2Info(sealInfo(agentId, name, kv, kind, target)))
    const ct = await gcmEncrypt(key, nonce, enc.encode(plaintext), valueAad(agentId, name, kv))
    r.push({ kind, target, kem_kt: await kemKt(ek), epk: publicJwk(eph.publicJwk), kct: b64u(kct),
             ct: b64u(concat(nonce, ct)) })
  }
  return SEALED_V2_PREFIX + b64u(enc.encode(JSON.stringify({ v: 2, alg: ALG_HYBRID, kv, r })))
}

async function openSealedValueV2(stored: string, agentId: string, name: string, kind: string, target: string,
                                 priv: CryptoKey, pq?: PqRecipient): Promise<string> {
  const body = JSON.parse(dec.decode(unb64u(stored.slice(SEALED_V2_PREFIX.length)))) as
    { v: number; alg: string; kv: number; r: SealedEntryV2[] }
  if (body.v !== 2 || body.alg !== ALG_HYBRID) throw new Error('unsupported zks2 value')
  const entry = body.r.find((e) => e.kind === kind && String(e.target) === target)
  if (!entry) throw new Error(`${name} was sealed before you could read it — only those it was sealed to can open it.`)
  if (!pq?.kemSeed) throw new Error(NO_PQ_KEY)
  const epk = jwkToPoint(entry.epk)
  const kct = unb64u(entry.kct)
  const { z, ss, ek } = await hybridSecrets(priv, epk, kct, pq.kemSeed)
  if (entry.kem_kt !== (await kemKt(ek))) throw new Error(`${name} is sealed to another post-quantum key of yours.`)
  const key = await hybridKek(z, ss, epk, jwkToPoint(pq.publicJwk), kct, ek,
    v2Info(sealInfo(agentId, name, body.kv, kind, target)))
  const blob = unb64u(entry.ct)
  return dec.decode(await gcmDecrypt(key, blob.slice(0, 12), blob.slice(12), valueAad(agentId, name, body.kv)))
}
