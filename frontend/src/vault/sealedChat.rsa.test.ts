// chat-v3's writers in the browser (docs/vault/chat-v3/chat_v3_reference.py): a new
// conversation key is RSA-4096 when canopy-web's policy prefers it, a copy goes RSA to a
// person whose RSA key's binding verifies, files are sealed cf3 / cfb3 to an RSA key, and a
// rotated conversation's rows are re-sealed cc3 keeping their place. The RSA keys are the
// vectors' (making one takes seconds): `generateRsaKey` hands out the vectors' conversation key.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import chatRaw from '../../../docs/vault/chat-v3/chat_v3_vectors.json?raw'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import { bindRsaKey, rsaKeyFromPkcs8 } from './keysetV3'
import { RSA_OAEP_4096, unwrapKey, type Envelope } from './registry'
import {
  SEALED_PREFIX,
  keyForEnvelope,
  messageInfo,
  newConversationKey,
  openConversationKey,
  openSealed,
  resealMessage,
  rsaConversationKey,
  wrapForRecipient,
  wrapInfo,
  type ConversationKey,
} from './sealedChat'
import { openSealedBlob, openSealedName, resealAttachment, sealAttachment } from './sealedFiles'
import { pinPerson } from './trust'
import { b64u, bytesToHex, generateKeyPair, jkt, unb64u, wrapEcdhEs } from './zk'
import type { Unlocked } from './userKey'

const C = JSON.parse(chatRaw) as { inputs: Record<string, string> }
const Z = JSON.parse(zkRaw) as { inputs: Record<string, string> }
const CONV_PKCS8 = C.inputs.conversation_pkcs8_b64u
const enc = new TextEncoder()

vi.mock('./keysetV3', async (actual) => {
  const real = await actual<typeof import('./keysetV3')>()
  return { ...real, generateRsaKey: () => real.rsaKeyFromPkcs8(unb64u(CONV_PKCS8)) }
})

beforeEach(() => {
  const store = new Map<string, string>()
  // This browser's pins (trust.ts), fresh for each test.
  vi.stubGlobal('window', { localStorage: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  } })
})
afterEach(() => vi.unstubAllGlobals())

/** A person: a P-256 key, and an RSA key bound by it. */
async function person(userId: string, pkcs8 = Z.inputs.rsa_user_pkcs8_b64u) {
  const ec = await generateKeyPair()
  const rsa = await rsaKeyFromPkcs8(unb64u(pkcs8))
  const binding = await bindRsaKey(ec.scalar, ec.publicJwk, userId, rsa.kid)
  const thumb = await jkt(ec.publicJwk)
  const recipient = { user_id: userId, public_jwk: ec.publicJwk, jkt: thumb, rsa_public_jwk: rsa.publicJwk,
                      rsa_kid: rsa.kid, rsa_binding: binding as unknown as Record<string, unknown>,
                      kem_algs: [RSA_OAEP_4096, 'ecdh-es'] }
  const me = { userId, privateKey: ec.privateKey, publicJwk: ec.publicJwk, scalar: ec.scalar, rsa } as unknown as Unlocked
  return { ec, rsa, recipient, me }
}

async function ecConversation(): Promise<ConversationKey> {
  const pair = await generateKeyPair()
  return { conversation: 'conv-1', privateKey: pair.privateKey, publicJwk: pair.publicJwk, scalar: pair.scalar,
           version: 1 }
}

describe('a new chat\'s key', () => {
  it('is RSA-4096 when the policy prefers it, wrapped RSA to my bound RSA key', async () => {
    const ada = await person('7')
    pinPerson('7', ada.recipient.jkt, '')
    const offer = await newConversationKey({ ...ada.recipient, conversation_kem_algs: [RSA_OAEP_4096, 'ecdh-es'] })
    expect(offer.public_jwk).toMatchObject({ kty: 'RSA' })
    expect(offer.wrap.alg).toBe(RSA_OAEP_4096)
    expect((offer.wrap as Envelope).kid).toBe(ada.rsa.kid)
    expect(offer.recipient_jkt).toBe(ada.recipient.jkt)
    // My copy opens, with my RSA key, to the key pair's PKCS#8, which matches its public half.
    const key = await openConversationKey({ conversation: offer.conversation, public_jwk: offer.public_jwk,
                                            wrap: offer.wrap as Envelope }, ada.me)
    expect(key.kty).toBe('RSA')
    expect(bytesToHex(key.scalar)).toBe(bytesToHex(unb64u(CONV_PKCS8)))
  })

  it('goes ecdh-es to a starter with no RSA key, and P-256 when the policy says nothing', async () => {
    const ada = await person('8')
    const plain = { ...ada.recipient, rsa_public_jwk: null, rsa_kid: '', rsa_binding: null }
    pinPerson('8', ada.recipient.jkt, '')
    const offer = await newConversationKey({ ...plain, conversation_kem_algs: [RSA_OAEP_4096] })
    expect(offer.public_jwk).toMatchObject({ kty: 'RSA' })
    expect(offer.wrap.alg).toBe('ecdh-es')
    const older = await newConversationKey({ user_id: '8', public_jwk: ada.ec.publicJwk, jkt: ada.recipient.jkt })
    expect(older.public_jwk).toMatchObject({ kty: 'EC' })
  })
})

describe('a copy for someone added', () => {
  it('goes RSA to a person whose binding verifies, and opens with their RSA key', async () => {
    const key = await ecConversation()
    const bo = await person('9')
    const wrap = await wrapForRecipient(key, bo.recipient)
    expect(wrap.alg).toBe(RSA_OAEP_4096)
    const opened = await unwrapKey(wrap as Envelope, bo.me, wrapInfo('conv-1', '9'))
    expect(bytesToHex(opened)).toBe(bytesToHex(key.scalar))
  })

  it('an RSA conversation key travels as its PKCS#8', async () => {
    const rsa = await rsaKeyFromPkcs8(unb64u(CONV_PKCS8))
    const key = await rsaConversationKey('conv-1', rsa.pkcs8, rsa.publicJwk)
    const bo = await person('9')
    const opened = await openConversationKey({ conversation: 'conv-1', public_jwk: rsa.publicJwk,
                                               wrap: (await wrapForRecipient(key, bo.recipient)) as Envelope }, bo.me)
    expect(opened.kty === 'RSA' && opened.kid).toBe(rsa.kid)
  })
})

describe('files sealed to an RSA conversation key', () => {
  it('are cf3 / cfb3 and open for their own attachment', async () => {
    const rsa = await rsaKeyFromPkcs8(unb64u(CONV_PKCS8))
    const key = await rsaConversationKey('conv-1', rsa.pkcs8, rsa.publicJwk)
    const bytes = enc.encode('amina-pixels')
    const at = { id: 'a1', uploadedBy: 7 }
    const sealed = await sealAttachment({ conversation: 'conv-1', public_jwk: rsa.publicJwk }, at,
                                        { name: 'scan.png', type: 'image/png', bytes })
    expect(sealed.sealedName.startsWith('cf3:')).toBe(true)
    expect(new TextDecoder().decode(sealed.blob.slice(0, 4))).toBe('cfb3')
    const meta = await openSealedName(sealed.sealedName, key, at)
    expect(meta).toEqual({ name: 'scan.png', type: 'image/png', size: bytes.length })
    expect(new TextDecoder().decode(await openSealedBlob(sealed.blob, key, at, meta))).toBe('amina-pixels')
    await expect(openSealedName(sealed.sealedName, key, { id: 'a2', uploadedBy: 7 })).rejects.toThrow()
  })
})

describe('a rotated conversation', () => {
  it('re-seals a cc1 row to the new key as cc3, keeping its place, speaker and words', async () => {
    const old = await ecConversation()
    const words = { content: { text: 'Amina, HIV+' }, plaintext: 'Amina, HIV+' }
    const env = await wrapEcdhEs(enc.encode(JSON.stringify(words)), old.publicJwk as { x: string; y: string }, messageInfo('conv-1', 4, 'assistant'))
    const row = SEALED_PREFIX + b64u(enc.encode(JSON.stringify({ c: 'conv-1', i: 4, r: 'assistant', ...env })))
    const rsa = await rsaKeyFromPkcs8(unb64u(CONV_PKCS8))
    const next = { ...(await rsaConversationKey('conv-1', rsa.pkcs8, rsa.publicJwk, [], 2)), previous: [old] }
    const resealed = await resealMessage(row, next)
    expect(resealed.startsWith('cc3:')).toBe(true)
    const body = JSON.parse(new TextDecoder().decode(unb64u(resealed.slice(4))))
    expect([body.c, body.i, body.r, body.alg, body.kid]).toEqual(['conv-1', 4, 'assistant', RSA_OAEP_4096, rsa.kid])
    expect(await openSealed(resealed, next, { index: 4, role: 'assistant' })).toEqual(words)
    // The old row still opens through the same key, by its older version.
    expect(await openSealed(row, next, { index: 4, role: 'assistant' })).toEqual(words)
    expect(keyForEnvelope(next, 'ecdh-es')).toBe(old)
    expect(() => keyForEnvelope(next, RSA_OAEP_4096, 'another-kid')).toThrow()
  })

  it('re-seals a file to the new key, for the same attachment', async () => {
    const old = await ecConversation()
    const at = { id: 'a1', uploadedBy: 7 }
    const first = await sealAttachment({ conversation: 'conv-1', public_jwk: old.publicJwk }, at,
                                       { name: 'scan.png', type: 'image/png', bytes: enc.encode('pixels') })
    const rsa = await rsaKeyFromPkcs8(unb64u(CONV_PKCS8))
    const next = { ...(await rsaConversationKey('conv-1', rsa.pkcs8, rsa.publicJwk, [], 2)), previous: [old] }
    const again = await resealAttachment(first.sealedName, first.blob, next, at)
    expect(again.sealedName.startsWith('cf3:')).toBe(true)
    const meta = await openSealedName(again.sealedName, next, at)
    expect(new TextDecoder().decode(await openSealedBlob(again.blob, next, at, meta))).toBe('pixels')
  })
})
