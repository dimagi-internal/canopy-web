// @vitest-environment jsdom
// Recovering with a passkey must not overwrite the seal another device opens with that same passkey:
// a synced passkey (1Password) can give a different PRF output on a phone than on the computer.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>(), putKeyset: vi.fn<typeof VaultApi.putKeyset>(), reportVaultClient: vi.fn<typeof VaultApi.reportVaultClient>() }))
vi.mock(import('@/api/vault'), async (orig) => ({ ...(await orig()), ...api }))
const prf = vi.hoisted(() => ({ assertWithPrf: vi.fn() }))
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('./prf')>()), ...prf }))

const zk = await import('./zk')
const { recoverVaultKey, PASSKEY_ANSWERS_DIFFERENTLY_HERE } = await import('./userKeySetup')

const USER = '7'
const MAC_PRF = new Uint8Array(32).fill(9)
const PHONE_PRF = new Uint8Array(32).fill(4)

function memoryStorage(): Storage {
  const m = new Map<string, string>()
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, String(v)),
           removeItem: (k) => void m.delete(k), clear: () => m.clear(), key: (i) => [...m.keys()][i] ?? null,
           get length() { return m.size } }
}

async function keysetWithMacSeal() {
  const pair = await zk.generateKeyPair()
  const r = zk.randomBytes(32)
  const seals = [await zk.sealUserKey(pair.scalar, USER, 'cred-1', MAC_PRF),
                 await zk.sealUserKeyRecovery(pair.scalar, USER, r)]
  api.getKeyset.mockResolvedValue(partial({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: pair.publicJwk, seals,
                                    passkeys: [{ credential_id: 'cred-1', label: '1Password', prf_enabled: true, sealed: true }] }))
  api.putKeyset.mockImplementation(async (b) => partial({ user_id: USER, exists: true, ...b }))
  return { code: zk.recoveryCode(r), macSeal: seals[0] }
}

beforeEach(() => {
  Object.defineProperty(window, 'localStorage', { value: memoryStorage(), configurable: true })
})
afterEach(() => vi.clearAllMocks())

describe('recoverVaultKey with a passkey', () => {
  it('refuses, and writes nothing, when this device answers differently for an already-sealed passkey', async () => {
    const { code } = await keysetWithMacSeal()
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: PHONE_PRF })
    await expect(recoverVaultKey(code, { passkey: true })).rejects.toThrow(PASSKEY_ANSWERS_DIFFERENTLY_HERE)
    expect(api.putKeyset).not.toHaveBeenCalled()
  })

  it('reseals as before when the passkey gives the same answer', async () => {
    const { code } = await keysetWithMacSeal()
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: MAC_PRF })
    await recoverVaultKey(code, { passkey: true })
    const seals = api.putKeyset.mock.calls[0][0].seals
    expect(seals.filter((s) => s.alg === 'prf')).toHaveLength(1)
  })

  it('adds a seal for a new passkey and keeps the other device\'s seal', async () => {
    const { code, macSeal } = await keysetWithMacSeal()
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-phone', prf: PHONE_PRF })
    await recoverVaultKey(code, { passkey: true })
    const seals = api.putKeyset.mock.calls[0][0].seals
    expect(seals).toContainEqual(macSeal)
    expect(seals.some((s: { cred?: string }) => s.cred === 'cred-phone')).toBe(true)
  })
})
