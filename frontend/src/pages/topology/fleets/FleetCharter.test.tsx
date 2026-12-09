// @vitest-environment jsdom
// Approving a fleet for an organisation: `canopy fleet approve` hands the page the key it read
// from KMS (`?kms=`), and the page approves only that key, with no fingerprint to compare.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = { getFleetCharter: vi.fn(), getFleetCharterVaults: vi.fn(), signFleetCharter: vi.fn(), withdrawFleetCharter: vi.fn() }
vi.mock('@/api/runnerFleets', () => api)
vi.mock('@/vault/operations', () => ({ unlockVaultKey: vi.fn() }))
vi.mock('@/vault/agentKeyOps', () => ({ changeAgentRecord: vi.fn() }))
vi.mock('@/vault/workspaceVault', () => ({ changeWorkspaceRecord: vi.fn() }))

const { FleetCharter } = await import('./FleetCharter')

const offer = {
  tree: null, fleet_name: 'dimagi', tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: 'kms-key', ecdh_public_jwk: {},
  aws_account: '1', role_arn: 'r', owner: 'o', issued_at: 'i', statement: 's', fingerprint: 'ABCD EFGH',
  can_sign: true, mine: null, charters: [],
}

function show(query = '') {
  api.getFleetCharter.mockResolvedValue([offer])
  return render(<MemoryRouter initialEntries={[`/x${query}`]}><FleetCharter fleetId="f1" /></MemoryRouter>)
}

afterEach(() => cleanup())

describe('FleetCharter', () => {
  it('approves with no fingerprint check when the key KMS holds is the one shown', async () => {
    show('?kms=kms-key&tree=own')
    expect(await screen.findByTestId('fleet-charter-kms-match')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-match')).toBeNull()
    expect((screen.getByTestId('fleet-charter-approve') as HTMLButtonElement).disabled).toBe(false)
  })

  it('offers no Approve when canopy-web names a key KMS does not hold', async () => {
    show('?kms=another-key&tree=own')
    expect(await screen.findByTestId('fleet-charter-kms-mismatch')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })

  it('keeps the fingerprint comparison as the manual path', async () => {
    show()
    expect(await screen.findByTestId('fleet-charter-match')).toBeTruthy()
    expect((screen.getByTestId('fleet-charter-approve') as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText(/canopy fleet approve/)).toBeTruthy()
  })
})
