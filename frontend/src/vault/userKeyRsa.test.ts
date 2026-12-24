// The person's RSA key at an unlock (docs/architecture/vault-crypto.md § A person's keys): a v3 seal
// or the stash gives it to the flow; a keyset without one makes it in the background, binds it
// and registers it with no touch; the opened v1 seal is re-sealed as v3 only while a step-up is
// in force (never by asking for one).
import { beforeEach, describe, expect, it, vi } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import type * as VaultApi from '@/api/vault'
import type * as PasskeysApi from '@/api/passkeys'
import type { VaultKeysetOut } from '@/api/vault'
import { sent } from '@/testing/vault'
import type { AnySeal, UserKeySeal } from './zk'
import type { RsaStash } from './keysetV3'
import { partial } from '@/testing/partial'

const api = { getKeyset: vi.fn<typeof VaultApi.getKeyset>(), putKeyset: vi.fn<typeof VaultApi.putKeyset>(), addRsaKey: vi.fn<typeof VaultApi.addRsaKey>(), reportVaultClient: vi.fn<typeof VaultApi.reportVaultClient>() }
vi.mock(import('@/api/vault'), async (orig) => ({ ...(await orig()), ...api }))
const passkeys = { getStepUpStatus: vi.fn<typeof PasskeysApi.getStepUpStatus>() }
vi.mock(import('@/api/passkeys'), async (orig) => ({ ...(await orig()), ...passkeys }))
const prf = { assertWithPrf: vi.fn() }
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('./prf')>()), ...prf }))
vi.mock('./trust', async (orig) => ({ ...(await orig<typeof import('./trust')>()), rememberSelf: () => Promise.resolve(null) }))

const { stepUpAndUnlock, unlockVaultKey } = await import('./userKey')
const v3 = await import('./keysetV3')
const zk = await import('./zk')

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const V = JSON.parse(zkRaw) as { inputs: Record<string, any>; outputs: Record<string, any> }
const I = V.inputs
const USER = '7'
const PRF = new Uint8Array(32).fill(9)
const U_PKCS8 = zk.unb64u(I.rsa_user_pkcs8_b64u)

async function keyset(over: Record<string, unknown> = {}) {
  const pair = await zk.generateKeyPair()
  return { pair, ks: { user_id: USER, prf_input: 'AA', exists: true, public_jwk: pair.publicJwk, passkeys: [],
                       test_key: false, rsa_kid: '', rsa_public_jwk: {}, rsa_binding: {}, rsa_stash: {}, ...over } }
}

beforeEach(() => {
  vi.clearAllMocks()
  prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: PRF })
  passkeys.getStepUpStatus.mockResolvedValue(partial({ active: false }))
})

describe('the RSA key at an unlock', () => {
  it('a v3 seal gives the flow the RSA key, and nothing is written', async () => {
    const { pair, ks } = await keyset({ rsa_kid: I.rsa_user_kid })
    const seal = await v3.newPrfSeal(pair.scalar, USER, 'cred-1', PRF, U_PKCS8)
    const me = await stepUpAndUnlock({ ...ks, seals: [seal] } as never)
    expect(me?.rsa?.kid).toBe(I.rsa_user_kid)
    await new Promise((r) => setTimeout(r, 20))
    expect(api.addRsaKey).not.toHaveBeenCalled()
    expect(api.putKeyset).not.toHaveBeenCalled()
  })

  it('a v1 seal reaches it through the stash, and is re-sealed as v3 in the step-up its touch made', async () => {
    const { pair, ks } = await keyset({ rsa_kid: I.rsa_user_kid })
    const seal = await zk.sealUserKey(pair.scalar, USER, 'cred-1', PRF)
    const stash = await v3.makeRsaStash(pair.scalar, U_PKCS8, USER, I.rsa_user_kid)
    const full = partial<VaultKeysetOut>({ ...ks, seals: [seal], rsa_stash: stash })
    api.getKeyset.mockResolvedValue(full)
    const me = await stepUpAndUnlock(full as never)
    expect(me?.rsa?.kid).toBe(I.rsa_user_kid)
    await vi.waitFor(() => expect(api.putKeyset).toHaveBeenCalled())
    const body = api.putKeyset.mock.calls[0][0]
    expect(body.seals[0].v).toBe(3)
    const { kek, info } = await v3.prfSealKek(sent<UserKeySeal>(body.seals[0]), USER, PRF)
    expect(zk.b64u((await v3.openWithKek(sent<AnySeal>(body.seals[0]), kek, info)).pkcs8!)).toBe(I.rsa_user_pkcs8_b64u)
    expect(passkeys.getStepUpStatus).not.toHaveBeenCalled()  // the unlock's own touch stepped up
  })

  it('a passphrase unlock never asks for a touch: with no step-up in force, the seal stays v1', async () => {
    const { pair, ks } = await keyset({ rsa_kid: I.rsa_user_kid })
    const sk = zk.randomBytes(16)
    const seal = await zk.sealUserKey2skd(pair.scalar, USER, 'orchid lantern 42 vapor', sk)
    const stash = await v3.makeRsaStash(pair.scalar, U_PKCS8, USER, I.rsa_user_kid)
    const me = await unlockVaultKey(async () => ({ method: 'passphrase', passphrase: 'orchid lantern 42 vapor',
                                                    secretKey: zk.secretKeyCode(sk) }),
                                    { ...ks, seals: [seal], rsa_stash: stash } as never)
    expect(me.rsa?.kid).toBe(I.rsa_user_kid)
    await vi.waitFor(() => expect(passkeys.getStepUpStatus).toHaveBeenCalled())
    expect(api.putKeyset).not.toHaveBeenCalled()
  })

  it('no RSA key yet: one is made, bound and registered in the background, with its stash', async () => {
    const { pair, ks } = await keyset()
    const seal = await zk.sealUserKey(pair.scalar, USER, 'cred-1', PRF)
    api.addRsaKey.mockResolvedValue(partial(ks))
    api.getKeyset.mockResolvedValue(partial({ ...ks, seals: [seal] }))
    const me = await stepUpAndUnlock({ ...ks, seals: [seal] } as never)
    expect(me?.rsa).toBeUndefined()  // this flow goes on with P-256; the next unlock has it
    await vi.waitFor(() => expect(api.addRsaKey).toHaveBeenCalled(), { timeout: 30_000 })
    const body = api.addRsaKey.mock.calls[0][0]
    const kid = await (await import('./registry')).kid(body.public_jwk)
    expect(await v3.verifyRsaBinding(USER, pair.publicJwk, body.public_jwk, body.binding)).toBe(true)
    const pkcs8 = await v3.openRsaStash(sent<RsaStash>(body.stash), pair.scalar, USER, kid)
    expect((await v3.rsaKeyFromPkcs8(pkcs8)).kid).toBe(kid)
    await vi.waitFor(() => expect(api.putKeyset).toHaveBeenCalled())
    expect(api.putKeyset.mock.calls[0][0].seals[0].v).toBe(3)
  }, 60_000)

  it('a canopy-web that does not name rsa_kid gets no RSA key registered', async () => {
    const { pair, ks } = await keyset()
    const seal = await zk.sealUserKey(pair.scalar, USER, 'cred-1', PRF)
    const old = { ...ks, seals: [seal] } as Record<string, unknown>
    delete old.rsa_kid
    await stepUpAndUnlock(old as never)
    await new Promise((r) => setTimeout(r, 50))
    expect(api.addRsaKey).not.toHaveBeenCalled()
  })
})
