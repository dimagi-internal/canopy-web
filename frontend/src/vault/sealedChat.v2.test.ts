// A sensitive conversation's v2 (hybrid post-quantum) formats, read in the browser,
// against docs/vault/chat-v2/chat_v2_vectors.json (chat_v2_reference.py): the
// conversation-key wrap, `cc2:` messages and `cf2:` / `cfb2` files. Each writer output
// is reproduced byte for byte from the fixed ephemerals, ML-KEM randomness and nonces,
// then opened through the production readers.
import { describe, expect, it } from 'vitest'
import raw from '../../../docs/vault/chat-v2/chat_v2_vectors.json?raw'
import type { Unlocked } from './userKey'
import { isSealed, openConversationKey, openSealed, type ConversationKey } from './sealedChat'
import { openSealedBlob, openSealedName } from './sealedFiles'
import {
  b64u,
  bytesToHex,
  concat,
  hexToBytes,
  importPrivateScalar,
  kemKeys,
  publicJwk,
  unb64u,
  wrapHybrid,
  type Ephemeral,
  type HybridWrap,
} from './zk'

type Jwk = { x: string; y: string }
const V = JSON.parse(raw) as {
  inputs: Record<string, string> & {
    turn_index: number; conversation_pub_jwk: Jwk; user_pub_jwk: Jwk
    words: { plaintext: string; content: Record<string, unknown> }
    meta: { name: string; type: string; size: number }
  }
  outputs: { wrap_info: string; message_info: string; wrap: HybridWrap; sealed: string; sealed_with_role: string
             sealed_name: string; blob_b64u: string }
}
const I = V.inputs
const O = V.outputs
const enc = new TextEncoder()
const convSeed = hexToBytes(I.conversation_mlkem_seed_hex)
const userSeed = hexToBytes(I.user_mlkem_seed_hex)

async function keyFromScalar(hex: string): Promise<Ephemeral> {
  const prefix = hexToBytes('308141020100301306072a8648ce3d020106082a8648ce3d030107042730250201010420')
  const der = new Uint8Array(prefix.length + 32)
  der.set(prefix)
  der.set(hexToBytes(hex), prefix.length)
  const k = await crypto.subtle.importKey('pkcs8', der, { name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits'])
  const pub = publicJwk(await crypto.subtle.exportKey('jwk', k))
  return { privateKey: await importPrivateScalar(hexToBytes(hex), pub), publicJwk: pub }
}

async function me(seed?: Uint8Array): Promise<Unlocked> {
  const u = await keyFromScalar(I.user_priv_scalar_hex)
  return { userId: I.user_id, privateKey: u.privateKey, publicJwk: u.publicJwk, ...(seed ? { kemSeed: seed } : {}) }
}

async function conversationKey(): Promise<ConversationKey> {
  return openConversationKey({ conversation: I.conversation, public_jwk: I.conversation_pub_jwk, wrap: O.wrap },
    await me(userSeed))
}

/** Python's json.dumps(sort_keys=True), compact. */
function sortedJson(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(sortedJson).join(',')}]`
  if (v && typeof v === 'object') {
    return `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${sortedJson((v as Record<string, unknown>)[k])}`).join(',')}}`
  }
  return JSON.stringify(v)
}

describe('chat v2 vectors', () => {
  it('the conversation-key wrap: byte for byte, and it opens to the scalar and the ML-KEM seed', async () => {
    const e = await keyFromScalar(I.ephemeral_wrap_scalar_hex)
    const plain = concat(hexToBytes(I.conversation_priv_scalar_hex), convSeed)
    const wrap = await wrapHybrid(plain, I.user_pub_jwk, kemKeys(userSeed).ek,
      `canopy-chat/v1/wrap|${I.conversation}|${I.user_id}`,
      { ephemeral: e, m: hexToBytes(I.encaps_m_wrap_hex), nonce: hexToBytes(I.nonce_wrap_hex) })
    expect(wrap).toEqual(O.wrap)
    const key = await conversationKey()
    expect(bytesToHex(key.scalar)).toBe(I.conversation_priv_scalar_hex)
    expect(bytesToHex(key.kemSeed!)).toBe(I.conversation_mlkem_seed_hex)
    // Without the person's post-quantum key it does not open, and says why.
    await expect(openConversationKey({ conversation: I.conversation, public_jwk: I.conversation_pub_jwk, wrap: O.wrap },
      await me())).rejects.toThrow(/post-quantum/)
    // Bound to its conversation and its person.
    await expect(openConversationKey({ conversation: 'another', public_jwk: I.conversation_pub_jwk, wrap: O.wrap },
      await me(userSeed))).rejects.toThrow()
  })

  it('cc2: byte for byte, with and without the speaker, and opened where it was sealed', async () => {
    const e = await keyFromScalar(I.ephemeral_message_scalar_hex)
    const ek = kemKeys(convSeed).ek
    const opts = { m: hexToBytes(I.encaps_m_message_hex), nonce: hexToBytes(I.nonce_message_hex) }
    const body = enc.encode(sortedJson(I.words))
    for (const [role, want] of [[undefined, O.sealed], ['assistant', O.sealed_with_role]] as const) {
      const info = `canopy-chat/v1/message|${I.conversation}|${I.turn_index}${role ? `|${role}` : ''}`
      const w = await wrapHybrid(body, I.conversation_pub_jwk, ek, info, { ...opts, ephemeral: e })
      const env = { c: I.conversation, i: I.turn_index, ...(role ? { r: role } : {}), ...w }
      expect('cc2:' + b64u(enc.encode(JSON.stringify(env)))).toBe(want)
    }
    expect(isSealed(O.sealed)).toBe(true)
    const key = await conversationKey()
    expect(await openSealed(O.sealed, key, { index: I.turn_index })).toEqual(I.words)
    expect(await openSealed(O.sealed_with_role, key, { index: I.turn_index, role: 'assistant' })).toEqual(I.words)
    await expect(openSealed(O.sealed_with_role, key, { index: I.turn_index, role: 'user' })).rejects.toThrow(/speaker/)
    await expect(openSealed(O.sealed, key, { index: I.turn_index + 1 })).rejects.toThrow(/another place/)
    await expect(openSealed(O.sealed, { ...key, conversation: 'other' })).rejects.toThrow(/another conversation/)
    // A v2 body under the v1 prefix is refused, never read as v1.
    await expect(openSealed('cc1:' + O.sealed.slice(4), key)).rejects.toThrow(/another algorithm/)
    // A classical conversation key (no ML-KEM seed) cannot read cc2.
    await expect(openSealed(O.sealed, { ...key, kemSeed: undefined })).rejects.toThrow(/post-quantum/)
  })

  it('cf2 and cfb2: byte for byte, and opened for their own attachment only', async () => {
    const ek = kemKeys(convSeed).ek
    const [c, a, u] = [I.conversation, I.attachment, I.user_id]
    const head = await wrapHybrid(enc.encode(JSON.stringify(I.meta)), I.conversation_pub_jwk, ek,
      `canopy-chat/v1/file-name|${c}|${a}|${u}`,
      { ephemeral: await keyFromScalar(I.ephemeral_name_scalar_hex), m: hexToBytes(I.encaps_m_name_hex),
        nonce: hexToBytes(I.nonce_wrap_hex) })
    expect('cf2:' + b64u(enc.encode(JSON.stringify({ c, a, u, ...head })))).toBe(O.sealed_name)

    const bytes = unb64u(I.bytes_b64u)
    const padded = new Uint8Array(4096)
    padded.set(bytes)
    const w = await wrapHybrid(padded, I.conversation_pub_jwk, ek, `canopy-chat/v1/file-bytes|${c}|${a}|${u}`,
      { ephemeral: await keyFromScalar(I.ephemeral_blob_scalar_hex), m: hexToBytes(I.encaps_m_blob_hex),
        nonce: hexToBytes(I.nonce_message_hex) })
    const header = enc.encode(JSON.stringify({ c, a, u, alg: w.alg, epk: w.epk, kct: w.kct, n: w.n }))
    const len = new Uint8Array(4)
    new DataView(len.buffer).setUint32(0, header.length)
    expect(b64u(concat(enc.encode('cfb2'), len, header, unb64u(w.ct)))).toBe(O.blob_b64u)

    const key = await conversationKey()
    const at = { id: a, uploadedBy: u }
    const meta = await openSealedName(O.sealed_name, key, at)
    expect(meta).toEqual(I.meta)
    const opened = await openSealedBlob(unb64u(O.blob_b64u), key, at, meta)
    expect(Array.from(opened)).toEqual(Array.from(bytes))
    await expect(openSealedName(O.sealed_name, key, { ...at, id: 'another' })).rejects.toThrow(/another attachment/)
    await expect(openSealedBlob(unb64u(O.blob_b64u), key, { ...at, uploadedBy: '8' }, meta)).rejects.toThrow(/someone else/)
    const altered = unb64u(O.blob_b64u)
    altered[altered.length - 1] ^= 1
    await expect(openSealedBlob(altered, key, at, meta)).rejects.toThrow()
    // A v2 header under the v1 magic, or a v2 name under the v1 prefix: refused.
    const v1magic = unb64u(O.blob_b64u)
    v1magic[3] = 0x31
    await expect(openSealedBlob(v1magic, key, at, meta)).rejects.toThrow()
    await expect(openSealedName('cf1:' + O.sealed_name.slice(4), key, at)).rejects.toThrow(/another algorithm/)
  })
})
