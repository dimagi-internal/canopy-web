/**
 * A sensitive conversation, read in the browser.
 *
 * canopy-web seals every stored message's words to the conversation's public key
 * and keeps the private key only WRAPPED to each of its people's vault keys
 * (`apps/canopy_sessions/conversation_keys.py`). It cannot read them back; this
 * file is where they are read: unwrap your copy of the conversation key with your
 * unlocked vault key, then open each message.
 *
 * Both steps are the vault's own `wrapEcdhEs` construction (./zk.ts):
 *   wrap    info = `canopy-chat/v1/wrap|<conversation>|<user id>`, plaintext = the
 *           conversation key's 32-byte P-256 scalar;
 *   message `cc1:` + b64u(JSON {c, i, r?, alg, epk, n, ct}), info and AAD
 *           `canopy-chat/v1/message|<c>|<i>|<r>` (`|<r>` absent on an envelope sealed
 *           before the speaker was bound), plaintext = JSON {plaintext, content}.
 *           A row opens only where it says it belongs: its conversation, its index
 *           (`i == turn_index + d`, d in [0, …index_offsets], for a fork's copied
 *           rows) and its role.
 * `docs/vault/chat-v1/chat_v1_vectors.json` (made by the server) pins every byte;
 * `sealedChat.test.ts` opens it and reproduces the wrap.
 *
 * chat-v2 (`docs/vault/chat-v2/chat_v2_reference.py`, vectors `chat_v2_vectors.json`,
 * checked by `sealedChat.v2.test.ts`) is READ here too: a `cc2:` envelope and a hybrid
 * wrap (`alg` "ecdh-es+mlkem1024", info `canopy-chat/v2/…`) whose plaintext is the
 * conversation key's scalar, or its scalar and its 64-byte ML-KEM seed. Nothing here
 * writes v2 yet.
 *
 * chat-v3 (`docs/vault/chat-v3/chat_v3_reference.py`, vectors `chat_v3_vectors.json`,
 * checked by `registry.test.ts`) is READ and WRITTEN here: a `cc3:` envelope names its alg
 * from the registry (./registry.ts) — "rsa-oaep-4096" for an RSA-4096 conversation key —
 * and a wrap's alg follows the PERSON's key (`writers.kemFor`: "rsa-oaep-4096" to an RSA key
 * whose binding verifies, info `v3_info(wrapInfo, alg)`; else chat-v1's "ecdh-es"). A new
 * conversation key is RSA-4096 when canopy-web's policy prefers it for a conversation
 * (`conversation_kem_algs`), its private half (PKCS#8) wrapped to the starter. Every
 * envelope and wrap is opened through the registry, by its own alg.
 *
 * A rotated conversation (`conversationRotation.ts`) holds older key versions until its
 * history is re-sealed: `openConversationKey` opens the reader's copies of them too
 * (`ConversationKey.previous`), and every opener picks the key an envelope names
 * (`keyForEnvelope`: an RSA envelope by its kid, any other by the P-256 key).
 *
 * Nothing here sends a key anywhere: what leaves is a NEW wrap — for someone you add,
 * or of a conversation key this browser made for a chat it starts — which only that
 * person's vault key opens.
 */
import type { Unlocked } from './operations'
import { checkSelf, isUnconfirmed, trustSelfOnFirstUse } from './trust'
import {
  b64u,
  generateKeyPair,
  importPrivateScalar,
  jkt,
  unb64u,
  wrapEcdhEs,
  ALG_HYBRID,
  type EcdhWrap,
  type Ephemeral,
  type PublicJwk,
  type Bytes,
  type VaultWrap,
} from './zk'
import {
  RSA_OAEP_4096,
  bareInfo,
  checkRsaJwk,
  envelopeOf,
  importRsaOaepPrivate,
  isRsaJwk,
  kem,
  kid,
  openEnvelope,
  sealEnvelope,
  unwrapKey,
  v3Info,
  type Envelope,
  type RsaJwk,
} from './registry'
import { generateRsaKey, type RsaKey } from './keysetV3'
import { kemFor, type WriteTarget } from './writers'

export const SEALED_PREFIX = 'cc1:'
/** chat-v2 §3: a message sealed with the hybrid post-quantum KEM. */
export const SEALED_V2_PREFIX = 'cc2:'
/** chat-v3 §3: a message sealed with any registry alg. */
export const SEALED_V3_PREFIX = 'cc3:'
const enc = new TextEncoder()
const dec = new TextDecoder()

export const messageInfo = (conversation: string, index: number, role?: string) =>
  `canopy-chat/v1/message|${conversation}|${index}${role ? `|${role}` : ''}`
export const wrapInfo = (conversation: string, userId: string | number) =>
  `canopy-chat/v1/wrap|${conversation}|${userId}`

type Jwk = { x?: string; y?: string }

/** `SessionDetailOut.sealed_key` — what the server gives a reader in the conversation. */
export interface SealedKey {
  conversation: string
  public_jwk: Jwk | RsaJwk | Record<string, unknown>
  wrap: VaultWrap | Envelope | null
  recipient_jkt?: string
  current?: boolean
  keyset?: { user_id: string; prf_input: string; exists?: boolean; public_jwk: Record<string, unknown>;
             seals: Record<string, unknown>[] } | null
  /** A fork's copied rows sit this far below the index their envelope names; null
   *  for a fork made before that was recorded (then only the conversation is checked). */
  index_offsets?: number[] | null
  /** Which version of the conversation's key this is (1 until it is rotated). */
  version?: number
  /** What a conversation key may be, preferred first (a rotation makes the first). */
  kem_algs?: string[]
  /** Older versions still kept while a rotation is unfinished, with YOUR copy of each. */
  previous?: { version: number; public_jwk: Jwk | RsaJwk | Record<string, unknown>; wrap: VaultWrap | Envelope | null;
               recipient_jkt?: string }[]
}

/** The conversation key, opened. Lives in this tab's memory only. A P-256 key (`kty`
 *  absent), or (chat-v3 §1) an RSA-4096 one, whose `privateKey` decrypts RSA-OAEP. */
export type ConversationKey = {
  conversation: string
  privateKey: CryptoKey
  /** Kept to wrap it again for someone you add: a P-256 scalar, or an RSA key's PKCS#8. Never sent. */
  scalar: Uint8Array
  /** A hybrid conversation key's ML-KEM seed (chat-v2 §1): opens `cc2` / `cf2`. Never sent. */
  kemSeed?: Uint8Array
  indexOffsets?: number[] | null
  /** Which key version this is; `previous`: the older versions this reader could open,
   *  while a rotation is unfinished. */
  version?: number
  previous?: ConversationKey[]
} & ({ kty?: 'EC'; publicJwk: Jwk } | { kty: 'RSA'; publicJwk: RsaJwk; kid: string })

/** Where a stored row says it is: what its envelope must name to open. */
export interface RowPlace { index?: number; role?: string }

export interface Words {
  plaintext: string
  content: Record<string, unknown>
}

export const isSealed = (value: unknown): value is string =>
  typeof value === 'string' && [SEALED_PREFIX, SEALED_V2_PREFIX, SEALED_V3_PREFIX].some((p) => value.startsWith(p))

/** Why this reader cannot open the conversation yet, or null when they can try. */
export function whyNot(key: SealedKey | null | undefined): 'no-wrap' | 'stale-wrap' | null {
  if (!key) return null
  if (!key.wrap) return 'no-wrap'
  if (key.current === false) return 'stale-wrap'
  return null
}

/** Unwrap your copy of the conversation key with your unlocked vault key — and, while a
 *  rotation is unfinished, your copies of its older versions (`previous`; one that does not
 *  open is left out: the rows under it stay unopened here until the re-seal is done). */
export async function openConversationKey(key: SealedKey, me: Unlocked): Promise<ConversationKey> {
  if (!key.wrap) throw new Error('You have not been given a key to this conversation.')
  const offsets = key.index_offsets === undefined ? [] : key.index_offsets
  const current = await conversationKeyOf(key.conversation, key.public_jwk, key.wrap, me, offsets, key.version ?? 1)
  const previous: ConversationKey[] = []
  for (const p of key.previous ?? []) {
    if (!p.wrap) continue
    try {
      previous.push(await conversationKeyOf(key.conversation, p.public_jwk, p.wrap, me, offsets, p.version))
    } catch {
      // Not openable here (a stale copy): its rows wait for the re-seal.
    }
  }
  return previous.length ? { ...current, previous } : current
}

async function conversationKeyOf(conversation: string, publicJwk: Jwk | RsaJwk | Record<string, unknown>,
                                 wrap: VaultWrap | Envelope, me: Unlocked, offsets: number[] | null,
                                 version: number): Promise<ConversationKey> {
  const raw = await unwrapKey(wrap as unknown as Envelope, me, wrapInfo(conversation, me.userId))
  if (isRsaJwk(publicJwk)) return rsaConversationKey(conversation, raw, checkRsaJwk(publicJwk), offsets, version)
  // 32 bytes: a P-256 conversation key. 96 (only in a hybrid wrap): its scalar and ML-KEM seed.
  if (raw.length !== 32 && !(raw.length === 96 && wrap.alg === ALG_HYBRID)) {
    throw new Error('This conversation key is not a shape this browser can use.')
  }
  const scalar = raw.slice(0, 32)
  const kemSeed = raw.length === 96 ? raw.slice(32) : undefined
  raw.fill(0)
  const ec = publicJwk as Jwk
  return { conversation, privateKey: await importPrivateScalar(scalar, ec), publicJwk: ec, scalar,
           ...(kemSeed ? { kemSeed } : {}), indexOffsets: offsets, version }
}

/** chat-v3 §1: an RSA-4096 conversation key from its PKCS#8, checked against its public half. */
export async function rsaConversationKey(conversation: string, pkcs8: Uint8Array, publicJwk: RsaJwk,
                                         offsets: number[] | null = [], version = 1): Promise<ConversationKey> {
  const extractable = await crypto.subtle.importKey('pkcs8', pkcs8 as Bytes, { name: 'RSA-OAEP', hash: 'SHA-256' },
    true, ['decrypt'])
  const held = await crypto.subtle.exportKey('jwk', extractable)
  if (held.n !== publicJwk.n || held.e !== publicJwk.e) throw new Error('This conversation key is not this conversation\'s.')
  return { conversation, kty: 'RSA', privateKey: await importRsaOaepPrivate(pkcs8), publicJwk, kid: await kid(publicJwk),
           scalar: pkcs8, indexOffsets: offsets, version }
}

/** The key of `key` (the current version or one still kept from before a rotation) that an
 *  envelope of `alg` / `envKid` was sealed to: an RSA envelope's by its kid, any other by
 *  the P-256 key. Throws when this reader holds none. */
export function keyForEnvelope(key: ConversationKey, alg: string, envKid?: unknown): ConversationKey {
  for (const k of [key, ...(key.previous ?? [])]) {
    if (alg === RSA_OAEP_4096 ? k.kty === 'RSA' && k.kid === envKid : k.kty !== 'RSA') return k
  }
  throw new Error('This was sealed to a key of this conversation you do not hold.')
}

/** Open one stored `cc1:` / `cc2:` / `cc3:` envelope at `at` (the row it was served as). Throws
 *  when it is not this conversation's, names another index or speaker than the row, or was altered. */
export async function openSealed(sealed: string, key: ConversationKey, at: RowPlace = {}): Promise<Words> {
  if (!isSealed(sealed)) throw new Error('not a sealed message')
  const version = sealed.startsWith(SEALED_V3_PREFIX) ? 3 : sealed.startsWith(SEALED_V2_PREFIX) ? 2 : 1
  const body = JSON.parse(dec.decode(unb64u(sealed.slice(SEALED_PREFIX.length)))) as
    { c: string; i: number; r?: string; alg: string; n: string; ct: string } & Record<string, unknown>
  // The prefix names the version and the alg must agree: a v1 reader's envelope never
  // passes as v2, nor the reverse; a v3 one names any registry alg.
  if (version === 3) kem(body.alg)
  else if (body.alg !== (version === 2 ? ALG_HYBRID : 'ecdh-es')) throw new Error('this message names another algorithm')
  if (body.c !== key.conversation) throw new Error('this message belongs to another conversation')
  if (at.index !== undefined && key.indexOffsets !== null) {
    const offsets = [0, ...(key.indexOffsets ?? [])]
    if (!offsets.some((d) => body.i === at.index! + d)) throw new Error('this message was sealed at another place')
  }
  if (body.r !== undefined && at.role !== undefined && body.r !== at.role) {
    throw new Error('this message was sealed as another speaker')
  }
  const words = JSON.parse(dec.decode(await openBody(body, version, key))) as Partial<Words>
  return { plaintext: String(words.plaintext ?? ''), content: (words.content ?? {}) as Record<string, unknown> }
}

function openBody(body: { c: string; i: number; r?: string; alg: string } & Record<string, unknown>,
                  version: number, key: ConversationKey): Promise<Bytes> {
  const v1Info = messageInfo(body.c, body.i, body.r)
  const info = version === 3 ? v3Info(v1Info, body.alg) : bareInfo(body.alg, v1Info)
  return openEnvelope(envelopeOf(body), info, enc.encode(info), keyForEnvelope(key, body.alg, body.kid))
}

/** One stored row sealed again, for a key rotation: opened with the older key it names and
 *  sealed `cc3` to the CURRENT key (RSA-4096), keeping its conversation, place and speaker
 *  (`c`, `i`, `r`) and its plaintext byte for byte. canopy-web checks the header against the
 *  old one's (`key_rotation._checked_message`). */
export async function resealMessage(sealed: string, key: ConversationKey): Promise<string> {
  if (key.kty !== 'RSA') throw new Error('a conversation key is rotated to an RSA-4096 key')
  if (!isSealed(sealed)) throw new Error('not a sealed message')
  const version = sealed.startsWith(SEALED_V3_PREFIX) ? 3 : sealed.startsWith(SEALED_V2_PREFIX) ? 2 : 1
  const body = JSON.parse(dec.decode(unb64u(sealed.slice(SEALED_PREFIX.length)))) as
    { c: string; i: number; r?: string; alg: string } & Record<string, unknown>
  if (version !== 3 && body.alg !== (version === 2 ? ALG_HYBRID : 'ecdh-es')) throw new Error('this message names another algorithm')
  if (body.c !== key.conversation) throw new Error('this message belongs to another conversation')
  const raw = await openBody(body, version, key)
  try {
    return await sealRaw(raw, key, body.c, body.i, body.r)
  } finally {
    raw.fill(0)
  }
}

/** A message's plaintext sealed `cc3` (chat-v3 §3) to the RSA conversation key `key`. */
export async function sealRaw(plaintext: Uint8Array, key: { publicJwk: RsaJwk | Jwk }, c: string, i: number,
                              r?: string): Promise<string> {
  if (!isRsaJwk(key.publicJwk)) throw new Error('cc3 is written to an RSA-4096 conversation key')
  const info = v3Info(messageInfo(c, i, r), RSA_OAEP_4096)
  const env = await sealEnvelope(RSA_OAEP_4096, plaintext, key.publicJwk, info, enc.encode(info))
  return SEALED_V3_PREFIX + b64u(enc.encode(JSON.stringify({ c, i, ...(r ? { r } : {}), ...env })))
}

/** What a row reads as once opened: the words in place of the metadata columns
 *  (a client's own `client_id` kept, so the optimistic echo still matches). */
export function withWords<T extends { plaintext: string; content: Record<string, unknown> }>(row: T, words: Words): T {
  // Kept from the row, not its words: the server learns both only after sealing them.
  const { client_id: clientId, sent_back: sentBack } = row.content ?? {}
  return { ...row, plaintext: words.plaintext,
           content: { ...words.content, ...(clientId !== undefined ? { client_id: clientId } : {}),
                      ...(sentBack !== undefined ? { sent_back: sentBack } : {}) } }
}

/** A person a conversation key is wrapped to, as canopy-web names them
 *  (`GET …/participants/recipient`, `GET /my-vault-key`): their P-256 key and its
 *  thumbprint, their RSA-4096 key and its binding by the P-256 key when they have one, and
 *  the algs the policy lets a copy to a person be (`kem_algs`, preferred first). */
export interface KeyRecipient {
  user_id: number | string
  public_jwk: Jwk | RsaJwk | Record<string, unknown>
  jkt: string
  rsa_public_jwk?: RsaJwk | Readonly<Record<string, unknown>> | null
  rsa_kid?: string
  rsa_binding?: Readonly<Record<string, unknown>> | null
  kem_algs?: readonly string[]
}

/** A copy of a conversation key as this browser writes it: chat-v1's ecdh-es wrap, or
 *  chat-v3 §2's rsa-oaep-4096 one. */
export type RsaWrap = { alg: typeof RSA_OAEP_4096; kid: string; wk: string; n: string; ct: string }
export type ConversationWrap = EcdhWrap | RsaWrap

/** What a writer knows of `r` (`writers.kemFor` picks the alg; an RSA key counts only once
 *  its binding by `r`'s P-256 key verifies). */
export function recipientTarget(r: KeyRecipient): WriteTarget {
  const rsa = r.rsa_kid && r.rsa_public_jwk
    ? { rsa: { publicJwk: r.rsa_public_jwk as unknown as RsaJwk, kid: r.rsa_kid,
               ...(r.rsa_binding ? { binding: r.rsa_binding as Record<string, unknown> } : {}) } }
    : {}
  return { kind: 'member', target: String(r.user_id), publicJwk: r.public_jwk as Jwk, ...rsa,
           ...(r.kem_algs?.length ? { kemAlgs: r.kem_algs } : {}) }
}

/** A conversation key's private half (`scalar`: a P-256 scalar or an RSA key's PKCS#8)
 *  wrapped to `r`: "rsa-oaep-4096" to their RSA key (chat-v3 §2) when the policy and their
 *  keys allow, else chat-v1's "ecdh-es" to their P-256 key — never a downgrade
 *  (`writers.DowngradeRefused`). */
export async function wrapConversationKey(privateHalf: Uint8Array, conversation: string, r: KeyRecipient,
                                          opts: { ephemeral?: Ephemeral; nonce?: Uint8Array } = {}):
    Promise<ConversationWrap> {
  const t = recipientTarget(r)
  const v1 = wrapInfo(conversation, r.user_id)
  if ((await kemFor(t)) === RSA_OAEP_4096) {
    const info = bareInfo(RSA_OAEP_4096, v1)
    return (await sealEnvelope(RSA_OAEP_4096, privateHalf, t.rsa!.publicJwk, info, enc.encode(info), opts)) as RsaWrap
  }
  return wrapEcdhEs(privateHalf, r.public_jwk as PublicJwk, v1, opts)
}

/** The conversation key wrapped to someone you are adding (`POST …/participants`). */
export async function wrapForRecipient(key: ConversationKey, recipient: KeyRecipient,
                                       opts: { ephemeral?: Ephemeral; nonce?: Uint8Array } = {}):
    Promise<ConversationWrap & { recipient_jkt: string }> {
  const wrap = await wrapConversationKey(key.scalar, key.conversation, recipient, opts)
  return { ...wrap, recipient_jkt: recipient.jkt }
}

/** `SessionCreateIn.conversation_key`: a key pair this browser makes for a chat it starts,
 *  its private half wrapped to the starter's own vault key. If the chat is, or becomes,
 *  private its words are sealed to it, and canopy-web never sees the private half. */
export interface ConversationKeyOffer {
  conversation: string
  public_jwk: PublicJwk | RsaJwk
  wrap: ConversationWrap
  recipient_jkt: string
}

/** My vault key's public half, as `GET /my-vault-key` names it (with the keyset to open
 *  it, for the panel's frame, which has no browser session to read the vault with), my RSA
 *  key and the policy's algs (`KeyRecipient`), and what a new conversation key may be
 *  (`conversation_kem_algs`, preferred first). */
export interface MyVaultKey extends KeyRecipient {
  user_id: string
  keyset?: SealedKey['keyset']
  conversation_kem_algs?: readonly string[]
}

/** Why a new chat was not started: the vault key canopy-web named as yours is not one
 *  this browser can confirm is yours. Never answered by starting the chat anyway. */
export class VaultKeyRefused extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'VaultKeyRefused'
  }
}

export const DISPROVEN_SELF =
  'The vault key canopy names as yours is one this browser has already found is not yours, so this ' +
  'chat was not started. Someone may be trying to read your chats: tell your canopy admin.'
export const UNCONFIRMED_SELF =
  'Open your vault key in this browser once to start a chat here: its key is made for you, and ' +
  'this browser must first see that the vault key canopy names is yours.'

/**
 * The key pair for a chat this browser starts, wrapped to the starter's vault key. Only
 * its PUBLIC half is needed, so starting a chat — ordinary or private — never asks to
 * unlock anything:
 *
 *  - pinned here (`trust.checkSelf`) → used, silently;
 *  - already proven not yours by an unlock here → refused (`VaultKeyRefused`);
 *  - never seen here (a fresh browser, or the panel's frame), or changed since (you
 *    replaced your key elsewhere) → trusted on first use: wrapped to the key canopy names,
 *    and that key pinned here as UNCONFIRMED with the chat's id
 *    (`trust.trustSelfOnFirstUse`). The next time this browser opens the vault key for any
 *    reason, the key it actually holds is checked against it, and a mismatch is shown
 *    naming those chats (`trust.rememberSelf`, `useSealedConversation.warning`). So a
 *    substituted key is DETECTED at that unlock, not prevented
 *    (tenancy-sensitive-conversations.md § Sensitive conversations).
 */
export async function offerForNewChat(me: MyVaultKey): Promise<ConversationKeyOffer> {
  const thumb = await jkt(me.public_jwk as Jwk)
  if (thumb !== me.jkt) throw new VaultKeyRefused('Your vault key does not match its thumbprint, so this chat was not started.')
  const seen = checkSelf(me.user_id, thumb)
  if (seen === 'disproven') throw new VaultKeyRefused(DISPROVEN_SELF)
  const offer = await newConversationKey(me, { confirmed: true })
  if (seen !== 'pinned' || isUnconfirmed(me.user_id)) trustSelfOnFirstUse(me.user_id, thumb, offer.conversation)
  // The next chat started in this tab finds its RSA key already made.
  if (isRsaJwk(offer.public_jwk)) warmRsaConversationKey()
  return offer
}

/**
 * A new conversation key, made here. Refuses (throws) when the vault key the server
 * names is not the one this browser knows is yours (`trust.checkSelf`): wrapping to a
 * substituted key would hand the conversation to whoever holds it.
 */
export async function newConversationKey(me: MyVaultKey,
                                         opts: { ephemeral?: Ephemeral; nonce?: Uint8Array; confirmed?: boolean } = {}):
    Promise<ConversationKeyOffer> {
  const mine = me.public_jwk as Jwk
  const thumb = await jkt(mine)
  if (thumb !== me.jkt) throw new VaultKeyRefused('your vault key does not match its thumbprint')
  const seen = checkSelf(me.user_id, thumb)
  if (seen === 'disproven') throw new VaultKeyRefused(DISPROVEN_SELF)
  // A key not confirmed here is used only on first use, recorded (`offerForNewChat`).
  if (seen !== 'pinned' && !opts.confirmed) throw new VaultKeyRefused(UNCONFIRMED_SELF)
  const conversation = globalThis.crypto.randomUUID()
  // chat-v3 §1: RSA-4096 when canopy-web's policy prefers it for a conversation; a
  // canopy-web that names no list predates RSA conversation keys: P-256.
  if (me.conversation_kem_algs?.[0] === RSA_OAEP_4096) {
    const pair = await takeRsaConversationKey()
    const wrap = await wrapConversationKey(pair.pkcs8, conversation, me, opts)
    pair.pkcs8.fill(0)
    return { conversation, public_jwk: pair.publicJwk, wrap, recipient_jkt: thumb }
  }
  const pair = await generateKeyPair()
  const wrap = await wrapConversationKey(pair.scalar, conversation, me, opts)
  pair.scalar.fill(0)
  return { conversation, public_jwk: pair.publicJwk, wrap, recipient_jkt: thumb }
}

// An RSA-4096 key takes one to ten seconds to make in a browser: one is made ahead, per
// tab, so starting a chat usually finds it ready. Each is used once.
let spare: Promise<RsaKey> | null = null

function makeSpare(): Promise<RsaKey> {
  const made = generateRsaKey()
  made.catch(() => {
    if (spare === made) spare = null
  })
  return made
}

/** Start making the next RSA conversation key now (a page about to start a chat). */
export function warmRsaConversationKey(): void {
  if (!spare) spare = makeSpare()
}

/** A fresh RSA-4096 key for a new conversation: the one made ahead, else one made now. */
export async function takeRsaConversationKey(): Promise<RsaKey> {
  const mine = spare ?? makeSpare()
  spare = null
  return mine
}
