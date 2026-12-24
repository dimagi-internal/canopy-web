// @vitest-environment jsdom
// The 1Password browser extension returns its PRF result as a plain array of 32 numbers. Canopy read
// that as ZERO bytes and sealed vault keys with an empty secret; the real 32 bytes (1Password on
// Android, or any other browser) then could not open them. These pin the reading, the 32-byte rule,
// and the heal: an empty-PRF seal opens once and is re-sealed at once under the real output.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AnySeal, UserKeySeal } from './zk'
import type * as VaultApi from '@/api/vault'
import type { VaultKeysetOut } from '@/api/vault'
import { sent } from '@/testing/vault'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>(), putKeyset: vi.fn<typeof VaultApi.putKeyset>(), reportVaultClient: vi.fn<typeof VaultApi.reportVaultClient>() }))
vi.mock(import('@/api/vault'), async (orig) => ({ ...(await orig()), ...api }))
const prfMock = vi.hoisted(() => ({ assertWithPrf: vi.fn() }))
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('./prf')>()), ...prfMock }))

const zk = await import('./zk')
const { prfBytes } = await import('./prf')
const { unlockWithTouch } = await import('./userKey')
const { recoverVaultKey } = await import('./userKeySetup')

const USER = '7'
const CRED = 'cred-1'
const REAL = new Uint8Array(32).fill(9)

function memoryStorage(): Storage {
  const m = new Map<string, string>()
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, String(v)),
           removeItem: (k) => void m.delete(k), clear: () => m.clear(), key: (i) => [...m.keys()][i] ?? null,
           get length() { return m.size } }
}

/** A seal exactly as canopy made it from a misread (empty) PRF output. */
async function emptyPrfSeal(scalar: Uint8Array): Promise<UserKeySeal> {
  const salt = zk.randomBytes(16), nonce = zk.randomBytes(12), info = zk.userKeyInfo(USER, CRED)
  const kek = await zk.hkdf(new Uint8Array(0), salt, info)
  const ct = await zk.gcmEncrypt(kek, nonce, scalar, new TextEncoder().encode(info))
  return { alg: 'prf', cred: CRED, s: zk.b64u(salt), n: zk.b64u(nonce), ct: zk.b64u(ct) }
}

async function keysetWithEmptySeal() {
  const pair = await zk.generateKeyPair()
  const r = zk.randomBytes(32)
  const ks = partial<VaultKeysetOut>({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: pair.publicJwk,
               seals: [await emptyPrfSeal(pair.scalar), await zk.sealUserKeyRecovery(pair.scalar, USER, r)],
               passkeys: [{ credential_id: CRED, label: '1Password', prf_enabled: true, sealed: true }] })
  api.getKeyset.mockResolvedValue(ks)
  api.putKeyset.mockImplementation(async (b) => ({ ...ks, ...b }))
  return { ks, pair, code: zk.recoveryCode(r) }
}

beforeEach(() => {
  Object.defineProperty(window, 'localStorage', { value: memoryStorage(), configurable: true })
})
afterEach(() => vi.clearAllMocks())

describe('prfBytes', () => {
  it('reads the plain array of 32 numbers the 1Password extension returns', () => {
    expect(Array.from(prfBytes(Array.from(REAL))!)).toEqual(Array.from(REAL))
  })
  it('reads an ArrayBuffer and a view of one', () => {
    expect(prfBytes(REAL.slice().buffer)!.length).toBe(32)
    const big = new Uint8Array(40); big.set(REAL, 4)
    expect(Array.from(prfBytes(big.subarray(4, 36))!)).toEqual(Array.from(REAL))
  })
  it('refuses anything that is not exactly 32 bytes', () => {
    expect(prfBytes(undefined)).toBeNull()
    expect(prfBytes([])).toBeNull()
    expect(prfBytes(new Uint8Array(16))).toBeNull()
    expect(prfBytes(Array(32).fill(256))).toBeNull()
    expect(prfBytes({ length: 32 })).toBeNull()
  })
})

describe('a passkey seal is never keyed by anything but 32 bytes', () => {
  it('sealUserKey and openUserKey refuse an empty PRF output', async () => {
    const pair = await zk.generateKeyPair()
    await expect(zk.sealUserKey(pair.scalar, USER, CRED, new Uint8Array(0))).rejects.toThrow(/32 bytes/)
    await expect(zk.openUserKey(await emptyPrfSeal(pair.scalar), USER, new Uint8Array(0))).rejects.toThrow(/32 bytes/)
  })
})

describe('an empty-PRF seal heals on unlock', () => {
  it('opens with the real output and is re-sealed under it', async () => {
    const { ks, pair } = await keysetWithEmptySeal()
    const me = await unlockWithTouch(ks as never, { cred: CRED, prf: REAL })
    expect(Array.from(me!.scalar!)).toEqual(Array.from(pair.scalar))
    const seals = sent<AnySeal[]>(api.putKeyset.mock.calls[0][0].seals)
    const healed = seals.find((s) => s.alg === 'prf') as UserKeySeal
    expect(Array.from(await zk.openUserKey(healed, USER, REAL))).toEqual(Array.from(pair.scalar))
    await expect(zk.openEmptyPrfSeal(healed, USER)).rejects.toBeTruthy()
    expect(seals.some((s) => s.alg === 'recovery')).toBe(true)
    expect(api.reportVaultClient).toHaveBeenCalledWith(expect.objectContaining({ stage: 'heal_empty_prf_seal', outcome: 'ok' }))
  })

  it('still unlocks, and says so in the log, when the re-seal is refused', async () => {
    const { ks, pair } = await keysetWithEmptySeal()
    api.putKeyset.mockRejectedValue(new Error('step-up required'))
    const me = await unlockWithTouch(ks as never, { cred: CRED, prf: REAL })
    expect(Array.from(me!.scalar!)).toEqual(Array.from(pair.scalar))
    expect(api.reportVaultClient).toHaveBeenCalledWith(expect.objectContaining({ stage: 'heal_empty_prf_seal', outcome: 'failed' }))
  })

  it('a seal made from a real output is untouched', async () => {
    const pair = await zk.generateKeyPair()
    const ks = { user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: pair.publicJwk,
                 seals: [await zk.sealUserKey(pair.scalar, USER, CRED, REAL)] }
    await unlockWithTouch(ks as never, { cred: CRED, prf: REAL })
    expect(api.putKeyset).not.toHaveBeenCalled()
  })
})

describe('recovery with a passkey', () => {
  it('replaces an empty-PRF seal (that heals it) instead of refusing', async () => {
    const { code, pair } = await keysetWithEmptySeal()
    prfMock.assertWithPrf.mockResolvedValue({ cred: CRED, prf: REAL })
    await recoverVaultKey(code, { passkey: true })
    const healed = sent<AnySeal[]>(api.putKeyset.mock.calls[0][0].seals).find((s) => s.alg === 'prf') as UserKeySeal
    expect(Array.from(await zk.openUserKey(healed, USER, REAL))).toEqual(Array.from(pair.scalar))
  })
})
