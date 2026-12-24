// @vitest-environment jsdom
// Approving a fleet for an organisation: `canopy fleet approve` hands the page the key it read
// from KMS (`?kms=`), and the page approves only that key, with no fingerprint to compare.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import type { RsaJwk } from '@/vault/registry'
import type * as RunnerFleetsApi from '@/api/runnerFleets'
import { partial } from '@/testing/partial'

const api = { getFleetCharter: vi.fn<typeof RunnerFleetsApi.getFleetCharter>(), getFleetCharterVaults: vi.fn<typeof RunnerFleetsApi.getFleetCharterVaults>(), signFleetCharter: vi.fn<typeof RunnerFleetsApi.signFleetCharter>(),
              signFleetCharterRsa: vi.fn<typeof RunnerFleetsApi.signFleetCharterRsa>(), withdrawFleetCharter: vi.fn<typeof RunnerFleetsApi.withdrawFleetCharter>() }
vi.mock(import('@/api/runnerFleets'), () => api)
vi.mock('@/vault/operations', () => ({ unlockVaultKey: vi.fn() }))
const unlock = vi.fn()
const vouchedFor = vi.fn()  // its own rules: vault/charterVouch.test.ts
vi.mock('@/vault/charterVouch', () => ({ vouchedFor: (...a: unknown[]) => vouchedFor(...a) }))
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: () => unlock(), element: null }) }))
const ops = { changeAgentRecord: vi.fn(), withMyCharters: vi.fn() }
const ws = { changeWorkspaceRecord: vi.fn() }
vi.mock('@/vault/agentKeyOps', () => ops)
vi.mock('@/vault/workspaceVault', () => ws)

const { FleetCharter } = await import('./FleetCharter')
const { writeIntoVaults, writeMine } = await import('@/vault/charterVaults')
const { charterRsaMsg } = await import('@/vault/charterRsa')
const { kid } = await import('@/vault/registry')
const { generateKeyPair, jkt, verifySignature } = await import('@/vault/zk')

const offer = {
  tree: null, fleet_name: 'dimagi', tree_root: 'dimagi', fleet_id: 'f1', ecdh_jkt: 'kms-key', ecdh_public_jwk: {},
  aws_account: '1', role_arn: 'r', owner: 'o', issued_at: 'i', statement: 's', fingerprint: 'ABCD EFGH',
  can_sign: true, mine: null, charters: [],
}

function show(query = '') {
  api.getFleetCharter.mockResolvedValue(partial([offer]))
  return renderWithRouter(<FleetCharter fleetId="f1" />, { at: `/x${query}` })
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

  it('shows the fingerprint of the key it signs for, whatever text canopy-web sends', async () => {
    show()
    expect((await screen.findByTestId('fleet-charter-fingerprint')).textContent).toBe('KMSK EY')
  })

  it('offers to write my approval again once it is mine', async () => {
    api.getFleetCharter.mockResolvedValue(partial([{ ...offer, mine: { id: 'c' }, charters: [{ by_email: 'me@x' }] }]))
    renderWithRouter(<FleetCharter fleetId="f1" />, { at: '/x' })
    expect(await screen.findByTestId('fleet-charter-finish')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })
})

describe('FleetCharter and the fleet’s RSA key', () => {
  const RSA = { kty: 'RSA', n: 'r'.repeat(683), e: 'AQAB' }  // only named and signed for here, never used
  const record = (over = {}) => ({ sig: 'v1', rsa_kid: '', rsa_sig: '', ...over })

  /** A canopy-web that keeps what it is sent, and vaults that take whatever it hands back. */
  async function web(mine: object | null) {
    const me = await generateKeyPair()
    const box = await generateKeyPair()
    const rsa_kid = await kid(RSA as RsaJwk)
    const o = { ...offer, ecdh_jkt: await jkt(box.publicJwk), ecdh_public_jwk: box.publicJwk, rsa_kid,
                rsa_public_jwk: RSA, rsa_fingerprint: 'RSAF', mine: mine as { sig: string; rsa_kid: string; rsa_sig: string } | null }
    api.getFleetCharter.mockImplementation(async () => partial([{ ...o, charters: o.mine ? [{ by_email: 'me@x' }] : [] }]))
    api.signFleetCharter.mockReset().mockImplementation(async (_, b) => { o.mine = record({ sig: b.sig }); return [] })
    api.signFleetCharterRsa.mockReset().mockImplementation(async (_, b) => {
      o.mine = record({ ...o.mine, rsa_kid: b.rsa_kid, rsa_sig: b.sig })
      return []
    })
    api.getFleetCharterVaults.mockResolvedValue([
      { kind: 'agent', slug: 'hal', vault_id: '', name: 'hal', role: 'owner', held: true, workspace: '' }])
    const written: object[] = []
    ops.withMyCharters.mockReset().mockImplementation(() => async (body: { charters: object[] }) => { body.charters.push({ ...o.mine }) })
    ops.changeAgentRecord.mockReset().mockImplementation(async (_: string, __: unknown, change: (b: object) => Promise<void>) => {
      const body = { charters: [] as object[] }
      try { await change(body) } catch { return false }
      written.push(...body.charters)
      return true
    })
    unlock.mockReset().mockResolvedValue({ scalar: me.scalar, userId: '1', publicJwk: me.publicJwk })
    return { me, o, rsa_kid, written }
  }
  const page = (q = '') => renderWithRouter(<FleetCharter fleetId="f1" />, { at: `/x${q}` })

  it('adds the new key to an approval I already gave, with one unlock and no new first signature', async () => {
    const w = await web(record())
    page(`?kms=${w.o.ecdh_jkt}&kmsrsa=${w.rsa_kid}&tree=own`)
    expect(await screen.findByTestId('fleet-charter-rsa-needed')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-match')).toBeNull()
    screen.getByTestId('fleet-charter-approve').click()
    await waitFor(() => expect(screen.queryByTestId('fleet-charter-rsa-needed')).toBeNull())
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(api.signFleetCharter).not.toHaveBeenCalled()
    const [, sent] = api.signFleetCharterRsa.mock.calls[0]
    const msg = charterRsaMsg({ ...w.o, sig: 'v1' }, w.rsa_kid)
    expect(await verifySignature(w.me.publicJwk, sent.sig, msg)).toBe(true)
    expect(w.written).toEqual([{ sig: 'v1', rsa_kid: w.rsa_kid, rsa_sig: sent.sig }])
    expect(screen.getByTestId('fleet-charter-note').textContent).toMatch(/Approved for 1 of 1 vaults/)
  })

  it('approves both keys of a fleet nobody approved yet in the same unlock', async () => {
    const w = await web(null)
    page()
    ;(await screen.findByTestId('fleet-charter-match')).click()
    screen.getByTestId('fleet-charter-approve').click()
    await waitFor(() => expect(w.written.length).toBe(1))
    expect(unlock).toHaveBeenCalledTimes(1)
    const first = api.signFleetCharter.mock.calls[0][1].sig
    const second = api.signFleetCharterRsa.mock.calls[0][1].sig
    expect(await verifySignature(w.me.publicJwk, second, charterRsaMsg({ ...w.o, sig: first }, w.rsa_kid))).toBe(true)
  })

  it('offers no Approve for an RSA key KMS does not hold', async () => {
    const w = await web(record())
    page(`?kms=${w.o.ecdh_jkt}&kmsrsa=another&tree=own`)
    expect(await screen.findByTestId('fleet-charter-kms-mismatch')).toBeTruthy()
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })

  it('waits for the machines to vouch for a new key, and never asks me to compare it', async () => {
    await web(record())
    page()
    expect((await screen.findByTestId('fleet-charter-rsa-needed')).textContent).toMatch(/Waiting for the machines/)
    expect(screen.queryByTestId('fleet-charter-match')).toBeNull()
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })

  it('approves a vouched key with one unlock, only once the proof checks out', async () => {
    const w = await web(null)
    w.o.mine = record({ rsa_vouch_kid: w.rsa_kid, rsa_vouch: 'MAC' })
    vouchedFor.mockReset().mockResolvedValue(false)
    page()
    ;(await screen.findByTestId('fleet-charter-approve')).click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/nothing was approved/)
    expect(api.signFleetCharterRsa).not.toHaveBeenCalled()
    vouchedFor.mockResolvedValue(true)
    screen.getByTestId('fleet-charter-approve').click()
    await waitFor(() => expect(w.written.length).toBe(1))
    expect(vouchedFor.mock.calls[1].slice(1)).toEqual([expect.objectContaining({ rsa_vouch: 'MAC' }), w.o.ecdh_public_jwk, w.rsa_kid, RSA])
  })

  it('signs nothing when my approval vanishes between the page and the click', async () => {
    // canopy-web shows a vouched approval (no comparison asked), then drops it: the proof would be skipped.
    const w = await web(null)
    w.o.mine = record({ id: 'c1', rsa_vouch_kid: w.rsa_kid, rsa_vouch: 'junk' })
    page()
    const button = await screen.findByTestId('fleet-charter-approve')
    w.o.mine = null
    button.click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/Nothing was approved/)
    expect(api.signFleetCharter).not.toHaveBeenCalled()
    expect(api.signFleetCharterRsa).not.toHaveBeenCalled()
  })

  it('says what to do when I replaced the vault key that signed my approval', async () => {
    const w = await web(null)
    w.o.mine = record({ rsa_vouch_kid: w.rsa_kid, rsa_vouch: 'MAC', signer_key_current: false })
    page()
    expect((await screen.findByTestId('fleet-charter-rsa-needed')).textContent).toMatch(/withdraw the approval/)
    expect(screen.queryByTestId('fleet-charter-approve')).toBeNull()
  })

  it('counts a vault as not written when the approval does not come back', async () => {
    await web(record())
    ops.withMyCharters.mockImplementation(() => async () => {})
    page()
    ;(await screen.findByTestId('fleet-charter-finish')).click()
    expect((await screen.findByTestId('fleet-charter-failed')).textContent).toBe('hal')
  })
})

describe('writeMine', () => {
  it('counts a vault whose record refuses the approval as not written: saving would drop it', async () => {
    ops.withMyCharters.mockReset().mockImplementation(() => async (b: { charters: object[] }) => { b.charters.push({ sig: 'v1' }) })
    const change = writeMine({} as never, (c) => c.sig === 'v1')({ kind: 'agent', slug: 'hal' } as never)
    await expect(change({ charters: [] } as never, ['v1'])).rejects.toThrow(/refuses/)
    await expect(change({ charters: [] } as never, ['other'])).resolves.toBeUndefined()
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
    ops.changeAgentRecord.mockReset().mockImplementation((slug: string) => write(`v${slug.slice(1)}`))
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
    unlock.mockResolvedValue({ scalar: new Uint8Array(1), userId: '1', publicJwk: {} })
    api.getFleetCharter.mockResolvedValue(partial([{ ...offer, tree: 't2', tree_root: 'marshellis', mine: { id: 'c' },
                                             charters: [{ by_email: 'me@x' }] }]))
    api.getFleetCharterVaults.mockResolvedValue([
      { kind: 'agent', slug: 'bailey', vault_id: '', name: 'bailey', role: 'owner', held: true, workspace: 'marshellis' },
      { kind: 'agent', slug: 'other', vault_id: '', name: 'other', role: 'member', held: true, workspace: 'marshellis' },
    ])
    ops.changeAgentRecord.mockReset().mockResolvedValue(false)
    renderWithRouter(<FleetCharter fleetId="f1" />, { at: '/x' })
    ;(await screen.findByTestId('fleet-charter-finish')).click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/could not be written into this vault: bailey/)
    expect(screen.getByTestId('fleet-charter-failed').textContent).toBe('bailey')
    expect(screen.getByTestId('fleet-charter-remaining').textContent).toBe('other')
    expect(screen.getByTestId('fleet-charter-note').textContent).toMatch(/Approved for 0 of 2 vaults of marshellis/)
    expect(api.getFleetCharterVaults).toHaveBeenCalledWith('f1', 't2')
  })

  it('says so when the vaults could not be listed, instead of approving none', async () => {
    unlock.mockResolvedValue({ scalar: new Uint8Array(1), userId: '1', publicJwk: {} })
    api.getFleetCharter.mockResolvedValue(partial([{ ...offer, mine: { id: 'c' }, charters: [{ by_email: 'me@x' }] }]))
    api.getFleetCharterVaults.mockRejectedValue(new Error('fleet not found'))
    renderWithRouter(<FleetCharter fleetId="f1" />, { at: '/x' })
    ;(await screen.findByTestId('fleet-charter-finish')).click()
    expect((await screen.findByTestId('fleet-charter-error')).textContent).toMatch(/Could not list the vaults of dimagi: fleet not found/)
  })
})
