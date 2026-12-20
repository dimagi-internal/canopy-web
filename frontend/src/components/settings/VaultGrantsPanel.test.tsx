// @vitest-environment jsdom
// Grant every pending copy: the plan is shown vault by vault before the passkey touch, then
// each vault's result, and which are still blocked and why.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'

const api = vi.hoisted(() => ({ getMyVaultGrants: vi.fn() }))
vi.mock('@/api/vault', () => api)
const ops = vi.hoisted(() => ({
  unlockVaultKey: vi.fn(async () => ({ userId: '1' })),
  grantPending: vi.fn(async (_slug: string, unlock: () => Promise<unknown>) => { await unlock(); return { pending: [] } }),
  grantWorkspaceVaultPending: vi.fn(),
  targetOf: (t: { blocked?: string }) => (t.blocked ? null : t),
}))
vi.mock('@/vault/operations', () => ops)

const { VaultGrantsPanel } = await import('./VaultGrantsPanel')
const { renderApp } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const fleetBox = { kind: 'device', target: 'dk1', runner_name: 'cloud-ec2-1', fleet_name: 'dimagi', public_jwk: {} }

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

  it('says so when nobody is waiting', async () => {
    api.getMyVaultGrants.mockResolvedValue({ vaults: [] })
    renderApp(<VaultGrantsPanel />)
    expect(await screen.findByTestId('vault-grants-none')).toBeTruthy()
  })
})
