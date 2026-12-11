// A key rotation driven from this browser (vault/conversationRotation.ts) against an
// in-memory stand-in for canopy-web's routes (apps/canopy_sessions/key_rotation.py): the new
// key is RSA-4096 and wrapped to everyone listed, every row and file under the old key is
// re-sealed to it keeping its place, and an interrupted run is carried on. The new key is
// the chat-v3 vectors' (making one takes seconds).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import chatRaw from '../../../docs/vault/chat-v3/chat_v3_vectors.json?raw'
import type { KeyRotation, KeyRotationIn } from '@/api/chat'
import { rsaKeyFromPkcs8 } from './keysetV3'
import { RSA_OAEP_4096, unwrapKey, type Envelope } from './registry'
import { continueRotation, rotateKey, type RotationApi } from './conversationRotation'
import { SEALED_PREFIX, messageInfo, openConversationKey, openSealed, wrapInfo } from './sealedChat'
import { openSealedBlob, openSealedName, sealAttachment } from './sealedFiles'
import { pinPerson } from './trust'
import { b64u, generateKeyPair, jkt, unb64u, wrapEcdhEs } from './zk'
import type { Unlocked } from './userKey'

const C = JSON.parse(chatRaw) as { inputs: Record<string, string> }
const enc = new TextEncoder()
const CONV = 'conv-1'

beforeEach(() => {
  const store = new Map<string, string>()
  vi.stubGlobal('window', { localStorage: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  } })
})
afterEach(() => vi.unstubAllGlobals())

/** A conversation keyed P-256, its owner (7) and bo (9), two rows and one file, and the
 *  routes a rotation calls, kept in memory as canopy-web keeps them. */
async function world() {
  const conv = await generateKeyPair()
  const ada = await generateKeyPair()
  const bo = await generateKeyPair()
  const rows = new Map<number, { turn_index: number; role: string; sealed: string }>()
  for (const [id, i, role, text] of [[1, 0, 'user', 'Amina?'], [2, 10, 'assistant', 'Amina, HIV+']] as const) {
    const words = enc.encode(JSON.stringify({ content: {}, plaintext: text }))
    const env = await wrapEcdhEs(words, conv.publicJwk, messageInfo(CONV, i, role))
    rows.set(id, { turn_index: i, role, sealed: SEALED_PREFIX + b64u(enc.encode(JSON.stringify({ c: CONV, i, r: role, ...env }))) })
  }
  const at = { id: 'f1', uploadedBy: 7 }
  const file = await sealAttachment({ conversation: CONV, public_jwk: conv.publicJwk }, at,
                                    { name: 'scan.png', type: 'image/png', bytes: enc.encode('pixels') })
  const files = new Map([[at.id, { sealed_name: file.sealedName, blob: file.blob }]])
  const keys: { version: number; public_jwk: Record<string, unknown>; wraps: Record<string, unknown> }[] = [
    { version: 1, public_jwk: conv.publicJwk as unknown as Record<string, unknown>, wraps: {
      7: await wrapEcdhEs(conv.scalar, ada.publicJwk, wrapInfo(CONV, 7)),
      9: await wrapEcdhEs(conv.scalar, bo.publicJwk, wrapInfo(CONV, 9)) } },
  ]
  const isNew = (sealed: string) => {
    const body = JSON.parse(new TextDecoder().decode(unb64u(sealed.slice(4))))
    return keys.length > 1 && body.alg === RSA_OAEP_4096 && body.kid === (keys.at(-1) as unknown as { kid: string }).kid
  }
  let cut = Infinity  // how many re-seals the "network" lets through, to interrupt a run
  const recipients = [
    { user_id: 7, email: 'ada@x', public_jwk: ada.publicJwk, jkt: await jkt(ada.publicJwk), kem_algs: ['ecdh-es'] },
    { user_id: 9, email: 'bo@x', public_jwk: bo.publicJwk, jkt: await jkt(bo.publicJwk), kem_algs: ['ecdh-es'] },
  ]
  const state = (): KeyRotation => {
    const oldRows = [...rows].filter(([, r]) => !isNew(r.sealed))
    const oldFiles = [...files].filter(([, f]) => !isNew(f.sealed_name))
    if (keys.length > 1 && !oldRows.length && !oldFiles.length) keys.splice(0, keys.length - 1)
    return {
      version: keys.at(-1)!.version, pending: keys.length > 1, versions: [],
      messages_left: keys.length > 1 ? oldRows.length : 0, attachments_left: keys.length > 1 ? oldFiles.length : 0,
      messages: keys.length > 1 ? oldRows.map(([id, r]) => ({ id, ...r })) : [],
      attachments: keys.length > 1 ? oldFiles.map(([id, f]) => ({ id, uploaded_by: 7, sealed_name: f.sealed_name,
                                                                   blob_url: '' })) : [],
      recipients,
    } as unknown as KeyRotation
  }
  const api: RotationApi = {
    state: async () => state(),
    rotate: async (_id, body: KeyRotationIn) => {
      const pub = body.public_jwk as Record<string, unknown>
      const kid = (await rsaKeyFromPkcs8(unb64u(C.inputs.conversation_pkcs8_b64u))).kid
      keys.push({ version: keys.length + 1, public_jwk: pub, wraps: Object.fromEntries(
        body.wraps.map((w) => [w.user_id, w.wrap])), ...{ kid } })
      return state()
    },
    resealMessages: async (_id, msgs) => {
      let resealed = 0
      for (const m of msgs) {
        if (cut-- <= 0) throw new Error('the network went away')
        rows.get(m.id)!.sealed = m.sealed
        resealed++
      }
      return { resealed, skipped: 0, finished: !state().pending }
    },
    fetchBlob: async (id) => files.get(id)!.blob,
    resealAttachment: async (_id, fid, sealedName, blob) => {
      files.set(fid, { sealed_name: sealedName, blob: blob as Uint8Array<ArrayBuffer> })
      return { resealed: 1, skipped: 0, finished: !state().pending }
    },
  }
  const me = (userId: string, pair: typeof ada) =>
    ({ userId, privateKey: pair.privateKey, publicJwk: pair.publicJwk, scalar: pair.scalar }) as unknown as Unlocked
  const sealedKeyFor = (uid: 7 | 9) => ({
    conversation: CONV, version: keys.at(-1)!.version, public_jwk: keys.at(-1)!.public_jwk,
    wrap: keys.at(-1)!.wraps[uid] as Envelope, current: true,
    previous: keys.slice(0, -1).map((k) => ({ version: k.version, public_jwk: k.public_jwk, wrap: k.wraps[uid] as Envelope })),
  })
  return { rows, files, keys, api, at, ada: me('7', ada), bo: me('9', bo), recipients, sealedKeyFor,
           interrupt: (n: number) => { cut = n } }
}

const makeKey = () => rsaKeyFromPkcs8(unb64u(C.inputs.conversation_pkcs8_b64u))

describe('rotating a conversation key from this browser', () => {
  it('wraps a new RSA-4096 key to everyone listed and re-seals every row and file to it', async () => {
    const w = await world()
    for (const r of w.recipients) pinPerson(r.user_id, r.jkt, r.email)
    const before = [...w.rows.values()].map((r) => r.sealed)
    const done = await rotateKey('s1', w.sealedKeyFor(7), async () => w.ada, async () => true,
                                 { api: w.api, makeKey })
    expect(done).toEqual({ messagesLeft: 0, attachmentsLeft: 0, finished: true })
    expect(w.keys.map((k) => k.version)).toEqual([2])
    // bo opens the new key with his own copy, and reads every re-sealed row at its place.
    const bo = await openConversationKey(w.sealedKeyFor(9), w.bo)
    expect(bo.kty).toBe('RSA')
    for (const [, r] of w.rows) {
      expect(r.sealed.startsWith('cc3:')).toBe(true)
      expect((await openSealed(r.sealed, bo, { index: r.turn_index, role: r.role })).plaintext).toMatch(/Amina/)
    }
    expect(before.every((s) => s.startsWith('cc1:'))).toBe(true)
    const f = w.files.get('f1')!
    expect(f.sealed_name.startsWith('cf3:')).toBe(true)
    const meta = await openSealedName(f.sealed_name, bo, w.at)
    expect(new TextDecoder().decode(await openSealedBlob(f.blob, bo, w.at, meta))).toBe('pixels')
    // The new key's private half went only to the people listed, as its PKCS#8.
    const raw = await unwrapKey(w.keys[0].wraps[9] as Envelope, w.bo, wrapInfo(CONV, 9))
    expect(raw.length).toBeGreaterThan(2000)
  })

  it('asks before wrapping to someone this browser has not pinned, and stops on a no', async () => {
    const w = await world()
    const asked: string[] = []
    await expect(rotateKey('s1', w.sealedKeyFor(7), async () => w.ada,
      async ({ email }) => { asked.push(email); return false }, { api: w.api, makeKey }))
      .rejects.toThrow(/Not rotated/)
    expect(asked).toEqual(['ada@x'])
    expect(w.keys).toHaveLength(1)
  })

  it('an interrupted re-seal is carried on by the next browser holding both keys', async () => {
    const w = await world()
    for (const r of w.recipients) pinPerson(r.user_id, r.jkt, r.email)
    w.interrupt(1)
    await expect(rotateKey('s1', w.sealedKeyFor(7), async () => w.ada, async () => true, { api: w.api, makeKey }))
      .rejects.toThrow(/network/)
    expect(w.keys.map((k) => k.version)).toEqual([1, 2])
    w.interrupt(Infinity)
    // bo's browser opens the conversation: both keys, and carries the rest.
    const bo = await openConversationKey(w.sealedKeyFor(9), w.bo)
    expect(bo.previous).toHaveLength(1)
    expect(await continueRotation('s1', bo, { api: w.api })).toMatchObject({ finished: true })
    expect([...w.rows.values()].every((r) => r.sealed.startsWith('cc3:'))).toBe(true)
  })
})
