/**
 * A file in a private (sensitive) conversation, sealed to its people in this browser
 * (apps/canopy_sessions/private_attachments.py; docs/architecture/tenancy-sensitive-conversations.md §
 * Sensitive conversations, "Files").
 *
 * The agent's copy is uploaded in clear for one turn and deleted once its box has
 * fetched it. The people's copy is made HERE, with the construction every message is
 * sealed with (ECDH-ES P-256 + HKDF-SHA256 + AES-256-GCM, `zk.ts::wrapEcdhEs`), to the
 * conversation's public key, bound to the conversation, the attachment and its
 * uploader:
 *
 *   name  `cf1:` + b64u(JSON {c, a, u, alg, epk, n, ct}), info and AAD
 *         `canopy-chat/v1/file-name|<c>|<a>|<u>`, plaintext JSON {name, type, size};
 *   bytes `cfb1` + uint32 BE header length + JSON {c, a, u, alg, epk, n} + raw ct, info
 *         and AAD `canopy-chat/v1/file-bytes|<c>|<a>|<u>`, plaintext = the file padded
 *         with zeros to `paddedLength` (so the stored size says little).
 *
 * canopy-web checks the shape and cannot open either; a member opens them with the
 * conversation key their vault key unwraps (`sealedChat.openConversationKey`).
 *
 * chat-v2 §4-5 (`docs/vault/chat-v2/chat_v2_reference.py`): `cf2:` / `cfb2` are the same
 * with the hybrid post-quantum KEM ("ecdh-es+mlkem1024", a `kct` beside `epk`, info
 * `canopy-chat/v2/…`). They are READ here; nothing writes them yet.
 *
 * chat-v3 §4-5 (`docs/vault/chat-v3/chat_v3_reference.py`): `cf3:` / `cfb3` name their alg
 * from the registry (./registry.ts) — "rsa-oaep-4096" for an RSA-4096 conversation key —
 * with chat-v3's info strings. Every envelope is opened through the registry, by its alg.
 */
import type { ConversationKey } from './sealedChat'
import {
  b64u,
  concat,
  ecdhZ,
  gcmEncrypt,
  hkdf,
  jwkToPoint,
  publicJwk,
  randomBytes,
  unb64u,
  wrapEcdhEs,
  ALG_HYBRID,
  type Bytes,
} from './zk'
import { bareInfo, envelopeOf, kem, openEnvelope, v3Info } from './registry'

export const NAME_PREFIX = 'cf1:'
export const NAME_PREFIX_V2 = 'cf2:'
export const NAME_PREFIX_V3 = 'cf3:'
const MAGIC = new Uint8Array([0x63, 0x66, 0x62, 0x31]) // "cfb1"
const MAGIC_V2 = new Uint8Array([0x63, 0x66, 0x62, 0x32]) // "cfb2"
const MAGIC_V3 = new Uint8Array([0x63, 0x66, 0x62, 0x33]) // "cfb3"
const enc = new TextEncoder()
const dec = new TextDecoder()

export const nameInfo = (c: string, a: string, u: string | number) => `canopy-chat/v1/file-name|${c}|${a}|${u}`
export const blobInfo = (c: string, a: string, u: string | number) => `canopy-chat/v1/file-bytes|${c}|${a}|${u}`

/** What the sealed name holds. */
export interface FileMeta { name: string; type: string; size: number }

/** Where a sealed file belongs: what its envelopes must name to open. */
export interface FilePlace { id: string; uploadedBy: string | number }

/** The target to seal to: the conversation and its public key (`SealedKey`). */
export interface SealTarget { conversation: string; public_jwk: { x?: string; y?: string } }

/** The size a file is padded to before sealing: a 4 KiB floor, then the next multiple of
 *  an eighth of the power of two below it — never more than an eighth bigger than the file. */
export function paddedLength(n: number): number {
  if (n <= 4096) return 4096
  const step = 2 ** Math.max(9, Math.floor(Math.log2(n)) - 3)
  return Math.ceil(n / step) * step
}

/** The people's copy of one file: its sealed name and its sealed bytes. */
export async function sealAttachment(target: SealTarget, place: FilePlace,
                                     file: { name: string; type: string; bytes: Uint8Array }):
    Promise<{ sealedName: string; blob: Bytes }> {
  const c = target.conversation
  const a = place.id
  const u = String(place.uploadedBy)
  const recipient = publicJwk(target.public_jwk)
  const meta: FileMeta = { name: file.name, type: file.type, size: file.bytes.length }
  const head = await wrapEcdhEs(enc.encode(JSON.stringify(meta)), recipient, nameInfo(c, a, u))
  const sealedName = NAME_PREFIX + b64u(enc.encode(JSON.stringify({ c, a, u, ...head })))

  const padded = new Uint8Array(paddedLength(file.bytes.length))
  padded.set(file.bytes)
  const eph = (await globalThis.crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true,
    ['deriveBits'])) as CryptoKeyPair
  const ephPub = publicJwk(await globalThis.crypto.subtle.exportKey('jwk', eph.publicKey))
  const epk = jwkToPoint(ephPub)
  const nonce = randomBytes(12)
  const info = blobInfo(c, a, u)
  const kek = await hkdf(await ecdhZ(eph.privateKey, recipient), concat(epk, jwkToPoint(recipient)), info)
  const ct = await gcmEncrypt(kek, nonce, padded, enc.encode(info))
  const header = enc.encode(JSON.stringify({ c, a, u, alg: 'ecdh-es', epk: b64u(epk), n: b64u(nonce) }))
  const len = new Uint8Array(4)
  new DataView(len.buffer).setUint32(0, header.length)
  return { sealedName, blob: concat(MAGIC, len, header, ct) }
}

/** The info an envelope of `version` derives under: v3 names any registry alg (chat-v3);
 *  v1 and v2 each name exactly one, which their prefix fixes. */
function infoOf(version: number, alg: string, v1Info: string): string {
  if (version === 3) {
    kem(alg)
    return v3Info(v1Info, alg)
  }
  if (alg !== (version === 2 ? ALG_HYBRID : 'ecdh-es')) throw new Error('this file names another algorithm')
  return bareInfo(alg, v1Info)
}

function checkPlace(body: { c?: unknown; a?: unknown; u?: unknown }, key: ConversationKey, at: FilePlace) {
  if (body.c !== key.conversation) throw new Error('this file belongs to another conversation')
  if (body.a !== at.id) throw new Error('this file was sealed as another attachment')
  if (body.u !== String(at.uploadedBy)) throw new Error('this file was sealed by someone else')
}

/** Open a sealed name, at the attachment it was served as. Throws when it is not this
 *  conversation's, names another attachment or uploader, or was altered. */
export async function openSealedName(sealedName: string, key: ConversationKey, at: FilePlace): Promise<FileMeta> {
  const version = sealedName.startsWith(NAME_PREFIX_V3) ? 3 : sealedName.startsWith(NAME_PREFIX_V2) ? 2
    : sealedName.startsWith(NAME_PREFIX) ? 1 : 0
  if (!version) throw new Error('not a sealed file name')
  const body = JSON.parse(dec.decode(unb64u(sealedName.slice(NAME_PREFIX.length)))) as
    { c: string; a: string; u: string; alg: string; n: string; ct: string } & Record<string, unknown>
  checkPlace(body, key, at)
  const info = infoOf(version, body.alg, nameInfo(body.c, body.a, body.u))
  const raw = await openEnvelope(envelopeOf(body), info, enc.encode(info), key)
  const meta = JSON.parse(dec.decode(raw)) as Partial<FileMeta>
  return { name: String(meta.name ?? 'Attachment'), type: String(meta.type ?? 'application/octet-stream'),
           size: Number(meta.size ?? 0) }
}

/** Open sealed bytes, at the attachment they were served as; `meta` (from the name)
 *  says how much of the padded plaintext is the file. */
export async function openSealedBlob(blob: Uint8Array, key: ConversationKey, at: FilePlace,
                                     meta: FileMeta): Promise<Bytes> {
  const is = (magic: Uint8Array) => blob.length >= 8 && magic.every((b, i) => blob[i] === b)
  const version = is(MAGIC_V3) ? 3 : is(MAGIC_V2) ? 2 : is(MAGIC) ? 1 : 0
  if (!version) throw new Error('not a sealed file')
  const n = new DataView(blob.buffer, blob.byteOffset, blob.byteLength).getUint32(4)
  const header = JSON.parse(dec.decode(blob.subarray(8, 8 + n))) as
    { c: string; a: string; u: string; alg: string; n: string } & Record<string, unknown>
  checkPlace(header, key, at)
  const info = infoOf(version, header.alg, blobInfo(header.c, header.a, header.u))
  const plain = await openEnvelope(envelopeOf(header, b64u(blob.subarray(8 + n))), info, enc.encode(info), key)
  if (meta.size > plain.length) throw new Error('the file is shorter than its name says')
  return plain.slice(0, meta.size)
}
