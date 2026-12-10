// @vitest-environment jsdom
// Approving a fleet for an organisation: `canopy fleet approve` hands the page the key it read
// from KMS (`?kms=`), and the page approves only that key, with no fingerprint to compare.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = { getFleetCharter: vi.fn(), getFleetCharterVaults: vi.fn(), signFleetCharter: vi.fn(), withdrawFleetCharter: vi.fn() }
vi.mock('@/api/runnerFleets', () => api)
vi.mock('@/vault/operations', () => ({ unlockVaultKey: vi.fn() }))
const ops = { changeAgentRecord: vi.fn(), withMyCharters: vi.fn() }
const ws = { changeWorkspaceRecord: vi.fn() }
vi.mock('@/vault/agentKeyOps', () => ops)
vi.mock('@/vault/workspaceVault', () => ws)

const { FleetCharter, writeIntoVaults } = await import('./FleetCharter')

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

  it('offers to write my approval again once it is mine', async () => {
    api.getFleetCharter.mockResolvedValue([{ ...offer, mine: { id: 'c' }, charters: [{ by_email: 'me@x' }] }])
    render(<MemoryRouter initialEntries={['/x']}><FleetCharter fleetId="f1" /></MemoryRouter>)
    expect(await screen.findByTestId('fleet-charter-finish')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })
})

describe('writeIntoVaults', () => {
  const vault = (i: number, extra = {}) => ({ kind: i % 2 ? 'agent' : 'workspace', slug: `a${i}`, vault_id: `v${i}`,
                                               name: `vault ${i}`, role: 'owner', held: true, ...extra })

  it('writes every vault, several at once, and names the ones it could not', async () => {
    let running = 0
    let most = 0
    const write = async (id: string) => {
      running++; most = Math.max(most, running)
      await new Promise((r) => setTimeout(r, 5))
      running--
      return id !== 'v4'
    }
    ops.changeAgentRecord.mockImplementation((slug: string) => write(`v${slug.slice(1)}`))
    ws.changeWorkspaceRecord.mockImplementation((id: string) => write(id))
    const vaults = [...Array.from({ length: 10 }, (_, i) => vault(i)), vault(10, { held: false })]
    const seen: number[] = []
    const left = await writeIntoVaults(vaults, {} as never, () => () => {}, (done) => seen.push(done))
    expect(left.sort()).toEqual(['vault 10', 'vault 4'])
    expect(seen).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    expect(most).toBeGreaterThan(1)
    expect(most).toBeLessThanOrEqual(4)
    expect(ops.changeAgentRecord.mock.calls.length + ws.changeWorkspaceRecord.mock.calls.length).toBe(10)
  })
})
