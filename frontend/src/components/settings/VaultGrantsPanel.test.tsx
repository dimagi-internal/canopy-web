// @vitest-environment jsdom
// Grant every pending copy: the plan is shown vault by vault before the passkey touch, then
// each vault's result, and which are still blocked and why.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'
import type * as PasskeysApi from '@/api/passkeys'
import { partial } from '@/testing/partial'
import type { ZkTargetOut, MyVaultGrantOut } from '@/api/vault'

const api = vi.hoisted(() => ({ getMyVaultGrants: vi.fn<typeof VaultApi.getMyVaultGrants>() }))
vi.mock(import('@/api/vault'), () => api)
const ops = vi.hoisted(() => ({
  unlockVaultKey: vi.fn(async () => ({ userId: '1' })),
  grantPending: vi.fn(async (_slug: string, unlock: () => Promise<unknown>) => { await unlock(); return { pending: [] } }),
  grantWorkspaceVaultPending: vi.fn(),
  targetOf: (t: { blocked?: string }) => (t.blocked ? null : t),
}))
vi.mock('@/vault/operations', () => ops)
vi.mock(import('@/api/passkeys'), () => ({
  getStepUpStatus: vi.fn<typeof PasskeysApi.getStepUpStatus>(async () => partial({ active: true, until: new Date(Date.now() + 290_000).toISOString(), has_passkey: true })),
}))

const { VaultGrantsPanel } = await import('./VaultGrantsPanel')
const { renderApp } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const fleetBox = partial<ZkTargetOut>({ kind: 'device', target: 'dk1', runner_name: 'cloud-ec2-1', fleet_name: 'dimagi', public_jwk: {} })

describe('VaultGrantsPanel', () => {
  it('shows what each vault will grant, grants with one unlock, and names what stays blocked', async () => {
    api.getMyVaultGrants.mockResolvedValue({ vaults: [
      { kind: 'agent', vault_id: 'v1', workspace: 'dimagi', agent: 'budgy', name: 'budgy', kv: 1, can_grant: true,
        reason: '', granters: ['jj@dimagi.com'], pending: [fleetBox] },
      { kind: 'agent', vault_id: 'v2', workspace: 'dimagi', agent: 'rivet', name: 'rivet', kv: 1, can_grant: true,
        reason: '', granters: ['jj@dimagi.com'], pending: [{ ...fleetBox, target: 'dk2' }] },
      { kind: 'agent', vault_id: 'v3', workspace: 'dimagi', agent: 'neo', name: 'neo', kv: 1, can_grant: false,
        reason: 'no_copy', granters: ['ann@dimagi.com'], pending: [fleetBox] },
    ] })
    renderApp(<VaultGrantsPanel />)
    expect((await screen.findByTestId('vault-grants-plan-budgy')).textContent)
      .toBe('Will give a copy to: cloud-ec2-1 (dimagi fleet) (machine)')
    expect(screen.getByTestId('vault-grants-reason-neo').textContent).toMatch(/no copy.*ann@dimagi.com/)
    fireEvent.click(screen.getByTestId('vault-grants-run'))
    expect((await screen.findByTestId('vault-grants-summary')).textContent).toBe('1 vault is still blocked: neo.')
    expect(screen.getByTestId('vault-grants-granted-budgy').textContent).toBe('Granted: cloud-ec2-1 (dimagi fleet)')
    expect(screen.getByTestId('vault-grants-granted-rivet')).toBeTruthy()
    expect(screen.getByTestId('vault-grants-blocked-neo').textContent).toMatch(/You hold no copy/)
    expect(ops.unlockVaultKey).toHaveBeenCalledTimes(1)
    expect(ops.grantPending.mock.calls.map((c) => (c as unknown[])[0])).toEqual(['budgy', 'rivet'])
  })

  it('shows the vault it is granting now, and retries just the ones that failed', async () => {
    const row = (name: string) => partial<MyVaultGrantOut>({ kind: 'agent', vault_id: `v-${name}`, workspace: 'connect', agent: name, name, kv: 1,
      can_grant: true, reason: '', granters: [], pending: [{ ...fleetBox, target: `dk-${name}` }] })
    api.getMyVaultGrants.mockResolvedValue({ vaults: [row('budgy'), row('neo'), row('rivet')] })
    let answer: (v: unknown) => void = () => {}
    ops.grantPending.mockImplementation(async (slug: string) => {
      if (slug === 'neo') return new Promise((r) => { answer = r as (v: unknown) => void })
      if (slug === 'rivet') throw new Error('Could not grant access')
      return { pending: [] }
    })
    renderApp(<VaultGrantsPanel />)
    fireEvent.click(await screen.findByTestId('vault-grants-run'))
    expect((await screen.findByTestId('vault-grants-working-neo')).textContent).toBe('Granting now…')
    expect(screen.getByTestId('vault-grants-run').textContent).toBe('Granting neo (2 of 3)…')
    expect(screen.getByTestId('vault-grants-granted-budgy')).toBeTruthy()
    answer({ pending: [] })
    expect((await screen.findByTestId('vault-grants-failed-rivet')).textContent).toBe('Not granted: Could not grant access')
    expect(screen.getByTestId('vault-grants-retry').textContent).toBe('Retry the one that failed')
    ops.grantPending.mockClear()
    ops.grantPending.mockImplementation(async () => ({ pending: [] }))
    fireEvent.click(screen.getByTestId('vault-grants-retry'))
    expect(await screen.findByTestId('vault-grants-granted-rivet')).toBeTruthy()
    expect(ops.grantPending.mock.calls.map((c) => (c as unknown[])[0])).toEqual(['rivet'])
    expect(screen.getByTestId('vault-grants-granted-budgy')).toBeTruthy()
    expect(screen.getByTestId('vault-grants-summary').textContent).toBe('Every vault you could grant is granted.')
  })

  it('says so when nobody is waiting', async () => {
    api.getMyVaultGrants.mockResolvedValue({ vaults: [] })
    renderApp(<VaultGrantsPanel />)
    expect(await screen.findByTestId('vault-grants-none')).toBeTruthy()
  })
})
