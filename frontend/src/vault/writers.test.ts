// Writers choose the algorithm per recipient (docs/design/crypto-agility.md § Mixed recipient
// sets): RSA to a recipient with a usable RSA key when its policy list prefers it, never P-256
// to one once it has one (the downgrade guard), zks3 only when every machine reads zk-v3.
import { describe, expect, it } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import { bindRsaKey, rsaKeyFromPkcs8 } from './keysetV3'
import { openSealedValue, unwrapKey, type RsaJwk } from './registry'
import { DowngradeRefused, kemFor, sealTo, wrapKeyTo, type WriteTarget } from './writers'
import { deviceInfo, generateKeyPair, jkt, memberInfo, openSealedValue as openZks1, unb64u } from './zk'

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const V = JSON.parse(zkRaw) as { inputs: Record<string, any> }
const I = V.inputs
const BOTH = ['rsa-oaep-4096', 'ecdh-es']
const AGENT = '42'

async function person(userId: string) {
  const ec = await generateKeyPair()
  const rsa = await rsaKeyFromPkcs8(unb64u(I.rsa_user_pkcs8_b64u))
  const binding = await bindRsaKey(ec.scalar, ec.publicJwk, userId, rsa.kid)
  const target: WriteTarget = { kind: 'member', target: userId, publicJwk: ec.publicJwk,
                                rsa: { publicJwk: rsa.publicJwk, kid: rsa.kid, binding: binding as unknown as Record<string, unknown> },
                                kemAlgs: BOTH }
  return { ec, rsa, target, me: { privateKey: ec.privateKey, publicJwk: ec.publicJwk, rsa } }
}

async function machine(readsV3: boolean, withRsa = false) {
  const ec = await generateKeyPair()
  const ecdhJkt = await jkt(ec.publicJwk)
  const rsa = withRsa ? await rsaKeyFromPkcs8(unb64u(I.rsa_device_pkcs8_b64u)) : null
  const target: WriteTarget = { kind: 'device', target: ecdhJkt, publicJwk: ec.publicJwk, kemAlgs: BOTH, readsV3,
                                ...(rsa ? { rsa: { publicJwk: rsa.publicJwk as RsaJwk, kid: rsa.kid } } : {}) }
  return { ec, ecdhJkt, rsa, target }
}

describe('kemFor', () => {
  it('RSA to a person whose binding verifies; P-256 to one without an RSA key', async () => {
    const jj = await person('7')
    expect(await kemFor(jj.target)).toBe('rsa-oaep-4096')
    const plain = { ...jj.target, rsa: undefined }
    expect(await kemFor(plain)).toBe('ecdh-es')
  })

  it('a binding that does not verify leaves the RSA key unused, and then P-256 is no downgrade', async () => {
    const jj = await person('7')
    const forged = { ...jj.target, rsa: { ...jj.target.rsa!, binding: { sig_alg: 'es256', by_kid: 'x', sig: 'y' } } }
    expect(await kemFor(forged)).toBe('ecdh-es')
  })

  it('never falls back to P-256 for a recipient with a usable RSA key', async () => {
    const jj = await person('7')
    await expect(kemFor({ ...jj.target, kemAlgs: ['ecdh-es'] })).rejects.toBeInstanceOf(DowngradeRefused)
  })

  it('a canopy-web that names no policy list gets P-256, as before', async () => {
    const jj = await person('7')
    expect(await kemFor({ ...jj.target, kemAlgs: undefined })).toBe('ecdh-es')
  })
})

describe('wrapKeyTo', () => {
  it('wraps a vault key to a person\'s RSA key, opened by their unlocked keys', async () => {
    const jj = await person('7')
    const vk = new Uint8Array(32).fill(5)
    const wrap = await wrapKeyTo(vk, jj.target, () => memberInfo(AGENT, 1, '7'), '')
    expect(wrap.alg).toBe('rsa-oaep-4096')
    expect(Array.from(await unwrapKey(wrap as never, jj.me, memberInfo(AGENT, 1, '7')))).toEqual(Array.from(vk))
  })

  it('wraps to a machine\'s RSA key under its kid, and to a P-256 machine as before', async () => {
    const box = await machine(true, true)
    const vk = new Uint8Array(32).fill(6)
    const wrap = await wrapKeyTo(vk, box.target, (name) => deviceInfo(AGENT, 1, name), box.ecdhJkt)
    expect(wrap.alg).toBe('rsa-oaep-4096')
    expect(wrap.kid).toBe(box.rsa!.kid)
    const opened = await unwrapKey(wrap as never, { kty: 'RSA', privateKey: box.rsa!.privateKey, publicJwk: box.rsa!.publicJwk },
      deviceInfo(AGENT, 1, box.rsa!.kid))
    expect(Array.from(opened)).toEqual(Array.from(vk))
    const old = await machine(false)
    const ecWrap = await wrapKeyTo(vk, old.target, (name) => deviceInfo(AGENT, 1, name), old.ecdhJkt)
    expect(ecWrap.alg).toBe('ecdh-es')
  })
})

describe('sealTo', () => {
  it('zks3 with an alg per entry when every machine reads zk-v3: each reader opens its own', async () => {
    const jj = await person('7')
    const box = await machine(true)
    const value = await sealTo('the-token', AGENT, 'gog-token', 1, [jj.target, box.target])
    expect(value.startsWith('zks3:')).toBe(true)
    const body = JSON.parse(new TextDecoder().decode(unb64u(value.slice(5)))) as { r: { kind: string; alg: string }[] }
    expect(body.r.map((e) => `${e.kind}:${e.alg}`)).toEqual(['member:rsa-oaep-4096', 'device:ecdh-es'])
    expect(await openSealedValue(value, AGENT, 'gog-token', 'member', '7', jj.me)).toBe('the-token')
    expect(await openSealedValue(value, AGENT, 'gog-token', 'device', box.ecdhJkt,
      { privateKey: box.ec.privateKey, publicJwk: box.ec.publicJwk })).toBe('the-token')
  })

  it('a machine named by its RSA kid when its RSA key is used', async () => {
    const box = await machine(true, true)
    const value = await sealTo('t', AGENT, 'n', 1, [box.target])
    const body = JSON.parse(new TextDecoder().decode(unb64u(value.slice(5)))) as { r: { target: string }[] }
    expect(body.r[0].target).toBe(box.rsa!.kid)
  })

  it('stays zks1 when a machine among the readers cannot read zks3', async () => {
    const jj = await person('7')
    const old = await machine(false)
    const value = await sealTo('the-token', AGENT, 'gog-token', 1, [jj.target, old.target])
    expect(value.startsWith('zks1:')).toBe(true)
    expect(await openZks1(value, AGENT, 'gog-token', 'device', old.ecdhJkt, old.ec.privateKey)).toBe('the-token')
  })

  it('stays zks1 when nobody holds an RSA key', async () => {
    const box = await machine(true)
    expect((await sealTo('t', AGENT, 'n', 1, [box.target])).startsWith('zks1:')).toBe(true)
  })
})
