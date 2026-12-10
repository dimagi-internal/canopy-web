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
 * checked by `registry.test.ts`) is READ here: a `cc3:` envelope names its alg from the
 * registry (./registry.ts) — "rsa-oaep-4096" for an RSA-4096 conversation key — and a
 * wrap's alg follows the reader's vault key. Every envelope and wrap is opened through
 * the registry, by its own alg. Nothing here writes v3 yet.
 *
 * Nothing here sends a key anywhere: what leaves is a NEW wrap — for someone you add,
 * or of a conversation key this browser made for a chat it starts — which only that
 * person's vault key opens.
 */
import type { Unlocked } from './operations'
import { checkSelf, isUnconfirmed, trustSelfOnFirstUse } from './trust'
import {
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
  bareInfo,
  checkRsaJwk,
  envelopeOf,
  importRsaOaepPrivate,
  isRsaJwk,
  kem,
  openEnvelope,
  unwrapKey,
  v3Info,
  type Envelope,
  type RsaJwk,
} from './registry'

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
  public_jwk: Jwk | Record<string, unknown>
  wrap: VaultWrap | Envelope | null
  recipient_jkt?: string
  current?: boolean
  keyset?: { user_id: string; prf_input: string; exists?: boolean; public_jwk: Record<string, unknown>;
             seals: Record<string, unknown>[] } | null
  /** A fork's copied rows sit this far below the index their envelope names; null
   *  for a fork made before that was recorded (then only the conversation is checked). */
  index_offsets?: number[] | null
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
} & ({ kty?: 'EC'; publicJwk: Jwk } | { kty: 'RSA'; publicJwk: RsaJwk })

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

/** Unwrap your copy of the conversation key with your unlocked vault key. */
export async function openConversationKey(key: SealedKey, me: Unlocked): Promise<ConversationKey> {
  if (!key.wrap) throw new Error('You have not been given a key to this conversation.')
  const raw = await unwrapKey(key.wrap as unknown as Envelope, me, wrapInfo(key.conversation, me.userId))
  const offsets = key.index_offsets === undefined ? [] : key.index_offsets
  if (isRsaJwk(key.public_jwk)) {
    // chat-v3 §1: an RSA-4096 conversation key, wrapped as its PKCS#8.
    const publicJwk = checkRsaJwk(key.public_jwk)
    const extractable = await crypto.subtle.importKey('pkcs8', raw as Bytes, { name: 'RSA-OAEP', hash: 'SHA-256' },
      true, ['decrypt'])
    const held = await crypto.subtle.exportKey('jwk', extractable)
    if (held.n !== publicJwk.n || held.e !== publicJwk.e) throw new Error('This conversation key is not this conversation\'s.')
    return { conversation: key.conversation, kty: 'RSA', privateKey: await importRsaOaepPrivate(raw), publicJwk,
             scalar: raw, indexOffsets: offsets }
  }
  // 32 bytes: a P-256 conversation key. 96 (only in a hybrid wrap): its scalar and ML-KEM seed.
  if (raw.length !== 32 && !(raw.length === 96 && key.wrap.alg === ALG_HYBRID)) {
    throw new Error('This conversation key is not a shape this browser can use.')
  }
  const scalar = raw.slice(0, 32)
  const kemSeed = raw.length === 96 ? raw.slice(32) : undefined
  raw.fill(0)
  const publicJwk = key.public_jwk as Jwk
  return { conversation: key.conversation, privateKey: await importPrivateScalar(scalar, publicJwk), publicJwk, scalar,
           ...(kemSeed ? { kemSeed } : {}), indexOffsets: offsets }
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
  const v1Info = messageInfo(body.c, body.i, body.r)
  const info = version === 3 ? v3Info(v1Info, body.alg) : bareInfo(body.alg, v1Info)
  const raw = await openEnvelope(envelopeOf(body), info, enc.encode(info), key)
  const words = JSON.parse(dec.decode(raw)) as Partial<Words>
  return { plaintext: String(words.plaintext ?? ''), content: (words.content ?? {}) as Record<string, unknown> }
}

/** What a row reads as once opened: the words in place of the metadata columns
 *  (a client's own `client_id` kept, so the optimistic echo still matches). */
export function withWords<T extends { plaintext: string; content: Record<string, unknown> }>(row: T, words: Words): T {
  const clientId = row.content?.client_id
  return { ...row, plaintext: words.plaintext,
           content: { ...words.content, ...(clientId !== undefined ? { client_id: clientId } : {}) } }
}

/** The conversation key wrapped to someone you are adding (`POST …/participants`). */
export async function wrapForRecipient(key: ConversationKey,
                                       recipient: { user_id: number | string; public_jwk: Jwk | Record<string, unknown>; jkt: string },
                                       opts: { ephemeral?: Ephemeral; nonce?: Uint8Array } = {}):
    Promise<EcdhWrap & { recipient_jkt: string }> {
  const wrap = await wrapEcdhEs(key.scalar, recipient.public_jwk as PublicJwk,
    wrapInfo(key.conversation, recipient.user_id), opts)
  return { ...wrap, recipient_jkt: recipient.jkt }
}

/** `SessionCreateIn.conversation_key`: a key pair this browser makes for a chat it starts,
 *  its private half wrapped to the starter's own vault key. If the chat is, or becomes,
 *  private its words are sealed to it, and canopy-web never sees the private half. */
export interface ConversationKeyOffer {
  conversation: string
  public_jwk: PublicJwk
  wrap: EcdhWrap
  recipient_jkt: string
}

/** My vault key's public half, as `GET /my-vault-key` names it (with the keyset to open
 *  it, for the panel's frame, which has no browser session to read the vault with). */
export interface MyVaultKey {
  user_id: string
  public_jwk: Jwk | Record<string, unknown>
  jkt: string
  keyset?: SealedKey['keyset']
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
  const pair = await generateKeyPair()
  const conversation = globalThis.crypto.randomUUID()
  const wrap = await wrapEcdhEs(pair.scalar, mine as PublicJwk, wrapInfo(conversation, me.user_id), opts)
  pair.scalar.fill(0)
  return { conversation, public_jwk: pair.publicJwk, wrap, recipient_jkt: thumb }
}
