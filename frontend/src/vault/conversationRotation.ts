/**
 * Rotating a private conversation's key, in this browser (apps/canopy_sessions/key_rotation.py).
 *
 * canopy-web holds no key that opens a private conversation, so a new key is made here and
 * the history is re-sealed here:
 *
 *  1. `rotateKey`: open your copy of the current key; make a new RSA-4096 key; wrap its
 *     private half (PKCS#8) to everyone who holds a copy of the current key and is still in
 *     the conversation (`recipients`), each once this browser trusts their vault key — the
 *     same rule as adding someone (`trust.trustPerson`) — and RSA to an RSA key whose
 *     binding verifies (`sealedChat.wrapConversationKey`); post it. canopy-web refuses a
 *     rotation that leaves someone out.
 *  2. `continueRotation`: page by page, open each row still sealed to the older key and
 *     seal it again (`cc3`, `cf3` / `cfb3`) to the new one; canopy-web checks each header
 *     and swaps it compare-and-swap. When nothing is left, it deletes the older key and every
 *     copy of it. Interrupted, the next browser in it holding both keys carries on.
 *
 * A person who left keeps their copy of the OLD key; once this is done that copy opens
 * nothing canopy-web still stores. What they already read, they keep.
 */
import {
  fetchSealedAttachment,
  keyRotation,
  resealAttachmentCopy,
  resealMessages,
  rotateConversationKey,
  type KeyRotation,
  type KeyRotationIn,
  type ResealResult,
} from '@/api/chat'
import type { Unlocked } from './operations'
import { generateRsaKey, type RsaKey } from './keysetV3'
import {
  openConversationKey,
  resealMessage,
  rsaConversationKey,
  wrapForRecipient,
  type ConversationKey,
  type KeyRecipient,
  type SealedKey,
} from './sealedChat'
import { resealAttachment } from './sealedFiles'
import { trustPerson, pinPerson, type PersonVerdict } from './trust'

/** Fired on `window` once this browser has started a rotation (`detail.sessionId`): a page
 *  showing the conversation re-reads its `sealed_key`, whose version moved on. */
export const ROTATED_EVENT = 'canopy:conversation-key-rotated'

/** The routes a rotation calls (the app's own; a test passes its stand-ins). */
export interface RotationApi {
  state: (sessionId: string) => Promise<KeyRotation>
  rotate: (sessionId: string, body: KeyRotationIn) => Promise<KeyRotation>
  resealMessages: (sessionId: string, messages: { id: number; sealed: string }[]) => Promise<ResealResult>
  fetchBlob: (attachmentId: string) => Promise<Uint8Array>
  resealAttachment: (sessionId: string, attachmentId: string, sealedName: string, blob: Uint8Array) =>
    Promise<ResealResult>
}

export const APP_ROTATION_API: RotationApi = {
  state: (id) => keyRotation(id),
  rotate: (id, body) => rotateConversationKey(id, body),
  resealMessages: (id, messages) => resealMessages(id, messages),
  fetchBlob: (attachmentId) => fetchSealedAttachment(attachmentId),
  resealAttachment: (id, attachmentId, sealedName, blob) => resealAttachmentCopy(id, attachmentId, sealedName, blob),
}

/** How far a re-seal got: what is left under an older key, and whether it is over. */
export interface RotationProgress { messagesLeft: number; attachmentsLeft: number; finished: boolean }

/** Asked before wrapping the new key to someone this browser has not pinned (or whose key
 *  changed): true to go on. */
export type ConfirmRecipient = (who: { email: string; verdict: PersonVerdict }) => Promise<boolean>

/**
 * Start a rotation from this browser and re-seal the history. `sealedKey` is your
 * `sealed_key`; `unlock` opens your vault key. Resolves when the re-seal is done (or stops
 * making progress, which `continueRotation` reports).
 */
export async function rotateKey(sessionId: string, sealedKey: SealedKey, unlock: () => Promise<Unlocked>,
                                confirm: ConfirmRecipient, opts: { api?: RotationApi;
                                  onProgress?: (p: RotationProgress) => void; makeKey?: () => Promise<RsaKey> } = {}):
    Promise<RotationProgress> {
  const api = opts.api ?? APP_ROTATION_API
  const me = await unlock()
  const current = await openConversationKey(sealedKey, me)
  const state = await api.state(sessionId)
  if (state.pending) return continueRotation(sessionId, current, { api, onProgress: opts.onProgress })
  const accepted: { userId: number; jkt: string; email: string }[] = []
  for (const r of state.recipients) {
    const verdict = await trustPerson(r)
    if (verdict.status === 'bad') throw new Error(`The vault key canopy named for ${r.email} does not match its fingerprint.`)
    if (verdict.status === 'new' || verdict.status === 'changed') {
      if (!(await confirm({ email: r.email, verdict }))) throw new Error('Not rotated — nothing was changed.')
      accepted.push({ userId: r.user_id, jkt: verdict.jkt, email: r.email })
    }
  }
  const made = await (opts.makeKey ?? generateRsaKey)()
  const next = await rsaConversationKey(current.conversation, made.pkcs8, made.publicJwk, current.indexOffsets,
                                        (sealedKey.version ?? 1) + 1)
  const wraps = await Promise.all(state.recipients.map(async (r) => {
    const { recipient_jkt, ...wrap } = await wrapForRecipient(next, r as KeyRecipient)
    return { user_id: r.user_id, wrap: { ...wrap, recipient_jkt } }
  }))
  await api.rotate(sessionId, { public_jwk: made.publicJwk, wraps } as unknown as KeyRotationIn)
  for (const a of accepted) pinPerson(a.userId, a.jkt, a.email)
  if (typeof window !== 'undefined') window.dispatchEvent?.(new CustomEvent(ROTATED_EVENT, { detail: { sessionId } }))
  const both: ConversationKey = { ...next, previous: [current, ...(current.previous ?? [])] }
  return continueRotation(sessionId, both, { api, onProgress: opts.onProgress })
}

/**
 * Re-seal, a page at a time, every row and sent file still under an older key to the
 * newest one. `key` is the conversation key as `openConversationKey` opened it: the newest
 * version with the older ones in `previous`. Rows this browser cannot open are left for
 * someone who can; it stops when a page makes no progress.
 */
export async function continueRotation(sessionId: string, key: ConversationKey,
                                       opts: { api?: RotationApi; onProgress?: (p: RotationProgress) => void } = {}):
    Promise<RotationProgress> {
  const api = opts.api ?? APP_ROTATION_API
  for (;;) {
    const state = await api.state(sessionId)
    const progress = { messagesLeft: state.messages_left, attachmentsLeft: state.attachments_left,
                       finished: !state.pending }
    opts.onProgress?.(progress)
    if (!state.pending) return progress
    if (key.kty !== 'RSA' || key.version !== state.version) {
      throw new Error('This browser does not hold the newest key of this conversation: reload and try again.')
    }
    let moved = 0
    const messages: { id: number; sealed: string }[] = []
    for (const m of state.messages) {
      try {
        messages.push({ id: m.id, sealed: await resealMessage(m.sealed, key) })
      } catch {
        // Sealed to a key this browser does not hold: someone else carries it.
      }
    }
    if (messages.length) {
      const done = await api.resealMessages(sessionId, messages)
      moved += done.resealed + done.skipped
    }
    for (const f of state.attachments) {
      try {
        const place = { id: String(f.id), uploadedBy: f.uploaded_by ?? '' }
        const sealed = await resealAttachment(f.sealed_name, await api.fetchBlob(String(f.id)), key, place)
        const done = await api.resealAttachment(sessionId, String(f.id), sealed.sealedName, sealed.blob)
        moved += done.resealed + done.skipped
      } catch {
        // As above: left for a browser that can open it.
      }
    }
    if (!moved) {
      return { messagesLeft: state.messages_left, attachmentsLeft: state.attachments_left, finished: false }
    }
  }
}

/** Your `sealed_key` says a rotation is unfinished (older versions are still kept). */
export const rotationPending = (key: SealedKey | null | undefined): boolean => !!key?.previous?.length

/** What the people panel says about where a rotation stands. */
export function progressText(p: RotationProgress): string {
  if (p.finished) return "Done: this conversation's key is new, and the old one is gone."
  const left = [p.messagesLeft ? `${p.messagesLeft} message${p.messagesLeft === 1 ? '' : 's'}` : '',
                p.attachmentsLeft ? `${p.attachmentsLeft} file${p.attachmentsLeft === 1 ? '' : 's'}` : '']
    .filter(Boolean).join(' and ')
  return `Re-sealing to the new key: ${left || 'nothing'} left.`
}
