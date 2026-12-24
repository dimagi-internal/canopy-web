// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { enabled, shareChoice } from '@/testing/interact'
import { Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const getShareState = vi.fn<typeof ConnectionsApi.getShareState>()
const putShare = vi.fn<typeof ConnectionsApi.putShare>()
const setTeamTools = vi.fn<typeof ConnectionsApi.setTeamTools>()
const removeGrant = vi.fn<typeof ConnectionsApi.removeGrant>()
const removeTeam = vi.fn<typeof ConnectionsApi.removeTeam>()
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  getShareState: (...a) => getShareState(...a),
  putShare: (...a) => putShare(...a),
  setTeamTools: (...a) => setTeamTools(...a),
  removeGrant: (...a) => removeGrant(...a),
  removeTeam: (...a) => removeTeam(...a),
}))

const unlock = vi.fn()
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock, element: null }) }))

const openForOwner = vi.fn()
const trustFor = vi.fn()
const buildShare = vi.fn()
const leftOut = vi.fn()
const changedEndorser = vi.fn()
const shareFormat = vi.fn()
vi.mock('@/vault/connectionShare', async (orig) => ({
  ...(await orig<typeof import('@/vault/connectionShare')>()),
  openForOwner: (...a: unknown[]) => openForOwner(...a),
  trustFor: (...a: unknown[]) => trustFor(...a),
  buildShare: (...a: unknown[]) => buildShare(...a),
  leftOut: (...a: unknown[]) => leftOut(...a),
  changedEndorser: (...a: unknown[]) => changedEndorser(...a),
  shareFormat: (...a: unknown[]) => shareFormat(...a),
}))

const endorseReaders = vi.fn()
vi.mock('@/vault/endorsements', async (orig) => ({
  ...(await orig<typeof import('@/vault/endorsements')>()),
  endorseReaders: (...a: unknown[]) => endorseReaders(...a),
}))

const makeFirstKey = vi.fn()
vi.mock('@/vault/agentKeyOps', async (orig) => ({
  ...(await orig<typeof import('@/vault/agentKeyOps')>()),
  makeFirstKey: (...a: unknown[]) => makeFirstKey(...a),
}))

const pinPerson = vi.fn()
vi.mock('@/vault/trust', async (orig) => ({
  ...(await orig<typeof import('@/vault/trust')>()),
  pinPerson: (...a: unknown[]) => pinPerson(...a),
}))

import { ConnectionPage, ShareConnectionRedirect } from './ConnectionPage'
import { safeReturnTo } from './connectionWords'
import { NOT_VOUCHED, ShareRefused } from '@/vault/connectionShare'
import { ApiError } from '@/api/problem'
import type * as ConnectionsApi from '@/api/connections'
import type { ShareStateOut } from '@/api/connections'
import { partial, type DeepPartial } from '@/testing/partial'

const T1 = 'A'.repeat(43)
const T2 = 'B'.repeat(43)
const ME = { userId: '7', scalar: new Uint8Array(32) }
const TRUST = { owner: {}, keys: new Map(), assessments: new Map() }
const EVA = { id: '12', slug: 'eva', name: 'Eva' }
const HAL = { id: '40', slug: 'hal', name: 'Hal' }
const STATE = partial<ShareStateOut>({
  id: 'c1', binding: 'connection:c1', provider: 'salesforce', account_id: '00D/005', account_label: 'Server Label',
  state: 'unshared', sealed_sig: { by: {} }, statement: null, statement_sig: '',
  owner_agent: null,
  agents: [EVA, HAL],
  candidates: [
    { kind: 'member', target: '7', agent_id: '', runner_name: '', mine: true, public_jwk: {} },
    { kind: 'device', target: T1, agent_id: '', runner_name: 'jj-laptop', mine: true, public_jwk: {} },
    { kind: 'device', target: T2, agent_id: '12', runner_name: 'eva-cloud', mine: false, public_jwk: {} },
  ],
  granted: [], removed: [], teams_elsewhere: 0, teams: [],
})
const lentTo = (...agents: { id: string; slug: string; name: string }[]) =>
  agents.map((a) => ({ ...a, via_team: '', tool_classes: ['read'], may_remove: true }))
/** A row it is shared with, its statement signed by the owner and opened as such. */
const SHARED = (agents: { id: string; slug: string; name: string }[], over: DeepPartial<ShareStateOut> = {}) => {
  const statement = { agents: agents.map((a) => a.id), my_computers: [], endorsers: [], version: 2 }
  return { state: partial<ShareStateOut>({ ...STATE, state: 'active', statement, granted: lentTo(...agents), ...over }), statement }
}
const ACCOUNT = { account_id: '00Dxx/005yy', instance_url: 'https://acme.my.salesforce.com', provider: 'salesforce' }

function Where() {
  const l = useLocation()
  return <p data-testid="where">{l.pathname + l.search}</p>
}
function open(query = '?return_to=%2Fsettings%2Fconnections', at = '/w/dimagi/connections/c1') {
  return renderWithRouter(
    <Routes>
      <Route path="/w/:workspace/connections/:id" element={<ConnectionPage />} />
      <Route path="/w/:workspace/connections/:id/share" element={<ShareConnectionRedirect />} />
      <Route path="*" element={<Where />} />
    </Routes>,
    { at: `${at}${query}` },
  )
}
/** Whether `name` is on the "Shared with" list. */
const listed = (name: string) => !!screen.queryByRole('button', { name: `Remove ${name}` })
  || !!screen.queryByText(name, { selector: '[data-testid="shared-with"] span' })
const ready = async () => screen.findByTestId('connection-page')
/** Wait until the page has finished what it was doing (signing, reading again): what the person would see as
 *  its controls coming back. */
const idle = async () => {
  const page = await ready()
  await waitFor(() => expect(page.getAttribute('aria-busy')).toBe('false'))
}

beforeEach(() => {
  getShareState.mockResolvedValue(STATE)
  unlock.mockResolvedValue(ME)
  openForOwner.mockResolvedValue({ account: ACCOUNT, statement: null })
  trustFor.mockResolvedValue(TRUST)
  leftOut.mockReturnValue([])
  changedEndorser.mockReturnValue(undefined)
  shareFormat.mockReturnValue({ v: 3 })
  buildShare.mockResolvedValue({ share: { sig: 's' }, leftOut: [] })
  putShare.mockResolvedValue(partial({}))
  removeGrant.mockResolvedValue(partial({}))
  removeTeam.mockResolvedValue(partial({}))
})
afterEach(async () => {
  // Nothing of one test may land in the next: let the page finish first.
  if (screen.queryByTestId('connection-page')) await idle()
  cleanup()
  vi.clearAllMocks()
})

describe('ConnectionPage: who has it, with no passkey', () => {
  it('names the account and lists who has it from the server, without unlocking', async () => {
    const { state } = SHARED([EVA])
    getShareState.mockResolvedValue(state)
    open()
    expect(await screen.findByRole('heading', { name: /Your Salesforce account \(Server Label\)/ })).toBeTruthy()
    expect(screen.getByTestId('connection-status').textContent).toBe('Shared')
    expect(listed('Eva')).toBe(true)
    expect(await shareChoice('Add agent Hal')).toBeTruthy()
    // The title names the account: no section says it again.
    expect(screen.queryByTestId('connection-account')).toBeNull()
    expect(unlock).not.toHaveBeenCalled()
    expect(openForOwner).not.toHaveBeenCalled()
  })

  it('removes an agent at once, with no passkey, and lists what the server says next', async () => {
    const { state } = SHARED([EVA, HAL])
    getShareState.mockResolvedValueOnce(state).mockResolvedValueOnce({ ...state, granted: lentTo(HAL), removed: ['12'] })
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Remove Eva' }))
    await waitFor(() => expect(listed('Eva')).toBe(false))
    expect(removeGrant).toHaveBeenCalledWith('c1', 'eva')
    expect(listed('Hal')).toBe(true)
    expect(unlock).not.toHaveBeenCalled()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('says why a removal was refused, and keeps the row', async () => {
    const { state } = SHARED([EVA])
    getShareState.mockResolvedValue(state)
    removeGrant.mockRejectedValue(new Error('It has this connection through a team it is shared with; take the team off instead.'))
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Remove Eva' }))
    expect((await screen.findByRole('alert')).textContent).toContain('take the team off instead')
    expect(listed('Eva')).toBe(true)
  })

  it('shows a team it is shared with that the viewer is not in as a team elsewhere, which cannot be removed', async () => {
    const { state } = SHARED([EVA], { teams_elsewhere: 1, granted: [...lentTo(EVA),
      { id: '', slug: '', name: 'an agent elsewhere', via_team: 'elsewhere', tool_classes: ['read'], may_remove: false }] })
    getShareState.mockResolvedValue(state)
    open()
    await ready()
    const row = screen.getByTestId('shared-with-team-elsewhere-0')
    expect(row.textContent).toContain('a team elsewhere')
    expect(within(row).queryByRole('button', { name: /Remove/ })).toBeNull()
    expect(screen.queryByText('an agent elsewhere')).toBeNull()
  })

  it('a 404 on load says it is not theirs, with a link back', async () => {
    getShareState.mockRejectedValue(new ApiError(404, 'x', { status: 404, error: '' }))
    open()
    expect(await screen.findByText("This connection isn't yours to share.")).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Back' }).getAttribute('href')).toBe('/settings/connections')
  })

  it("not_the_owner_key shows the server's reason and the way out", async () => {
    const detail = 'Only the vault key this connection was sealed to can share it, and yours is not that key now.'
    getShareState.mockRejectedValue(new ApiError(403, detail, { status: 403, error: 'not_the_owner_key', detail }))
    open()
    expect(await screen.findByText(detail)).toBeTruthy()
    expect(screen.getByText('To share it, disconnect it in Settings, then connect it again.')).toBeTruthy()
  })

  it('any other 403 does not claim it is not theirs', async () => {
    getShareState.mockRejectedValue(new ApiError(403, 'x', { status: 403, error: 'step_up_failed', detail: 'Try again.' }))
    open()
    expect(await screen.findByText("You can't open this connection's sharing right now. Try again.")).toBeTruthy()
  })

  it('offers Share again with your passkey while an old, offline laptop holds it, and folds what it needs', async () => {
    const { state } = SHARED([EVA], {
      unreachable: [{ agent: 'eva', reason: 'share_again' }],
      needs_update: [{ runner: 'jj-mbp-cdp', version: '0.2.1025', needs: '0.2.1034', last_heard_at: null, offline: true }],
    })
    getShareState.mockResolvedValue(state)
    open()
    expect((await screen.findAllByRole('button', { name: 'Share again with your passkey' })).length).toBeGreaterThan(0)
    const note = screen.getByTestId('needs-update')
    expect(note.textContent).toContain('1 runner needs a canopy update before it can use this')
    expect(note.textContent).toContain('jj-mbp-cdp: offline, on canopy 0.2.1025 (needs 0.2.1034)')
    expect((note as HTMLDetailsElement).open).toBe(false)
    expect(screen.queryByRole('button', { name: 'Confirm runners' })).toBeNull()
  })

  it('says when a lend ends and who it is for', async () => {
    getShareState.mockResolvedValue({ ...STATE, expires_at: '2030-01-01T15:00:00Z', owner_turns_only: true })
    open()
    const limits = await screen.findByTestId('lend-limits')
    expect(limits.textContent).toMatch(/ends by itself/)
    expect(limits.textContent).toMatch(/only for work you start/)
    expect((screen.getByRole('link', { name: 'Reconnect' }) as HTMLAnchorElement).getAttribute('href')).toContain('owner_turns_only=1')
  })

  it('changes what a team may do at once, with no passkey', async () => {
    const BOARD = { slug: 'board-1a2b', name: 'Board', shared: true, tool_classes: ['read'], waiting: [], left: [], agents: [{ id: '50', slug: 'adv', name: 'Advisor' }] }
    const { state } = SHARED([EVA], { teams: [BOARD] })
    getShareState.mockResolvedValue(state)
    setTeamTools.mockResolvedValue(partial({}))
    open()
    await ready()
    fireEvent.change(screen.getByRole('combobox', { name: 'What Board may do' }), { target: { value: '1' } })
    await waitFor(() => expect(setTeamTools).toHaveBeenCalledWith('c1', 'board-1a2b', ['read', 'change']))
    expect(unlock).not.toHaveBeenCalled()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('removes a team at once, with no passkey', async () => {
    const BOARD = { slug: 'board-1a2b', name: 'Board', shared: true, tool_classes: ['read'], waiting: [], left: [], agents: [{ id: '50', slug: 'adv', name: 'Advisor' }] }
    const { state } = SHARED([EVA], { teams: [BOARD] })
    getShareState.mockResolvedValueOnce(state).mockResolvedValueOnce({ ...state, teams: [{ ...BOARD, shared: false }] })
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Remove Board' }))
    await waitFor(() => expect(removeTeam).toHaveBeenCalledWith('c1', 'board-1a2b'))
    expect(await shareChoice('Add team Board')).toBeTruthy()
    expect(unlock).not.toHaveBeenCalled()
  })
})

describe('ConnectionPage: adding asks for the passkey once, and shares at once', () => {
  it('adding an agent unlocks, signs and seals at once, naming it as added', async () => {
    const after = SHARED([EVA])
    getShareState.mockResolvedValueOnce(STATE).mockResolvedValue(after.state)
    openForOwner.mockResolvedValueOnce({ account: ACCOUNT, statement: null }).mockResolvedValue({ account: ACCOUNT, statement: after.statement })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    await waitFor(() => expect(putShare).toHaveBeenCalledWith('c1', { sig: 's', teams: [], add_agents: ['12'] }))
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12'], myComputers: [], canopyWeb: false })
    await idle()
    expect(listed('Eva')).toBe(true)
    expect(screen.getByText('Account ID: 00Dxx/005yy')).toBeTruthy()
    // A second add asks for nothing more: the key this page opened is reused.
    fireEvent.click(await shareChoice('Add agent Hal'))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(2))
    await idle()
    expect(buildShare.mock.calls[1][2]).toEqual({ agents: ['12', '40'], myComputers: [], canopyWeb: false })
    expect(putShare.mock.calls[1][1]).toEqual({ sig: 's', teams: [], add_agents: ['40'] })
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('an agent taken off drops out of the next signed statement', async () => {
    // The verified statement still names Eva; the server no longer lends it to her.
    const { state, statement } = SHARED([EVA, HAL])
    getShareState.mockResolvedValue({ ...state, granted: lentTo(HAL), removed: ['12'] })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    open()
    await ready()
    fireEvent.click(screen.getByLabelText(/jj-laptop/))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['40'], myComputers: [T1], canopyWeb: false })
    expect(putShare.mock.calls[0][1]).toEqual({ sig: 's', teams: [] })
  })

  it('never signs an agent the server reports that the verified statement does not name', async () => {
    const { state } = SHARED([EVA, HAL])
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement: { agents: ['40'], my_computers: [], endorsers: [], version: 2 } })
    open()
    await ready()
    fireEvent.click(screen.getByLabelText(/jj-laptop/))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(buildShare.mock.calls[0][2].agents).toEqual(['40'])
  })

  it('adding a team lends it to all its agents, names the team, and adds them', async () => {
    const BOARD = { slug: 'board-1a2b', name: 'Board', shared: false, tool_classes: ['read'], waiting: [], left: [],
      agents: [{ id: '50', slug: 'adv-one', name: 'Advisor One' }, { id: '51', slug: 'adv-two', name: 'Advisor Two' }] }
    const { state, statement } = SHARED([], { owner_agent: EVA, teams: [BOARD], agents: [EVA, HAL, ...BOARD.agents] })
    getShareState.mockResolvedValue({ ...state, statement: { ...statement, agents: ['12'] } })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement: { ...statement, agents: ['12'] } })
    open()
    await ready()
    // Its agents come with it: not offered one by one alongside.
    fireEvent.click(await shareChoice('Add team Board'))
    await waitFor(() => expect(putShare).toHaveBeenCalledWith('c1', { sig: 's', teams: ['board-1a2b'], add_agents: ['50', '51'] }))
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12', '50', '51'], myComputers: [], canopyWeb: false })
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('lets the agents that joined a shared team in, with the passkey', async () => {
    const BOARD = { slug: 'board-1a2b', name: 'Board', shared: true, tool_classes: ['read'], waiting: ['51'], left: [],
      agents: [{ id: '50', slug: 'adv-one', name: 'Advisor One' }, { id: '51', slug: 'adv-two', name: 'Advisor Two' }] }
    const { state, statement } = SHARED([], { owner_agent: EVA, teams: [BOARD], agents: [EVA, ...BOARD.agents] })
    const signed = { ...statement, agents: ['12', '50'] }
    getShareState.mockResolvedValue({ ...state, statement: signed })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement: signed })
    open()
    await ready()
    expect(screen.getByTestId('shared-with-team-board-1a2b').textContent).toContain("1 new agent can't use it yet")
    fireEvent.click(screen.getByRole('button', { name: 'Let the new agents of Board in' }))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(buildShare.mock.calls[0][2].agents).toEqual(['12', '50', '51'])
    expect(putShare.mock.calls[0][1]).toEqual({ sig: 's', teams: ['board-1a2b'] })
  })

  it('a refused passkey changes nothing, and the next add asks again', async () => {
    unlock.mockRejectedValueOnce(Object.assign(new Error('The passkey step was unsuccessful.'), { name: 'NotAllowedError' }))
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect((await screen.findByRole('alert')).textContent).toBe('The passkey step was unsuccessful.')
    expect(putShare).not.toHaveBeenCalled()
    fireEvent.click(await shareChoice('Add agent Eva'))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    expect(unlock).toHaveBeenCalledTimes(2)
  })

  it.each(['statement_stale', 'zk_value_changed'])('on %s reads it again and tries once more, with the key in hand', async (code) => {
    const fresh = partial<ShareStateOut>({ ...STATE, sealed_digest: 'new' })
    getShareState.mockResolvedValueOnce(STATE).mockResolvedValue(fresh)
    putShare.mockRejectedValueOnce(new ApiError(409, 'x', { status: 409, code, error: code }))
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(2))
    expect(buildShare.mock.calls[1][0]).toBe(fresh)
    expect(openForOwner.mock.calls[1]).toEqual([fresh, ME])
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it.each(['bad-writer', 'bad-mac', 'bad-statement-sig'])('a connection that cannot be opened safely offers Reconnect (%s)', async (code) => {
    openForOwner.mockRejectedValue(new ShareRefused(code, 'detail'))
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect(await screen.findByText("This connection can't be opened safely. Reconnect it.")).toBeTruthy()
    expect(screen.queryByText(code)).toBeNull()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('asks to unlock again, not to reconnect, when the unlock did not open the RSA key', async () => {
    openForOwner.mockRejectedValue(new ShareRefused('no-rsa', 'Unlock your vault key again.'))
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect((await screen.findByRole('alert')).textContent).toBe('Unlock your vault key again.')
    expect(screen.queryByText(/Reconnect it/)).toBeNull()
  })

  it.each(['no-scalar', 'bad-owner-key'])('%s while sealing asks to unlock again', async (code) => {
    buildShare.mockRejectedValueOnce(new ShareRefused(code, 'd'))
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect((await screen.findByRole('alert')).textContent).toBe('Unlock your vault key and try again.')
    fireEvent.click(await shareChoice('Add agent Eva'))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(unlock).toHaveBeenCalledTimes(2)
  })

  it('refuses to share while a trusted person’s key has changed, and says so', async () => {
    changedEndorser.mockReturnValue({ email: 'sam@dimagi.com', status: 'changed', jkt: T2 })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect((await screen.findByRole('alert')).textContent).toMatch(/sam@dimagi\.com.*vault key changed/)
    expect(putShare).not.toHaveBeenCalled()
  })

  it("vouches for an agent's left-out machines with the key in hand, then shares again", async () => {
    const after = SHARED([], { owner_agent: EVA })
    getShareState.mockResolvedValue({ ...STATE, owner_agent: EVA })
    leftOut.mockReturnValue([{ target: T2, runner_name: 'eva-cloud', agent_id: '12', why: NOT_VOUCHED }])
    endorseReaders.mockResolvedValue(2)
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Finish connecting Eva' }))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    await idle()
    getShareState.mockResolvedValue({ ...after.state, statement: { ...after.statement, agents: ['12'] } })
    expect(screen.getByTestId('left-out').textContent).toContain('eva-cloud')
    leftOut.mockReturnValue([])
    fireEvent.click(screen.getByRole('button', { name: 'Vouch for this machine' }))
    await waitFor(() => expect(endorseReaders).toHaveBeenCalledWith('eva', '12', ME, [
      expect.objectContaining({ kind: 'member', target: '7' }),
      expect.objectContaining({ kind: 'device', target: T2 }),
    ]))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByTestId('left-out')).toBeNull())
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('offers to trust a person vouching for a machine, by name and fingerprint, and shares again', async () => {
    const ada = { by: '9', email: 'ada@dimagi.com', jkt: T1, status: 'new', covers: [`device:${T2}`] }
    const verdict = (status: string) => ({ endorsers: [{ ...ada, status }], sealTo: status === 'new' ? [] : [{ kind: 'device', target: T2 }] })
    trustFor.mockResolvedValue({ ...TRUST, assessments: new Map([['12', verdict('new')]]) })
    const after = SHARED([EVA])
    getShareState.mockResolvedValueOnce(STATE).mockResolvedValue(after.state)
    openForOwner.mockResolvedValueOnce({ account: ACCOUNT, statement: null }).mockResolvedValue({ account: ACCOUNT, statement: after.statement })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    const offer = await screen.findByRole('button', { name: 'Trust ada@dimagi.com’s vouching' })
    await idle()
    expect(screen.getByTestId('vouchers').textContent).toContain('AAAA AAAA')
    trustFor.mockResolvedValue({ ...TRUST, assessments: new Map([['12', verdict('pinned')]]) })
    fireEvent.click(offer)
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(2))
    expect(pinPerson).toHaveBeenCalledWith('9', T1, 'ada@dimagi.com')
    await waitFor(() => expect(screen.queryByTestId('vouchers')).toBeNull())
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('keeps the plaintext out of the page', async () => {
    const { container } = open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(container.innerHTML).not.toMatch(/refresh_token|access_token/)
  })
})

describe('ConnectionPage: finishing a new connection', () => {
  it("an agent's first connect: Finish, one passkey, stored for the agent alone", async () => {
    getShareState.mockResolvedValueOnce({ ...STATE, owner_agent: EVA })
      .mockResolvedValue({ ...STATE, owner_agent: EVA, state: 'active', statement: { agents: ['12'], my_computers: [] } })
    open()
    expect(await screen.findByTestId('finishing')).toBeTruthy()
    expect(screen.getByTestId('connection-status').textContent).toBe('Not finished')
    expect(screen.getByRole('heading', { name: /Eva's Salesforce account \(Server Label\)/ })).toBeTruthy()
    // The owner agent is on the list and cannot be removed.
    expect(listed('Eva')).toBe(true)
    expect(screen.queryByRole('button', { name: 'Remove Eva' })).toBeNull()
    expect(unlock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Finish connecting Eva' }))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12'], myComputers: [], canopyWeb: false })
    await waitFor(() => expect(screen.queryByTestId('finishing')).toBeNull())
    expect(screen.getByTestId('connection-status').textContent).toBe('Shared')
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('a finish that named another agent shares with it too, in the same passkey', async () => {
    getShareState.mockResolvedValue({ ...STATE, owner_agent: EVA })
    open('?return_to=%2Fsettings&agent=hal')
    await screen.findByTestId('finishing')
    fireEvent.click(screen.getByRole('button', { name: 'Finish connecting Eva' }))
    await waitFor(() => expect(putShare).toHaveBeenCalledWith('c1', { sig: 's', teams: [], add_agents: ['40'] }))
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12', '40'], myComputers: [], canopyWeb: false })
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('a sign-in that named an agent offers it, and shares only when asked', async () => {
    open('?return_to=%2Fsettings&agent=eva')
    expect((await screen.findByTestId('asked')).textContent).toContain('You connected this for Eva')
    expect(putShare).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Share with Eva' }))
    await waitFor(() => expect(putShare).toHaveBeenCalledWith('c1', { sig: 's', teams: [], add_agents: ['12'] }))
    cleanup()
    open('?return_to=%2Fsettings&agent=nobody')
    await ready()
    expect(screen.queryByTestId('asked')).toBeNull()
  })

  it('a reconnected row says it needs sharing again, and Share again signs what it had', async () => {
    const { state, statement } = SHARED([HAL], { state: 'unshared', sealed_sig: null })
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    open()
    expect(await screen.findByTestId('share-again')).toBeTruthy()
    fireEvent.click(within(screen.getByTestId('share-again')).getByRole('button', { name: 'Share again' }))
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['40'], myComputers: [], canopyWeb: false })
    expect(await screen.findByText('This connection was reconnected. If you did not just do that, stop and tell an admin.')).toBeTruthy()
  })
})

describe('ConnectionPage: project screens and apps', () => {
  const SERVER = { available: true, thumbprint: T1, public_jwk: {}, on: false, statements_enabled: true, provider_calls: true, reachable: true }
  const withServer = (over: Record<string, unknown> = {}, rest: Record<string, unknown> = {}) =>
    getShareState.mockResolvedValue({ ...STATE, server: { ...SERVER, ...over }, ...rest })
  const box = () => screen.queryByLabelText('Project screens and apps') as HTMLButtonElement | null

  it('turning it on shares with canopy-web at once, with the passkey', async () => {
    withServer()
    open()
    await ready()
    expect(box()?.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(box() as HTMLButtonElement)
    await waitFor(() => expect(putShare).toHaveBeenCalled())
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: [], myComputers: [], canopyWeb: true })
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('from "Project screens → Turn on": says the steps, and asks for no passkey by itself', async () => {
    withServer()
    open('?return_to=%2Fsettings%2Fconnections&turn_on=canopy-web')
    expect((await screen.findByTestId('turn-on-steps')).textContent).toMatch(/Turn on Project screens and apps below/)
    expect(unlock).not.toHaveBeenCalled()
  })

  it('starts on for an unshared row that is on, and from the signed statement on an active one', async () => {
    withServer({ on: true })
    open()
    await ready()
    expect(box()?.getAttribute('aria-checked')).toBe('true')
    cleanup()
    withServer({ on: true }, { state: 'active', statement: { agents: ['12'], my_computers: [] } })
    open()
    await ready()
    expect(box()?.getAttribute('aria-checked')).toBe('false')
  })

  it('hides the box when canopy-web has no key or makes no calls for this provider', async () => {
    withServer({ available: false })
    open()
    await ready()
    expect(box()).toBeNull()
    cleanup()
    withServer({ provider_calls: false })
    open()
    await ready()
    expect(box()).toBeNull()
  })

  it('is disabled, with its sentence, when statements are off', async () => {
    withServer({ statements_enabled: false, on: true })
    open()
    await ready()
    expect(box()?.disabled).toBe(true)
    expect(screen.getByTestId('canopy-web-unavailable').textContent)
      .toBe('Sharing with agents or your computers turns off project screens and apps for now.')
  })

  it('warns when the signed statement names another key than the one canopy-web has now', async () => {
    const statement = { agents: ['12'], my_computers: [], canopy_web: T2 }
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    withServer({}, { state: 'active', statement, granted: lentTo(EVA) })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Hal'))
    expect((await screen.findByTestId('canopy-web-key-changed')).textContent)
      .toBe("canopy-web's lock has changed. Turn this off, or check with your administrator before keeping it on.")
  })

  it('says sharing now turns it off when canopy-web cannot be reached and the row is on', async () => {
    withServer({ available: false, on: true })
    open()
    await ready()
    expect(screen.getByTestId('canopy-web-unreachable').textContent)
      .toBe("Sharing now turns off project screens and apps, because canopy-web can't be reached right now.")
  })

  it('says how a share is sealed once it is opened', async () => {
    shareFormat.mockReturnValue({ v: 1, why: 'eva-cloud can’t take RSA-4096 yet' })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    expect((await screen.findByTestId('share-format')).textContent).toBe('This share is sealed with classical P-256 keys, not '
      + 'RSA-4096, because eva-cloud can’t take RSA-4096 yet. Share again once that changes to move it to RSA-4096.')
  })
})

describe('the old sharing address', () => {
  it('redirects to the connection’s page, keeping its query', async () => {
    renderWithRouter(
      <Routes>
        <Route path="/w/:workspace/connections/:id/share" element={<ShareConnectionRedirect />} />
        <Route path="*" element={<Where />} />
      </Routes>,
      { at: '/w/dimagi/connections/c1/share?return_to=%2Fsettings%2Fconnections&agent=eva' },
    )
    expect((await screen.findByTestId('where')).textContent).toBe('/w/dimagi/connections/c1?return_to=%2Fsettings%2Fconnections&agent=eva')
  })

  it('an emailed link opens the page itself', async () => {
    open('?return_to=%2Fsettings', '/w/dimagi/connections/c1/share')
    expect(await screen.findByTestId('connection-page')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Done' }).getAttribute('href')).toBe('/settings')
  })
})

describe('safeReturnTo', () => {
  it.each([
    ['/settings/connections', '/settings/connections'],
    ['/w/dimagi/settings?x=1', '/w/dimagi/settings?x=1'],
    ['https://evil.example/x', '/settings'],
    ['//evil.example/x', '/settings'],
    ['/\\evil.example', '/settings'],
    ['javascript:alert(1)', '/settings'],
    ['', '/settings'],
    [null, '/settings'],
  ])('%s -> %s', (given, want) => expect(safeReturnTo(given)).toBe(want))
})

describe("ConnectionPage: an agent it is shared with that can't use it yet", () => {
  const BOARD = { slug: 'board-1a2b', name: 'Board', shared: true, tool_classes: ['read'], waiting: [], left: [],
    agents: [{ id: '50', slug: 'adv-one', name: 'Advisor One' }, { id: '51', slug: 'adv-two', name: 'Advisor Two' }] }
  const viaBoard = BOARD.agents.map((a) => ({ ...a, via_team: BOARD.slug, tool_classes: ['read'], may_remove: false }))
  const UNVOUCHED_EVA = { target: T2, runner_name: 'eva-cloud', agent_id: '12', why: NOT_VOUCHED }

  it('says so beside each agent and counts them on its team, without unlocking', async () => {
    const { state } = SHARED([HAL], {
      teams: [BOARD], agents: [EVA, HAL, ...BOARD.agents], granted: [...lentTo(HAL), ...viaBoard],
      unreachable: [{ agent: 'adv-one', reason: 'unvouched' }, { agent: 'adv-two', reason: 'unvouched' },
        { agent: 'hal', reason: 'lapsed' }],
    })
    getShareState.mockResolvedValue(state)
    open()
    await ready()
    const team = screen.getByTestId('shared-with-team-board-1a2b')
    expect(team.textContent).toContain("2 of 2 agents can't use it yet")
    expect(within(team).getAllByText("Can't use it yet: confirm the runners it runs on")).toHaveLength(2)
    expect(screen.getByTestId('shared-with-agent-40').textContent).toContain('No longer in force')
    expect(screen.getByTestId('confirm-prompt').textContent).toContain("2 agents can't use it yet. Confirm the runners they run on.")
    expect(screen.getByRole('button', { name: 'Confirm runners' })).toBeTruthy()
    expect(unlock).not.toHaveBeenCalled()
    expect(openForOwner).not.toHaveBeenCalled()
  })

  it('shows no confirm button when nothing that may hold it runs the agent', async () => {
    const { state } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'no_machine' }] })
    getShareState.mockResolvedValue(state)
    open()
    await ready()
    expect(screen.getByTestId('shared-with-agent-12').textContent)
      .toContain("Can't use it yet: no runner that may hold it runs this agent")
    expect(screen.queryByTestId('confirm-prompt')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Confirm runners' })).toBeNull()
  })

  it('Confirm runners asks for the passkey once, lists the machines, then vouches and shares again', async () => {
    const { state, statement } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    leftOut.mockReturnValue([UNVOUCHED_EVA])
    endorseReaders.mockResolvedValue(2)
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm runners' }))
    const panel = await screen.findByTestId('confirm-computers')
    expect(panel.textContent).toContain('eva-cloud')
    expect(panel.textContent).toContain('BBBB BBBB')
    expect(panel.textContent).toContain('runs Eva')
    expect(panel.textContent).toContain('Confirm only if you know they run Eva.')
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(putShare).not.toHaveBeenCalled()
    // Once vouched and shared again, the server says everyone can use it.
    getShareState.mockResolvedValue({ ...state, unreachable: [] })
    leftOut.mockReturnValue([])
    fireEvent.click(await enabled(within(panel).getByRole('button', { name: 'Confirm this runner' })))
    await waitFor(() => expect(endorseReaders).toHaveBeenCalledWith('eva', '12', ME, [
      expect.objectContaining({ kind: 'member', target: '7' }),
      expect.objectContaining({ kind: 'device', target: T2 }),
    ]))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.queryByTestId('confirm-computers')).toBeNull())
    expect(screen.queryByTestId('confirm-prompt')).toBeNull()
    expect(screen.getByTestId('shared-with-agent-12').textContent).not.toContain("Can't use it yet")
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('a confirmation the server still does not count keeps the panel open and says who is left out', async () => {
    const { state, statement } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    leftOut.mockReturnValue([UNVOUCHED_EVA])
    endorseReaders.mockResolvedValue(2)
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm runners' }))
    const panel = await screen.findByTestId('confirm-computers')
    fireEvent.click(await enabled(within(panel).getByRole('button', { name: 'Confirm this runner' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/not everyone can use it yet\. eva can't use it yet: confirm the runners it runs on\./))
      .toBeTruthy()
    expect(screen.getByTestId('confirm-computers')).toBeTruthy()
  })

  it('a vouch that fails is said, and nothing is shared', async () => {
    const { state, statement } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    leftOut.mockReturnValue([UNVOUCHED_EVA])
    endorseReaders.mockRejectedValue(new Error('eva: device x is not a current reader'))
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm runners' }))
    const panel = await screen.findByTestId('confirm-computers')
    fireEvent.click(await enabled(within(panel).getByRole('button', { name: 'Confirm this runner' })))
    expect(await screen.findByText('eva: device x is not a current reader')).toBeTruthy()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('with nothing this browser can confirm, says nothing was saved and who is still left out', async () => {
    const { state, statement } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValue(state)
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    leftOut.mockReturnValue([])
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm runners' }))
    const panel = await screen.findByTestId('confirm-computers')
    expect(panel.textContent).toContain('nothing was saved')
    expect(panel.textContent).toContain("eva can't use it yet: confirm the runners it runs on.")
  })

  it('confirming computers sets up no vault the owner was not shown', async () => {
    const { state, statement } = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValueOnce(state).mockResolvedValue({ ...state, vault_setup: ['adv-one'] })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    leftOut.mockReturnValue([UNVOUCHED_EVA])
    endorseReaders.mockResolvedValue(2)
    open()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm runners' }))
    const panel = await screen.findByTestId('confirm-computers')
    fireEvent.click(await enabled(within(panel).getByRole('button', { name: 'Confirm this runner' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    expect(makeFirstKey).not.toHaveBeenCalled()
  })

  it('an add that leaves the agent unvouched goes straight on to confirming its computers, with the key in hand', async () => {
    const after = SHARED([EVA], { unreachable: [{ agent: 'eva', reason: 'unvouched' }] })
    getShareState.mockResolvedValueOnce(STATE).mockResolvedValue(after.state)
    openForOwner.mockResolvedValueOnce({ account: ACCOUNT, statement: null }).mockResolvedValue({ account: ACCOUNT, statement: after.statement })
    leftOut.mockReturnValue([UNVOUCHED_EVA])
    endorseReaders.mockResolvedValue(2)
    open()
    await ready()
    fireEvent.click(await shareChoice('Add agent Eva'))
    const panel = await screen.findByTestId('confirm-computers')
    expect(panel.textContent).toContain('eva-cloud')
    expect(screen.queryByTestId('confirm-prompt')).toBeNull()
    expect(putShare).toHaveBeenCalledTimes(1)
    getShareState.mockResolvedValue({ ...after.state, unreachable: [] })
    leftOut.mockReturnValue([])
    fireEvent.click(await enabled(within(panel).getByRole('button', { name: 'Confirm this runner' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByTestId('confirm-computers')).toBeNull())
    expect(endorseReaders).toHaveBeenCalledTimes(1)
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('adding a team names the vaults it would set up before the passkey, and sets up only those', async () => {
    const team = { ...BOARD, shared: false }
    const { state, statement } = SHARED([], { owner_agent: EVA, teams: [team], agents: [EVA, ...BOARD.agents],
      vault_setup_on_add: ['adv-one', 'adv-two'] })
    const before = partial<ShareStateOut>({ ...state, statement: { ...statement, agents: ['12'] } })
    const lent = partial<ShareStateOut>({ ...before, teams: [BOARD], granted: viaBoard, statement: { ...statement, agents: ['12', '50', '51'] },
      vault_setup: ['adv-one', 'adv-two'], vault_setup_on_add: [] })
    getShareState.mockResolvedValueOnce(before).mockResolvedValueOnce(lent).mockResolvedValue({ ...lent, vault_setup: [] })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement: lent.statement })
    makeFirstKey.mockResolvedValue(true)
    open()
    await ready()
    fireEvent.click(await shareChoice('Add team Board'))
    const ask = await screen.findByTestId('vault-setup-confirm')
    expect(ask.textContent).toContain('This share also sets up the vaults of adv-one, adv-two')
    expect(unlock).not.toHaveBeenCalled()
    expect(putShare).not.toHaveBeenCalled()
    fireEvent.click(await enabled(within(ask).getByRole('button', { name: 'Continue with your passkey' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(makeFirstKey).toHaveBeenCalledTimes(2))
    expect(makeFirstKey.mock.calls.map((c) => c[0])).toEqual(['adv-one', 'adv-two'])
    expect(screen.queryByTestId('vault-setup-confirm')).toBeNull()
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('cancelling the vault set-up shares nothing', async () => {
    const team = { ...BOARD, shared: false }
    const { state, statement } = SHARED([], { owner_agent: EVA, teams: [team], agents: [EVA, ...BOARD.agents],
      vault_setup_on_add: ['adv-two'] })
    getShareState.mockResolvedValue({ ...state, statement: { ...statement, agents: ['12'] } })
    open()
    await ready()
    fireEvent.click(await shareChoice('Add team Board'))
    const ask = await screen.findByTestId('vault-setup-confirm')
    expect(ask.textContent).toContain('This share also sets up adv-two’s vault')
    fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByTestId('vault-setup-confirm')).toBeNull())
    expect(unlock).not.toHaveBeenCalled()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('adding a team whose agents end up unvouched goes straight on to confirming', async () => {
    const team = { ...BOARD, shared: false }
    const { state, statement } = SHARED([], { owner_agent: EVA, teams: [team], agents: [EVA, ...BOARD.agents],
      candidates: [...STATE.candidates, { kind: 'device', target: T2, agent_id: '50', runner_name: 'board-box', mine: false, public_jwk: {} }] })
    const before = partial<ShareStateOut>({ ...state, statement: { ...statement, agents: ['12'] } })
    getShareState.mockResolvedValueOnce(before).mockResolvedValue({
      ...before, teams: [BOARD], granted: viaBoard, statement: { ...statement, agents: ['12', '50', '51'] },
      unreachable: [{ agent: 'adv-one', reason: 'unvouched' }],
    })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement: { ...statement, agents: ['12', '50', '51'] } })
    open()
    await ready()
    leftOut.mockReturnValue([{ target: T2, runner_name: 'board-box', agent_id: '50', why: NOT_VOUCHED }])
    fireEvent.click(await shareChoice('Add team Board'))
    const panel = await screen.findByTestId('confirm-computers')
    expect(panel.textContent).toContain('board-box')
    expect(unlock).toHaveBeenCalledTimes(1)
  })
})

describe('ConnectionPage: agents a fleet the owner approved runs', () => {
  const BOARD = { slug: 'board-1a2b', name: 'Board', shared: true, tool_classes: ['read'], waiting: [], left: [],
    agents: [{ id: '50', slug: 'adv-one', name: 'Advisor One' }, { id: '51', slug: 'adv-two', name: 'Advisor Two' }] }
  const viaBoard = BOARD.agents.map((a) => ({ ...a, via_team: BOARD.slug, tool_classes: ['read'], may_remove: false }))
  const chartered = () => SHARED([EVA], {
    teams: [BOARD], agents: [EVA, ...BOARD.agents], granted: [...lentTo(EVA), ...viaBoard],
    unreachable: [{ agent: 'adv-one', reason: 'share_again' }, { agent: 'adv-two', reason: 'share_again' }],
    vault_setup: ['adv-one', 'adv-two'],
  })

  it('asks for one share with the passkey, and never to confirm computers', async () => {
    getShareState.mockResolvedValue(chartered().state)
    open()
    await ready()
    expect(screen.getByTestId('share-again-prompt').textContent)
      .toContain("2 agents can't use it yet, and the vaults of adv-one, adv-two need setting up. Share again with your passkey to do both.")
    expect(screen.getAllByText("Can't use it yet: share again with your passkey")).toHaveLength(2)
    expect(screen.queryByTestId('confirm-prompt')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Confirm runners' })).toBeNull()
    expect(unlock).not.toHaveBeenCalled()
  })

  it('one touch shares again and sets up each vault with the same key', async () => {
    const { state, statement } = chartered()
    getShareState.mockResolvedValueOnce(state).mockResolvedValueOnce(state)
      .mockResolvedValue({ ...state, unreachable: [], vault_setup: [] })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    makeFirstKey.mockResolvedValue(true)
    open()
    await ready()
    fireEvent.click(await enabled(within(screen.getByTestId('share-again-prompt')).getByRole('button', { name: 'Share again with your passkey' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(makeFirstKey).toHaveBeenCalledTimes(2))
    expect(makeFirstKey.mock.calls.map((c) => c[0])).toEqual(['adv-one', 'adv-two'])
    // The key the share unlocked, not a second passkey.
    expect(await (makeFirstKey.mock.calls[0][1] as () => Promise<unknown>)()).toBe(ME)
    await waitFor(() => expect(screen.queryByTestId('share-again-prompt')).toBeNull())
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('a vault it could not set up does not undo the share, and says where to finish', async () => {
    const { state, statement } = chartered()
    getShareState.mockResolvedValueOnce(state).mockResolvedValueOnce(state)
      .mockResolvedValue({ ...state, unreachable: [], vault_setup: ['adv-two'] })
    openForOwner.mockResolvedValue({ account: ACCOUNT, statement })
    makeFirstKey.mockImplementation(async (slug: string) => {
      if (slug === 'adv-two') throw new Error('no')
      return true
    })
    open()
    await ready()
    fireEvent.click(await enabled(within(screen.getByTestId('share-again-prompt')).getByRole('button', { name: 'Share again with your passkey' })))
    await waitFor(() => expect(putShare).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/adv-two’s vault could not be set up \(no\)/)).toBeTruthy()
  })
})
