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
                                               name: `vault ${i}`, role: 'owner', held: true, workspace: '', ...extra })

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
    expect(left).toEqual({ skipped: ['vault 10'], failed: ['vault 4'] })
    expect(seen).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    expect(most).toBeGreaterThan(1)
    expect(most).toBeLessThanOrEqual(4)
    expect(ops.changeAgentRecord.mock.calls.length + ws.changeWorkspaceRecord.mock.calls.length).toBe(10)
  })

  it("reaches an agent's vault in its own workspace, another organisation than the page", async () => {
    ops.changeAgentRecord.mockReset().mockResolvedValue(true)
    const left = await writeIntoVaults([vault(1, { slug: 'bailey', name: 'bailey', workspace: 'marshellis' })],
                                       {} as never, () => () => {}, () => {})
    expect(left).toEqual({ skipped: [], failed: [] })
    expect(ops.changeAgentRecord.mock.calls[0][0]).toBe('bailey')
    expect(ops.changeAgentRecord.mock.calls[0][3]).toBe('marshellis')
  })
})

describe('FleetCharter writing into every vault', () => {
  it('shows a vault the approval could not be written into as a failure, not a silent skip', async () => {
    const { unlockVaultKey } = await import('@/vault/operations')
    ;(unlockVaultKey as ReturnType<typeof vi.fn>).mockResolvedValue({ scalar: new Uint8Array(1), userId: '1', publicJwk: {} })
    api.getFleetCharter.mockResolvedValue([{ ...offer, tree: 't2', tree_root: 'marshellis', mine: { id: 'c' },
                                             charters: [{ by_email: 'me@x' }] }])
    api.getFleetCharterVaults.mockResolvedValue([
      { kind: 'agent', slug: 'bailey', vault_id: '', name: 'bailey', role: 'owner', held: true, workspace: 'marshellis' },
      { kind: 'agent', slug: 'other', vault_id: '', name: 'other', role: 'member', held: true, workspace: 'marshellis' },
    ])
    ops.changeAgentRecord.mockReset().mockResolvedValue(false)
    render(<MemoryRouter initialEntries={['/x']}><FleetCharter fleetId="f1" /></MemoryRouter>)
    ;(await screen.findByTestId('fleet-charter-finish')).click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/could not be written into this vault: bailey/)
    expect(screen.getByTestId('fleet-charter-failed').textContent).toBe('bailey')
    expect(screen.getByTestId('fleet-charter-remaining').textContent).toBe('other')
    expect(screen.getByTestId('fleet-charter-note').textContent).toMatch(/Approved for 0 of 2 vaults of marshellis/)
    expect(api.getFleetCharterVaults).toHaveBeenCalledWith('f1', 't2')
  })

  it('says so when the vaults could not be listed, instead of approving none', async () => {
    const { unlockVaultKey } = await import('@/vault/operations')
    ;(unlockVaultKey as ReturnType<typeof vi.fn>).mockResolvedValue({ scalar: new Uint8Array(1), userId: '1', publicJwk: {} })
    api.getFleetCharter.mockResolvedValue([{ ...offer, mine: { id: 'c' }, charters: [{ by_email: 'me@x' }] }])
    api.getFleetCharterVaults.mockRejectedValue(new Error('fleet not found'))
    render(<MemoryRouter initialEntries={['/x']}><FleetCharter fleetId="f1" /></MemoryRouter>)
    ;(await screen.findByTestId('fleet-charter-finish')).click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/Could not list the vaults of dimagi: fleet not found/)
  })
})
