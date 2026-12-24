// @vitest-environment jsdom
//
// Runner device keys (Canopy Vault): a pending key is approved
// from here, an active one revoked, and only by someone who manages its runner.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import type * as DeviceKeysApi from '@/api/deviceKeys'

const { approveRunnerDeviceKey, revokeRunnerDeviceKey } = vi.hoisted(() => ({
  approveRunnerDeviceKey: vi.fn<typeof DeviceKeysApi.approveRunnerDeviceKey>(),
  revokeRunnerDeviceKey: vi.fn<typeof DeviceKeysApi.revokeRunnerDeviceKey>(),
}))
vi.mock(import('@/api/deviceKeys'), () => ({ approveRunnerDeviceKey, revokeRunnerDeviceKey }))
const { giveAccess, approveAndGrant, vouchForMyMachine } = vi.hoisted(() => ({
  giveAccess: vi.fn(), approveAndGrant: vi.fn(), vouchForMyMachine: vi.fn(),
}))
vi.mock('@/vault/operations', () => ({ giveAccess, approveAndGrant, unlockVaultKey: vi.fn(), vouchForMyMachine }))

const { DeviceKeysTable, runnersWaiting } = await import('./DeviceKeysTable')

const KEY = {
  id: 'k1', runner: 'r1', runner_name: 'jj-mbp', jkt: 'abcdefghijklmnopqrstuvwxyz', kind: 'secure-enclave' as const,
  label: 'laptop', role_arn: '', status: 'pending' as const, created_at: '2026-10-16T00:00:00Z', approved_at: null,
  approved_by_email: '', revoked_at: null, last_used_at: null, can_manage: true,
  ecdh_jkt: '', ecdh_public_jwk: {}, zk_pending_agents: [] as string[], reapproval: false, ecdh_waiting: false,
  rsa_kid: '', rsa_public_jwk: {}, rsa_store: '', rsa_waiting: false,
  runner_host: '', runner_kind: 'emdash', ecdh_store: '', can_open: [] as { slug: string; name: string }[],
  zk_vouch_agents: [] as { slug: string; agent_id: string; kv: number }[],
  zk_sign_agents: [] as { slug: string; agent_id: string; kv: number }[],
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('DeviceKeysTable', () => {
  it('a vault member approving their own machine signs for it in the same touch (DIM-W154)', async () => {
    const mine = [{ slug: 'ace', agent_id: '2', kv: 1 }]
    approveAndGrant.mockResolvedValue({ key: { ...KEY, status: 'active' }, granted: [], failed: [], vouched: ['ace'] })
    render(<DeviceKeysTable keys={[{ ...KEY, zk_vouch_agents: mine }]} onChange={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(approveAndGrant).toHaveBeenCalledWith('k1', [], expect.any(Function), mine))
    expect(approveRunnerDeviceKey).not.toHaveBeenCalled()
  })

  it('offers an approved machine of mine that still waits one touch to sign for it', async () => {
    const mine = [{ slug: 'ace', agent_id: '2', kv: 1 }]
    const k = { ...KEY, status: 'active' as const, zk_vouch_agents: mine }
    vouchForMyMachine.mockResolvedValue(['ace'])
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[k]} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('device-key-vouch-k1'))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...k, zk_vouch_agents: [] }))
    expect(vouchForMyMachine).toHaveBeenCalledWith(k, mine, undefined)
  })

  it("offers a vault manager the signature a lent credential waits on, on someone else's runner", async () => {
    const waits = [{ slug: 'fizzy', agent_id: '7', kv: 1 }]
    const k = { ...KEY, status: 'active' as const, can_manage: false, zk_sign_agents: waits }
    vouchForMyMachine.mockResolvedValue(['fizzy'])
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[k]} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'Give access' }))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...k, zk_sign_agents: [] }))
    expect(vouchForMyMachine).toHaveBeenCalledWith(k, waits, undefined)
  })

  it('shows an online machine whose new key waits, and approves it in one touch', async () => {
    const waiting = { ...KEY, status: 'active' as const, ecdh_waiting: true, zk_pending_agents: ['hal', 'eva'] }
    approveAndGrant.mockResolvedValue({ key: { ...waiting, ecdh_waiting: false }, granted: ['hal', 'eva'], failed: [] })
    render(<DeviceKeysTable keys={[waiting]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-key-ecdh-waiting-k1').textContent).toMatch(/New key waiting/)
    expect(screen.getByTestId('device-key-status-k1').textContent).not.toMatch(/Waiting for your approval/)
    expect(screen.queryByTestId('device-key-give-k1')).toBeNull()
    fireEvent.click(screen.getByTestId('device-key-approve-k1'))
    await waitFor(() => expect(approveAndGrant).toHaveBeenCalledWith('k1', ['hal', 'eva'], expect.any(Function), []))
  })

  it('shows an approved machine adding an RSA key as that, not as a new machine, and approves it', async () => {
    const adding = { ...KEY, status: 'active' as const, rsa_waiting: true, rsa_kid: 'kid', zk_pending_agents: [] }
    approveRunnerDeviceKey.mockResolvedValue({ ...adding, rsa_waiting: false })
    render(<DeviceKeysTable keys={[adding]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-key-rsa-waiting-k1').textContent).toMatch(/Adding an RSA key/)
    expect(screen.getByTestId('device-key-status-k1').textContent).not.toMatch(/Waiting for your approval/)
    fireEvent.click(screen.getByTestId('device-key-approve-k1'))
    await waitFor(() => expect(approveRunnerDeviceKey).toHaveBeenCalledWith('k1'))
  })

  it('approves and grants in one go when zero-knowledge agents wait on the key (canopy-web#1550)', async () => {
    approveAndGrant.mockResolvedValue({ key: { ...KEY, status: 'active' }, granted: ['eva'], failed: [] })
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[{ ...KEY, zk_pending_agents: ['eva'] }]} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...KEY, status: 'active' }))
    expect(approveAndGrant).toHaveBeenCalledWith('k1', ['eva'], expect.any(Function), [])
    expect(approveRunnerDeviceKey).not.toHaveBeenCalled()
    expect(await screen.findByText(/this runner can now open eva/)).toBeTruthy()
    expect(screen.queryByTestId('device-key-zk-grant-button')).toBeNull()
  })

  it('leaves a grant that failed for the Grant button', async () => {
    approveAndGrant.mockResolvedValue({ key: { ...KEY, status: 'active' }, granted: [], failed: ['eva'] })
    render(<DeviceKeysTable keys={[{ ...KEY, zk_pending_agents: ['eva'] }]} onChange={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    expect(await screen.findByTestId('device-key-zk-grant-button')).toBeTruthy()
  })

  it('approves a pending key and reports the new state', async () => {
    approveRunnerDeviceKey.mockResolvedValue({ ...KEY, status: 'active' })
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[KEY]} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...KEY, status: 'active' }))
    expect(approveRunnerDeviceKey).toHaveBeenCalledWith('k1')
  })

  it('offers access right after approving, for agents the listing did not know about (canopy-web#1550)', async () => {
    approveRunnerDeviceKey.mockResolvedValue({ ...KEY, status: 'active', zk_pending_agents: ['eva'] })
    giveAccess.mockResolvedValue({})
    render(<DeviceKeysTable keys={[KEY]} onChange={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    expect((await screen.findByTestId('device-key-zk-grant')).textContent).toContain('eva')
    fireEvent.click(screen.getByTestId('device-key-zk-grant-button'))
    await waitFor(() => expect(giveAccess).toHaveBeenCalledWith('eva', expect.any(Function)))
    expect((await screen.findByText(/this runner can now open eva/))).toBeTruthy()
  })

  it('an approved machine agents still wait on: one click gives it access', async () => {
    giveAccess.mockResolvedValue({})
    const onChange = vi.fn()
    const k = { ...KEY, status: 'active' as const, zk_pending_agents: ['hal', 'eva'] }
    render(<DeviceKeysTable keys={[k]} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('device-key-give-k1'))
    await waitFor(() => expect(giveAccess).toHaveBeenCalledTimes(2))
    expect(giveAccess.mock.calls.map((c) => c[0])).toEqual(['hal', 'eva'])
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...k, zk_pending_agents: [] }))
  })

  it('says plainly that a new machine waits for your approval, and what approving does', () => {
    render(<DeviceKeysTable keys={[KEY]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-key-status-k1').textContent).toMatch(/^Waiting for your approval — approving gives it a copy/)
  })

  it('one line per machine: which one, where its key lives, what it can open', () => {
    const mac = { ...KEY, status: 'active' as const, runner_name: 'acedimagi-mbp-cdp',
      runner_host: 'acedimagi@Jonathans-MacBook-Pro.local', approved_by_email: 'jj@dimagi.com',
      can_open: [{ slug: 'hal', name: 'Hal' }, { slug: 'eva', name: 'Eva' }] }
    const cloud = { ...KEY, id: 'k2', status: 'active' as const, kind: 'aws-iam' as const, runner_name: 'cloud-ec2-2',
      runner_host: 'cloud-ec2-2', runner_kind: 'cloud', ecdh_store: 'aws-kms', can_open: [{ slug: 'hal', name: 'Hal' }] }
    render(<DeviceKeysTable keys={[mac, cloud]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-key-line-k1').textContent).toBe(
      'acedimagi-mbp-cdp — MacBook Pro, acedimagi account · key locked in the security chip · can open Hal, Eva')
    expect(screen.getByTestId('device-key-line-k2').textContent).toBe(
      'cloud-ec2-2 — AWS server · key held by AWS · can open Hal')
    expect(screen.getByTestId('device-key-status-k1').textContent).toBe('Approved by jj@dimagi.com')
    // No table, no key kinds or thumbprints on the page.
    expect(screen.queryByRole('table')).toBeNull()
    expect(document.body.textContent).not.toMatch(/secure-enclave|aws-iam|abcdefghijkl/)
  })

  it('keeps revoked keys out of the way until asked for', () => {
    const old = { ...KEY, id: 'k0', status: 'revoked' as const }
    render(<DeviceKeysTable keys={[{ ...KEY, status: 'active' }, old]} onChange={vi.fn()} />)
    expect(screen.queryByTestId('device-key-k0')).toBeNull()
    fireEvent.click(screen.getByTestId('device-keys-show-revoked'))
    expect(screen.getByTestId('device-key-status-k0').textContent).toMatch(/^Revoked/)
  })

  it('revokes after confirming', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    revokeRunnerDeviceKey.mockResolvedValue({ ...KEY, status: 'revoked' })
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[{ ...KEY, status: 'active' }]} onChange={onChange} />)
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(revokeRunnerDeviceKey).toHaveBeenCalledWith('k1'))
  })

  it('keeps an EC2 box’s instance role on hover, not on the page (canopy-web#1549)', () => {
    const arn = 'arn:aws:iam::123456789012:role/canopy-runner'
    render(<DeviceKeysTable keys={[{ ...KEY, kind: 'aws-iam', label: '', role_arn: arn }]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-key-line-k1').getAttribute('title')).toBe(arn)
    expect(screen.getByTestId('device-key-line-k1').textContent).toMatch(/AWS server · key kept on the server/)
    expect(screen.queryByText(/123456789012/)).toBeNull()
  })

  it('shows a fleet as one row that links to its page, with no revoke, and says what waits', () => {
    const fleet = { id: 'f1', name: 'dimagi-fleet-1', workspace: 'dimagi', machines: 3, standby: 1 }
    const member = (id: string, waits: string[]) => ({ ...KEY, id, runner_name: id, status: 'active' as const, fleet, zk_pending_agents: waits })
    renderWithRouter(
      <DeviceKeysTable keys={[member('m1', ['ada']), member('m2', ['ada', 'hal']), member('m3', []), { ...KEY, id: 'k9', status: 'active' }]} onChange={vi.fn()} />,
    )
    const row = screen.getByTestId('device-key-fleet-f1')
    expect(row.textContent).toContain('dimagi-fleet-1')
    expect(row.textContent).toContain('3 machines (1 standby)')
    expect(row.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/settings/topology/fleets/f1')
    const status = screen.getByTestId('device-key-fleet-status-f1')
    expect(status.textContent).toBe('2 agents waiting — open the fleet to give access')
    expect(status.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/settings/topology/fleets/f1#agents')
    for (const id of ['m1', 'm2', 'm3']) expect(screen.queryByTestId(`device-key-${id}`)).toBeNull()
    // Only the machine outside the fleet can be revoked.
    expect(screen.getAllByRole('button', { name: 'Revoke' })).toHaveLength(1)
  })

  it('still revokes a key outside a fleet beside a fleet row', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    revokeRunnerDeviceKey.mockResolvedValue({ ...KEY, id: 'k9', status: 'revoked' })
    const fleet = { id: 'f1', name: 'dimagi-fleet-1', workspace: 'dimagi', machines: 1, standby: 0 }
    renderWithRouter(
      <DeviceKeysTable keys={[{ ...KEY, id: 'm1', status: 'active', fleet }, { ...KEY, id: 'k9', status: 'active' }]} onChange={vi.fn()} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(revokeRunnerDeviceKey).toHaveBeenCalledWith('k9'))
  })

  it('names what waits for approval at the top, with why, waiting rows first', () => {
    const done = { ...KEY, id: 'k0', runner_name: 'old-mac', status: 'active' as const }
    const fresh = { ...KEY, id: 'k1', runner_name: 'cloud-runner-2' }
    const rsa = { ...KEY, id: 'k2', runner_name: 'cloud-zdr-1', status: 'active' as const, rsa_waiting: true }
    render(<DeviceKeysTable keys={[done, fresh, rsa]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-keys-waiting-head').textContent).toBe('2 machines need your approval: cloud-runner-2, cloud-zdr-1')
    expect(screen.getByTestId('device-keys-waiting-k1').textContent).toMatch(/New machine/)
    expect(screen.getByTestId('device-keys-waiting-k2').textContent).toMatch(/the same machine, a stronger key/)
    expect(screen.queryByTestId('device-keys-waiting-k0')).toBeNull()
    expect(screen.queryByTestId('device-keys-nothing-waiting')).toBeNull()
    const order = [...screen.getByTestId('device-keys').children].map((li) => li.getAttribute('data-testid'))
    expect(order).toEqual(['device-key-k1', 'device-key-k2', 'device-key-k0'])
  })

  it('Show them scrolls to and marks the waiting rows', () => {
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    const done = { ...KEY, id: 'k0', status: 'active' as const }
    render(<DeviceKeysTable keys={[done, KEY]} onChange={vi.fn()} />)
    fireEvent.click(screen.getByTestId('device-keys-waiting-show'))
    expect(screen.getByTestId('device-key-k1').getAttribute('data-pointed')).toBe('true')
    expect(screen.getByTestId('device-key-k0').getAttribute('data-pointed')).toBeNull()
    expect(scroll).toHaveBeenCalled()
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView
  })

  it("approves from the callout with the row's own handler", async () => {
    approveRunnerDeviceKey.mockResolvedValue({ ...KEY, status: 'active' })
    const onChange = vi.fn()
    render(<DeviceKeysTable keys={[KEY]} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'Approve: jj-mbp' }))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...KEY, status: 'active' }))
    expect(approveRunnerDeviceKey).toHaveBeenCalledWith('k1')
  })

  it('says nothing waits when nothing does', () => {
    render(<DeviceKeysTable keys={[{ ...KEY, status: 'active' }]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-keys-nothing-waiting').textContent).toBe('Nothing waiting for your approval.')
    expect(screen.queryByTestId('device-keys-waiting')).toBeNull()
  })

  it('counts a machine agents wait on as waiting on you, not as an approval', () => {
    const k = { ...KEY, status: 'active' as const, zk_pending_agents: ['hal'] }
    render(<DeviceKeysTable keys={[k]} onChange={vi.fn()} />)
    expect(screen.getByTestId('device-keys-waiting-head').textContent).toBe('1 runner waits on you: jj-mbp')
    expect(screen.getByRole('button', { name: 'Give access: jj-mbp' })).toBeTruthy()
  })

  it('counts what waits for the Security header: own rows and fleets agents wait on', () => {
    const fleet = { id: 'f1', name: 'fleet', workspace: 'dimagi', machines: 2, standby: 0 }
    expect(runnersWaiting([
      KEY,
      { ...KEY, id: 'k2', status: 'active', fleet, zk_pending_agents: ['ada'] },
      { ...KEY, id: 'k3', status: 'active', fleet },
      { ...KEY, id: 'k4', status: 'active' },
      { ...KEY, id: 'k5', status: 'revoked' },
    ])).toBe(2)
    expect(runnersWaiting([{ ...KEY, can_manage: false }])).toBe(0)
  })

  it('offers no actions on a key whose runner you do not manage', () => {
    render(<DeviceKeysTable keys={[{ ...KEY, can_manage: false }]} onChange={vi.fn()} />)
    expect(screen.queryByRole('button')).toBeNull()
  })
})
