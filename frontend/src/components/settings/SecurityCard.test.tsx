// @vitest-environment jsdom
// The Security card: one card with You / Your runners /
// Your agents, and the person's ONE recovery code — made once, used to get back in.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'
import type * as PasskeysApi from '@/api/passkeys'
import type * as AgentsApi from '@/api/agents'
import type { VaultKeysetOut } from '@/api/vault'
import { sent } from '@/testing/vault'
import type { AnySeal, PersonRecoverySeal, UserKeySeal } from '@/vault/zk'
import { partial, type DeepPartial } from '@/testing/partial'

const vault = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>(), putKeyset: vi.fn<typeof VaultApi.putKeyset>(), getZkState: vi.fn<typeof VaultApi.getZkState>() }))
vi.mock(import('@/api/vault'), () => vault)
const passkeys = vi.hoisted(() => ({ listPasskeys: vi.fn<typeof PasskeysApi.listPasskeys>(async () => []), registerThisDevice: vi.fn<typeof PasskeysApi.registerThisDevice>(), deletePasskey: vi.fn<typeof PasskeysApi.deletePasskey>() }))
vi.mock(import('@/api/passkeys'), () => passkeys)
vi.mock(import('@/api/agents'), () => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>(async () => partial({ items: [] })), getAgentCredentialStatus: vi.fn<typeof AgentsApi.getAgentCredentialStatus>() }))
const prf = vi.hoisted(() => ({ assertWithPrf: vi.fn(), browserSupportsPrf: vi.fn(async () => true) }))
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('@/vault/prf')>()), ...prf }))
// Setting up makes an RSA-4096 key, which takes from a tenth of a second to several on a loaded
// CI runner: past the wait for the recovery code. One is made for the whole file, before any test
// (as in vault/flows.test.tsx), and handed to every flow, so each is timed by what it tests.
const rsaFixture = vi.hoisted(() => ({ key: null as unknown }))
vi.mock('@/vault/keysetV3', async (orig) => {
  const actual = await orig<typeof import('@/vault/keysetV3')>()
  return { ...actual, generateRsaKey: async () => (rsaFixture.key ??= await actual.generateRsaKey()) }
})

const zk = await import('@/vault/zk')
const { SecurityCard } = await import('./SecurityCard')
const { renderApp } = await import('@/testing/render')
const { makeMe } = await import('@/testing/factories')
const v3 = await import('@/vault/keysetV3')

beforeAll(async () => { await v3.generateRsaKey() }, 120_000)

const USER = '7'
const PRF_OUT = new Uint8Array(32).fill(9)

beforeEach(() => {
  vi.stubGlobal('PublicKeyCredential', function PublicKeyCredential() {})
  Object.defineProperty(navigator, 'credentials', { value: {}, configurable: true })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
  window.location.hash = ''
})

async function keyset(extra: AnySeal[] = []) {
  const me = await zk.generateKeyPair()
  const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', PRF_OUT)
  const ks = partial<VaultKeysetOut>({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: me.publicJwk, seals: [seal, ...extra],
               passkeys: [{ credential_id: 'cred-1', label: 'mac', prf_enabled: true, sealed: true }] })
  vault.getKeyset.mockResolvedValue(ks)
  vault.putKeyset.mockImplementation(async (b: DeepPartial<VaultKeysetOut>) => {
    const next = partial<VaultKeysetOut>({ ...ks, ...b })
    vault.getKeyset.mockResolvedValue(next)
    return next
  })
  prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: PRF_OUT })
  return me
}

describe('SecurityCard', () => {
  it('is one card with You, Your runners and Your agents', async () => {
    vault.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: false, passkeys: [], seals: [] }))
    render(<SecurityCard machines={<p>machines here</p>} />)
    expect(await screen.findByTestId('security-you')).toBeTruthy()
    expect(screen.getByTestId('security-your-runners').textContent).toContain('machines here')
    expect(screen.getByTestId('security-your-agents')).toBeTruthy()
    // Password and second factor are managed on allauth's pages, linked from here.
    const signIn = screen.getByTestId('security-sign-in')
    expect(signIn.querySelector('a[href="/accounts/2fa/"]')).toBeTruthy()
    expect(signIn.querySelector('a[href="/accounts/password/set/"]')).toBeTruthy()
    expect(await screen.findByTestId('security-no-key')).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/PRF|ECDH|wrap|\bkv\b/)
  })

  it('shows the password as not used, with no link to set one, for an address that signs in with Google only', async () => {
    vault.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: false, passkeys: [], seals: [] }))
    renderApp(<SecurityCard machines={<p>machines here</p>} />, { me: makeMe({ email: 'pat@dimagi.com', google_only: true }) })
    const signIn = await screen.findByTestId('security-sign-in')
    expect(screen.getByTestId('security-password-not-used').textContent).toContain('not used')
    expect(signIn.textContent).toContain("@dimagi.com accounts sign in with their organisation’s Google account")
    expect(signIn.querySelector('a[href="/accounts/password/set/"]')).toBeNull()
    expect(signIn.querySelector('a[href="/accounts/2fa/"]')).toBeNull()
  })

  it('set up once, from the You row: one passkey touch makes the key, then the recovery code — no agent involved', async () => {
    const base = partial<VaultKeysetOut>({ user_id: USER, prf_input: 'cHJm', exists: false, public_jwk: null, seals: [],
                   passkeys: [{ credential_id: 'cred-1', label: 'mac', prf_enabled: true, sealed: false }] })
    vault.getKeyset.mockResolvedValue(base)
    vault.putKeyset.mockImplementation(async (b: DeepPartial<VaultKeysetOut>) => {
      const next = partial<VaultKeysetOut>({ ...base, exists: true, ...b })
      vault.getKeyset.mockResolvedValue(next)
      return next
    })
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: PRF_OUT })
    render(<SecurityCard machines={null} />)
    fireEvent.click(await screen.findByTestId('security-setup'))
    await screen.findByTestId('security-recovery-code')
    expect(prf.assertWithPrf).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByTestId('security-recovery-saved'))
    fireEvent.click(screen.getByTestId('security-recovery-keep'))
    expect(await screen.findByTestId('security-recovery-ok')).toBeTruthy()
    const last = vault.putKeyset.mock.calls.at(-1)![0]
    expect(last.seals.map((s) => s.alg)).toEqual(['prf', 'recovery'])
  })

  it('makes the ONE recovery code once, and stores it only after it is kept', async () => {
    const me = await keyset()
    render(<SecurityCard machines={null} />)
    fireEvent.click(await screen.findByTestId('security-recovery-create'))
    const code = (await screen.findByTestId('security-recovery-code')).querySelector('code')!.textContent!
    expect(vault.putKeyset).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('security-recovery-saved'))
    fireEvent.click(screen.getByTestId('security-recovery-keep'))
    expect(await screen.findByTestId('security-recovery-ok')).toBeTruthy()
    const seals = vault.putKeyset.mock.calls[0][0].seals
    expect(seals.map((s) => s.alg)).toEqual(['prf', 'recovery'])
    expect(Array.from(await zk.openUserKeyRecovery(sent<PersonRecoverySeal>(seals[1]), USER, zk.parseRecoveryCode(code)))).toEqual(Array.from(me.scalar))
  })

  it('lost your passkey: the code opens the key and a new passkey holds it', async () => {
    const me = await zk.generateKeyPair()
    const r = zk.randomBytes(32)
    const rseal = await zk.sealUserKeyRecovery(me.scalar, USER, r)
    const ks = partial<VaultKeysetOut>({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: me.publicJwk, seals: [rseal],
                 passkeys: [] })
    vault.getKeyset.mockResolvedValue(ks)
    vault.putKeyset.mockImplementation(async (b: Record<string, unknown>) => ({ ...ks, ...b }))
    passkeys.registerThisDevice.mockResolvedValue(partial({ credential_id: 'fresh', prf_enabled: true }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'fresh', prf: PRF_OUT })
    render(<SecurityCard machines={null} />)
    fireEvent.click(await screen.findByTestId('security-recover'))
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: zk.recoveryCode(r) } })
    fireEvent.click(screen.getByTestId('security-recover-passkey'))
    await waitFor(() => expect(vault.putKeyset).toHaveBeenCalled())
    const seals = vault.putKeyset.mock.calls[0][0].seals
    const fresh = seals.find((s) => s.alg === 'prf')
    expect(Array.from(await zk.openUserKey(sent<UserKeySeal>(fresh), USER, PRF_OUT))).toEqual(Array.from(me.scalar))
    expect(seals.some((s) => s.alg === 'recovery')).toBe(true)  // the code still works
  })

  it('a wrong code changes nothing', async () => {
    const me = await zk.generateKeyPair()
    const rseal = await zk.sealUserKeyRecovery(me.scalar, USER, zk.randomBytes(32))
    vault.getKeyset.mockResolvedValue(partial({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: me.publicJwk,
                                        seals: [rseal], passkeys: [] }))
    passkeys.registerThisDevice.mockResolvedValue(partial({ credential_id: 'fresh', prf_enabled: true }))
    render(<SecurityCard machines={null} />)
    fireEvent.click(await screen.findByTestId('security-recover'))
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: zk.recoveryCode(zk.randomBytes(32)) } })
    fireEvent.click(screen.getByTestId('security-recover-passkey'))
    expect((await screen.findByTestId('security-error')).textContent).toMatch(/does not open/)
    expect(vault.putKeyset).not.toHaveBeenCalled()
  })

  it('checks a saved recovery code in the browser and changes nothing', async () => {
    const me = await zk.generateKeyPair()
    const r = zk.randomBytes(32)
    const rseal = await zk.sealUserKeyRecovery(me.scalar, USER, r)
    vault.getKeyset.mockResolvedValue(partial({ user_id: USER, prf_input: 'cHJm', exists: true, public_jwk: me.publicJwk,
                                        seals: [rseal], passkeys: [] }))
    render(<SecurityCard machines={null} />)
    fireEvent.click(await screen.findByTestId('security-check'))
    const box = screen.getByLabelText('Recovery code to check')

    fireEvent.change(box, { target: { value: zk.recoveryCode(r).toLowerCase() } })
    fireEvent.click(screen.getByTestId('security-check-go'))
    expect((await screen.findByTestId('security-check-result')).textContent).toBe('This code works ✓')

    fireEvent.change(box, { target: { value: zk.recoveryCode(zk.randomBytes(32)) } })
    fireEvent.click(screen.getByTestId('security-check-go'))
    expect((await screen.findByTestId('security-check-result')).textContent).toMatch(/doesn’t match/)

    fireEvent.change(box, { target: { value: 'ABCD-EFGH' } })
    fireEvent.click(screen.getByTestId('security-check-go'))
    expect((await screen.findByTestId('security-check-result')).textContent).toMatch(/doesn’t look like a recovery code/)

    expect(vault.putKeyset).not.toHaveBeenCalled()
    expect(passkeys.registerThisDevice).not.toHaveBeenCalled()
    expect(prf.assertWithPrf).not.toHaveBeenCalled()
  })

  it('#vault-key opens the extra options', async () => {
    await keyset()
    window.location.hash = '#vault-key'
    render(<SecurityCard machines={null} />)
    expect(await screen.findByTestId('settings-vault-key')).toBeTruthy()
  })

  it('names runners waiting on you at the top of the card, and nothing when none do', async () => {
    vault.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: false, passkeys: [], seals: [] }))
    const { rerender } = render(<SecurityCard machines={null} runnersWaiting={2} />)
    expect(screen.getByTestId('security-runners-waiting').textContent).toBe('2 runners wait on you — see Your runners')
    rerender(<SecurityCard machines={null} />)
    expect(screen.queryByTestId('security-runners-waiting')).toBeNull()
    await screen.findByTestId('security-you')
  })
})
