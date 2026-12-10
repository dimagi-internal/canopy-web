// The algorithm registry and the RSA-4096 readers against the NORMATIVE vectors:
// docs/vault/zk-v3/zk_v3_vectors.json and docs/vault/chat-v3/chat_v3_vectors.json
// (zk_v3_reference.py, chat_v3_reference.py). RSA-OAEP and RSA-PSS are randomized and
// WebCrypto cannot fix the OAEP seed or the PSS salt, so every RSA output is checked from
// the DECRYPT / VERIFY side: the vectors' fixed private key opens the stored wk to the
// vector's secret, derives the vector's KEK byte for byte and opens the plaintext; the
// vector's signature verifies and stops verifying once a signed field changes. The
// browser's own writer is checked by round trip. P-256 entries use zk-v1's keys.
import { describe, expect, it } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import chatRaw from '../../../docs/vault/chat-v3/chat_v3_vectors.json?raw'
import zk1Raw from '../../../docs/vault/zk-v1/zk_v1_vectors.json?raw'
import {
  ECDH_ES,
  ECDH_ES_MLKEM1024,
  KEMS,
  RSA_OAEP_4096,
  bareInfo,
  checkRsaJwk,
  envelopeKek,
  envelopeOf,
  importRsaOaepPrivate,
  importRsaPssPrivate,
  kem,
  kid,
  openEnvelope,
  openSealedValue,
  sealEnvelope,
  sealInfoV3,
  signRsaPss,
  unwrapKey,
  v3Info,
  verify,
  verifyEndorsement,
  type Envelope,
  type OpenKey,
  type RsaJwk,
} from './registry'
import { bytesToHex, hexToBytes, importPrivateScalar, publicJwk, unb64u, type PublicJwk } from './zk'
import { isSealed, openConversationKey, openSealed, type ConversationKey } from './sealedChat'
import { openSealedBlob, openSealedName } from './sealedFiles'
import type { Unlocked } from './userKey'

type Jwk = { kty: string; crv: string; x: string; y: string }
const V = JSON.parse(zkRaw) as {
  inputs: Record<string, string> & { kv: number; rsa_device_private_jwk: JsonWebKey; rsa_user_private_jwk: JsonWebKey
                                     se_device_pub_jwk: Jwk; ec_user_pub_jwk: Jwk }
  outputs: Record<string, string> & { device_wrap: Envelope; member_wrap: Envelope
                                      endorsement_rsa: Record<string, unknown>; endorsement_es256: Record<string, unknown> }
}
const C = JSON.parse(chatRaw) as {
  inputs: Record<string, string> & { turn_index: number; user_private_jwk: JsonWebKey
                                     conversation_private_jwk: JsonWebKey; conversation_ec_pub_jwk: Jwk
                                     words: { plaintext: string; content: Record<string, unknown> }
                                     meta: { name: string; type: string; size: number } }
  outputs: Record<string, string> & { wrap: Envelope; wrap_of_ec_key: Envelope }
}
const V1 = JSON.parse(zk1Raw) as { inputs: Record<string, string> & { user_pub_jwk: Jwk; device_pub_jwk: Jwk }
                                   outputs: Record<string, string> & { endorsement: Record<string, string> } }
const I = V.inputs
const O = V.outputs
const enc = new TextEncoder()
const pub = (jwk: JsonWebKey): RsaJwk => ({ kty: 'RSA', n: jwk.n!, e: jwk.e! })

async function rsaKey(pkcs8: string, jwk: JsonWebKey): Promise<OpenKey> {
  return { kty: 'RSA', privateKey: await importRsaOaepPrivate(unb64u(pkcs8)), publicJwk: pub(jwk) }
}
const device = () => rsaKey(I.rsa_device_pkcs8_b64u, I.rsa_device_private_jwk)
const user = () => rsaKey(I.rsa_user_pkcs8_b64u, I.rsa_user_private_jwk)

async function ecKey(scalarHex: string, jwk: Jwk): Promise<OpenKey> {
  const p = publicJwk(jwk)
  return { privateKey: await importPrivateScalar(hexToBytes(scalarHex), p), publicJwk: p }
}

describe('the registry', () => {
  it('names every alg, and the hybrid is dormant', () => {
    expect(Object.keys(KEMS).sort()).toEqual([ECDH_ES, ECDH_ES_MLKEM1024, RSA_OAEP_4096].sort())
    expect(KEMS[ECDH_ES_MLKEM1024].status).toBe('dormant')
    expect(KEMS[RSA_OAEP_4096].status).toBe('preferred')
    expect(() => kem('rsa-oaep-2048')).toThrow(/unknown/)
    expect(() => kem(undefined)).toThrow(/unknown/)
  })

  it('makes the info strings every implementation derives under', () => {
    expect(O.device_wrap_info).toBe(`canopy-vault/v3/wrap-device|42|1|${I.rsa_device_kid}|rsa-oaep-4096`)
    expect(bareInfo(RSA_OAEP_4096, 'canopy-vault/v1/wrap-member|42|1|7')).toBe(O.member_wrap_info)
    expect(bareInfo(ECDH_ES, 'canopy-vault/v1/wrap-member|42|1|7')).toBe('canopy-vault/v1/wrap-member|42|1|7')
    expect(bareInfo(ECDH_ES_MLKEM1024, 'canopy-chat/v1/wrap|c|7')).toBe('canopy-chat/v2/wrap|c|7')
    expect(sealInfoV3('42', 'gog-token', 1, 'member', '7', RSA_OAEP_4096)).toBe(O.sealed_member_info)
    expect(() => v3Info('canopy-vault/v2/x', RSA_OAEP_4096)).toThrow()
  })

  it('names RSA keys by their RFC 7638 thumbprint, and takes only 4096-bit keys with e = 65537', async () => {
    expect(await kid(pub(I.rsa_device_private_jwk))).toBe(I.rsa_device_kid)
    expect(await kid(pub(I.rsa_user_private_jwk))).toBe(I.rsa_user_kid)
    expect(await kid(I.se_device_pub_jwk as PublicJwk)).toBe(I.se_device_kid)
    const u = pub(I.rsa_user_private_jwk)
    expect(() => checkRsaJwk({ ...u, n: u.n.slice(0, -200) })).toThrow(/4096/)
    expect(() => checkRsaJwk({ ...u, e: 'Aw' })).toThrow(/65537/)
  })
})

describe('zk-v3 vectors, from the decrypt side', () => {
  it('an RSA wrap of VK: the OAEP secret, the KEK and VK, byte for byte', async () => {
    const d = await device()
    const s = new Uint8Array(await crypto.subtle.decrypt({ name: 'RSA-OAEP' }, d.privateKey, unb64u(O.device_wrap.wk!)))
    expect(bytesToHex(s)).toBe(O.device_wrap_oaep_secret_hex)
    expect(bytesToHex(await envelopeKek(O.device_wrap, O.device_wrap_info, d))).toBe(O.device_wrap_kek_hex)
    const vk = await unwrapKey(O.device_wrap, d, `canopy-vault/v1/wrap-device|42|1|${I.rsa_device_kid}`)
    expect(bytesToHex(vk)).toBe(I.vk_hex)
    expect(bytesToHex(await unwrapKey(O.member_wrap, await user(), 'canopy-vault/v1/wrap-member|42|1|7'))).toBe(I.vk_hex)
  })

  it('opens only for its own key and binding', async () => {
    const info = 'canopy-vault/v1/wrap-device|42|1|' + I.rsa_device_kid
    await expect(unwrapKey(O.device_wrap, await user(), info)).rejects.toThrow(/another RSA key/)
    await expect(unwrapKey(O.device_wrap, await ecKey(I.se_device_priv_scalar_hex, I.se_device_pub_jwk), info))
      .rejects.toThrow(/kind of key/)
    await expect(unwrapKey(O.device_wrap, await device(), info.replace('|42|1|', '|42|2|'))).rejects.toThrow()
    await expect(unwrapKey({ ...O.device_wrap, ct: O.member_wrap.ct }, await device(), info)).rejects.toThrow()
    await expect(unwrapKey({ ...O.device_wrap, alg: 'rsa-oaep-2048' }, await device(), info)).rejects.toThrow(/unknown/)
  })

  it('a zks3 sealed to an RSA person and a Secure Enclave machine opens for each, by its entry\'s alg', async () => {
    const s = O.sealed_value
    expect(isZks(s)).toBe(true)
    expect(await openSealedValue(s, '42', 'gog-token', 'member', '7', await user())).toBe('minted-token')
    const se = await ecKey(I.se_device_priv_scalar_hex, I.se_device_pub_jwk)
    expect(await openSealedValue(s, '42', 'gog-token', 'device', I.se_device_kid, se)).toBe('minted-token')
    const body = JSON.parse(new TextDecoder().decode(unb64u(s.slice(5)))) as { r: Record<string, unknown>[] }
    expect(body.r.map((e) => e.alg)).toEqual([RSA_OAEP_4096, ECDH_ES])
    expect(bytesToHex(await envelopeKek(envelopeOf(body.r[0]), O.sealed_member_info, await user())))
      .toBe(O.sealed_member_kek_hex)
    await expect(openSealedValue(s, '43', 'gog-token', 'member', '7', await user())).rejects.toThrow()
    await expect(openSealedValue(s, '42', 'other', 'device', I.se_device_kid, se)).rejects.toThrow()
    await expect(openSealedValue(s, '42', 'gog-token', 'member', '7', await device())).rejects.toThrow()
    await expect(openSealedValue(s, '42', 'gog-token', 'member', '7', se)).rejects.toThrow(/kind of key/)
  })

  it('still opens zk-v1 values through the registry', async () => {
    const v1user = await ecKey(V1.inputs.user_priv_scalar_hex, V1.inputs.user_pub_jwk)
    expect(await openSealedValue(V1.outputs.sealed_value, '42', V1.inputs.sealed_name, 'member', '7', v1user))
      .toBe(V1.inputs.sealed_plaintext)
    const vk = await unwrapKey(JSON.parse(JSON.stringify(V1.outputs.member_wrap)) as Envelope, v1user,
      'canopy-vault/v1/wrap-member|42|1|7')
    expect(bytesToHex(vk)).toBe(V1.inputs.vk_hex)
  })

  it('the browser\'s own RSA writer round-trips (random OAEP, opened by the fixed key)', async () => {
    const info = 'canopy-vault/v3/wrap-member|42|9|7|rsa-oaep-4096'
    const env = await sealEnvelope(RSA_OAEP_4096, hexToBytes(I.vk_hex), pub(I.rsa_user_private_jwk), info,
      enc.encode(info))
    expect(env.kid).toBe(I.rsa_user_kid)
    expect(unb64u(env.wk!).length).toBe(512)
    expect(bytesToHex(await openEnvelope(env, info, enc.encode(info), await user()))).toBe(I.vk_hex)
    await expect(sealEnvelope(RSA_OAEP_4096, new Uint8Array(32), I.se_device_pub_jwk as PublicJwk, info,
      enc.encode(info))).rejects.toThrow(/cannot be made/)
  })
})

function isZks(s: string) {
  return s.startsWith('zks3:')
}

describe('endorsement v3', () => {
  const rsaUser = () => pub(I.rsa_user_private_jwk)

  it('verifies each signature alg through the registry', async () => {
    expect(await verifyEndorsement(O.endorsement_rsa, '42', rsaUser())).toBe(true)
    expect(await verifyEndorsement(O.endorsement_es256, '42', I.ec_user_pub_jwk as PublicJwk)).toBe(true)
    // zk-v1's endorsement, through the same entry point.
    expect(await verifyEndorsement(V1.outputs.endorsement, '42', V1.inputs.user_pub_jwk as PublicJwk)).toBe(true)
  })

  it('refuses a changed field, another agent, another key or another key type', async () => {
    for (const change of [{ key_kid: 'x' }, { target: 'x' }, { key_alg: ECDH_ES }, { sig_alg: 'es256' },
      { sig_alg: 'rsa-pss-2048' }, { kind: 'member' }, { by_kid: I.rsa_device_kid }]) {
      expect(await verifyEndorsement({ ...O.endorsement_rsa, ...change }, '42', rsaUser())).toBe(false)
    }
    expect(await verifyEndorsement(O.endorsement_rsa, '43', rsaUser())).toBe(false)
    expect(await verifyEndorsement(O.endorsement_rsa, '42', pub(I.rsa_device_private_jwk))).toBe(false)
    expect(await verifyEndorsement(O.endorsement_rsa, '42', I.ec_user_pub_jwk as PublicJwk)).toBe(false)
    expect(await verifyEndorsement(O.endorsement_es256, '42', rsaUser())).toBe(false)
  })

  it('a signature this browser makes (random PSS salt) verifies like the vector\'s', async () => {
    const key = await importRsaPssPrivate(unb64u(I.rsa_user_pkcs8_b64u))
    const sig = await signRsaPss(key, O.endorse_msg_rsa)
    expect(await verify('rsa-pss-4096', rsaUser(), sig, O.endorse_msg_rsa)).toBe(true)
    expect(await verify('rsa-pss-4096', rsaUser(), sig, O.endorse_msg_rsa + 'x')).toBe(false)
    expect(await verify('es256', rsaUser(), sig, O.endorse_msg_rsa)).toBe(false)
  })
})

describe('chat-v3 vectors, through the production readers', () => {
  const CI = C.inputs
  const CO = C.outputs
  const person = async () => ({ kty: 'RSA', userId: CI.user_id, ...(await rsaKey(CI.user_pkcs8_b64u, CI.user_private_jwk)) }) as
    unknown as Unlocked
  const at = { id: CI.attachment, uploadedBy: CI.user_id }

  async function rsaConversation(): Promise<ConversationKey> {
    return openConversationKey({ conversation: CI.conversation, public_jwk: pub(CI.conversation_private_jwk) as never,
                                 wrap: CO.wrap }, await person())
  }

  it('an RSA conversation key, wrapped RSA to an RSA person, opens to its PKCS#8', async () => {
    const key = await rsaConversation()
    expect(key.kty).toBe('RSA')
    expect(bytesToHex(key.scalar)).toBe(bytesToHex(unb64u(CI.conversation_pkcs8_b64u)))
    // The same wrap claimed for another conversation key does not open as it.
    await expect(openConversationKey({ conversation: CI.conversation, public_jwk: pub(CI.user_private_jwk) as never,
                                       wrap: CO.wrap }, await person())).rejects.toThrow(/not this conversation/)
  })

  it('cc3 messages open, at their own place only, and their KEK is the vector\'s', async () => {
    const key = await rsaConversation()
    expect(isSealed(CO.sealed)).toBe(true)
    expect(await openSealed(CO.sealed, key, { index: CI.turn_index })).toEqual(CI.words)
    expect(await openSealed(CO.sealed_with_role, key, { index: CI.turn_index, role: 'assistant' })).toEqual(CI.words)
    await expect(openSealed(CO.sealed, key, { index: CI.turn_index + 1 })).rejects.toThrow(/another place/)
    await expect(openSealed(CO.sealed_with_role, key, { role: 'user' })).rejects.toThrow(/another speaker/)
    await expect(openSealed('cc1:' + CO.sealed.slice(4), key)).rejects.toThrow(/another algorithm/)
    const body = JSON.parse(new TextDecoder().decode(unb64u(CO.sealed.slice(4)))) as Record<string, unknown>
    expect(bytesToHex(await envelopeKek(envelopeOf(body), CO.message_info, key))).toBe(CO.sealed_kek_hex)
  })

  it('an EC conversation key wrapped RSA, and a cc3 sealed ecdh-es to it', async () => {
    const key = await openConversationKey({ conversation: CI.conversation, public_jwk: CI.conversation_ec_pub_jwk,
                                            wrap: CO.wrap_of_ec_key }, await person())
    expect(bytesToHex(key.scalar)).toBe(CI.conversation_ec_priv_scalar_hex)
    expect(await openSealed(CO.sealed_ec, key, { index: CI.turn_index })).toEqual(CI.words)
  })

  it('cf3 / cfb3 files open for their own attachment only', async () => {
    const key = await rsaConversation()
    expect(await openSealedName(CO.sealed_name, key, at)).toEqual(CI.meta)
    const bytes = await openSealedBlob(unb64u(CO.blob_b64u), key, at, CI.meta)
    expect(bytesToHex(bytes)).toBe(bytesToHex(unb64u(CI.bytes_b64u)))
    await expect(openSealedName(CO.sealed_name, key, { ...at, id: 'another' })).rejects.toThrow()
    await expect(openSealedName('cf1:' + CO.sealed_name.slice(4), key, at)).rejects.toThrow(/another algorithm/)
    const blob = unb64u(CO.blob_b64u)
    blob[3] = 0x31 // "cfb1": a v3 header under a v1 magic
    await expect(openSealedBlob(blob, key, at, CI.meta)).rejects.toThrow()
  })
})
