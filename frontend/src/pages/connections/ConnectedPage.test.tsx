// @vitest-environment jsdom
import { StrictMode } from 'react'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useLocation } from 'react-router-dom'
import { withRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const getShareState = vi.fn<typeof ConnectionsApi.getShareState>()
const putShare = vi.fn<typeof ConnectionsApi.putShare>()
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  getShareState: (...a) => getShareState(...a),
  putShare: (...a) => putShare(...a),
}))

const unlock = vi.fn()
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock, element: null }) }))

const openForOwner = vi.fn()
const trustFor = vi.fn()
const buildShare = vi.fn()
vi.mock('@/vault/connectionShare', async (orig) => ({
  ...(await orig<typeof import('@/vault/connectionShare')>()),
  openForOwner: (...a: unknown[]) => openForOwner(...a),
  trustFor: (...a: unknown[]) => trustFor(...a),
  buildShare: (...a: unknown[]) => buildShare(...a),
}))

const endorseReaders = vi.fn()
vi.mock('@/vault/endorsements', async (orig) => ({
  ...(await orig<typeof import('@/vault/endorsements')>()),
  endorseReaders: (...a: unknown[]) => endorseReaders(...a),
}))

const reportConnect = vi.fn()
vi.mock('@/vault/connectReport', async (orig) => ({
  ...(await orig<typeof import('@/vault/connectReport')>()),
  reportConnect: (r: unknown) => reportConnect(r),
}))

import { ConnectedPage, computersLine } from './ConnectedPage'
import { ApiError } from '@/api/problem'
import type * as ConnectionsApi from '@/api/connections'
import type { ShareStateOut } from '@/api/connections'
import { partial } from '@/testing/partial'

const T = 'B'.repeat(43)
const SERVER = {
  available: true, thumbprint: 'T', public_jwk: {}, on: true, statements_enabled: true, provider_calls: true, reachable: true,
}
const EVA = { id: '12', slug: 'eva', name: 'Eva' }
const STATE = partial<ShareStateOut>({
  id: 'c1', provider: 'salesforce', account_label: 'jj@dimagi.com', state: 'unshared', owner_agent: null, server: SERVER,
  agents: [EVA, { id: '40', slug: 'hal', name: 'Hal' }],
  candidates: [{ kind: 'device', target: T, agent_id: '12', runner_name: 'eva-cloud', mine: false, public_jwk: {} }],
})
const AGENT_STATE = partial<ShareStateOut>({ ...STATE, owner_agent: EVA })
const ME = { userId: '7', scalar: new Uint8Array(32) }
const READY_TRUST = {
  owner: { userId: '7', publicJwk: {}, jkt: 'j' },
  keys: new Map([[T, {}]]),
  assessments: new Map([['12', { endorsers: [], sealTo: [{ kind: 'device', target: T }] }]]),
}
const UNVOUCHED_TRUST = { ...READY_TRUST, assessments: new Map([['12', { endorsers: [], sealTo: [] }]]) }
const ASK_TRUST = {
  ...READY_TRUST,
  assessments: new Map([['12', { sealTo: [], endorsers: [{ by: '9', email: 'ada@dimagi.com', jkt: T, status: 'new', covers: [`device:${T}`] }] }]]),
}

function Where() {
  const l = useLocation()
  return <p data-testid="where">{l.pathname + l.search}</p>
}
const BACK = '?return_to=%2Fsettings%2Fconnections'
function open(query = BACK, strict = false) {
  const ui = withRouter(<><ConnectedPage /><Where /></>, {
    at: `/w/dimagi/connections/c1/connected${query}`, path: '/w/:workspace/connections/:id/connected',
  })
  return render(strict ? <StrictMode>{ui}</StrictMode> : ui)
}
const arrive = (strict = false) => open(`${BACK}&just_connected=1`, strict)
const href = (name: string | RegExp) => screen.getByRole('link', { name }).getAttribute('href')
const STORED = 'Connected Eva as jj@dimagi.com. Eva can use it now.'
const TAP = 'Signed in as jj@dimagi.com. Finish to lock it in your vault for Eva, with your passkey.'

beforeEach(() => {
  getShareState.mockResolvedValue(STATE)
  unlock.mockResolvedValue(ME)
  openForOwner.mockResolvedValue({ account: {}, statement: null })
  trustFor.mockResolvedValue(READY_TRUST)
  buildShare.mockResolvedValue({ share: { sig: 's' }, leftOut: [] })
  putShare.mockResolvedValue(partial({}))
  endorseReaders.mockResolvedValue(2)
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('ConnectedPage, a person’s connection', () => {
  it('person sees Done and no Choose', async () => {
    getShareState.mockResolvedValue({ ...STATE, server: { ...SERVER, on: false, reachable: false } })
    open()
    expect(await screen.findByText('Connected as jj@dimagi.com and stored in your vault. Nothing uses it yet.')).toBeTruthy()
    expect(href('Done')).toBe('/settings/connections')
    expect(href('Share it with agents or your computers')).toBe(
      '/w/dimagi/connections/c1?return_to=%2Fsettings%2Fconnections',
    )
    expect(screen.queryByText(/choose/i)).toBeNull()
    expect(screen.queryByRole('link', { name: 'Choose' })).toBeNull()
  })

  it('a person’s connection with the key on keeps its wording', async () => {
    open()
    expect(await screen.findByText(
      'Connected as jj@dimagi.com and stored in your vault. Project screens and apps you use can use it now.',
    )).toBeTruthy()
    expect(href('Done')).toBe('/settings/connections')
    expect(href('Share it with agents or your computers')).toContain('/connections/c1?')
  })

  it('a person’s connection makes no prompt, even just after the sign-in', async () => {
    arrive()
    await screen.findByText(/stored in your vault/)
    expect(unlock).not.toHaveBeenCalled()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('passes the agent it was asked for through to its Share link', async () => {
    open(`${BACK}&agent=eva`)
    await screen.findByText(/Connected as/)
    expect(href('Share it with agents or your computers')).toBe(
      '/w/dimagi/connections/c1?return_to=%2Fsettings%2Fconnections&agent=eva',
    )
  })

  it('a provider canopy-web never calls gets the off wording, even if the row says on', async () => {
    getShareState.mockResolvedValue({ ...STATE, provider: 'google', server: { ...SERVER, provider_calls: false } })
    open()
    expect(await screen.findByText('Connected as jj@dimagi.com and stored in your vault. Nothing uses it yet.')).toBeTruthy()
  })

  it("on but not reachable: says canopy-web couldn't be reached, never that screens can use it", async () => {
    getShareState.mockResolvedValue({ ...STATE, server: { ...SERVER, on: true, reachable: false } })
    open()
    expect(await screen.findByText(
      "Connected as jj@dimagi.com. canopy-web couldn't be reached to turn on project screens and apps.",
    )).toBeTruthy()
    expect(screen.queryByText(/can use it now/)).toBeNull()
    expect(screen.queryByText(/choose/i)).toBeNull()
    expect(href('Done')).toBe('/settings/connections')
  })

  it("the key can't be read right now: says so, with a person's links", async () => {
    getShareState.mockResolvedValue({ ...STATE, server: { ...SERVER, on: true, reachable: null } })
    open()
    expect(await screen.findByText(
      "Connected as jj@dimagi.com. canopy-web can't be reached right now, so project screens and apps may not work for a moment.",
    )).toBeTruthy()
    expect(href('Share it with agents or your computers')).toContain('/connections/c1?')
    expect(href('Done')).toBe('/settings/connections')
  })

  it('an empty account name falls back to the account id, never "Connected as ."', async () => {
    getShareState.mockResolvedValue({ ...STATE, account_label: '', account_id: '00Dxx/005yy' })
    open()
    expect(await screen.findByText(/^Connected as 00Dxx\/005yy and stored/)).toBeTruthy()
  })

  it('an unsafe return_to falls back to Settings for Done', async () => {
    open('?return_to=%2F%2Fevil.test')
    await screen.findByText(/Connected as/)
    expect(href('Done')).toBe('/settings')
  })

  it("when the connection can't be read here (someone without the key), says Connected with Done", async () => {
    getShareState.mockRejectedValue(new ApiError(403, 'x', { status: 403, code: 'not_the_owner_key', error: 'not_the_owner_key' }))
    arrive()
    expect(await screen.findByText('Connected.')).toBeTruthy()
    expect(href('Done')).toBe('/settings/connections')
    expect(unlock).not.toHaveBeenCalled()
  })
})

describe('ConnectedPage, an agent’s connection', () => {
  beforeEach(() => getShareState.mockResolvedValue(AGENT_STATE))

  it('names the machines once it has finished, and asks for nothing else', async () => {
    getShareState.mockResolvedValue(AGENT_STATE)
    arrive()
    expect(await screen.findByText("It's on Eva's runner: eva-cloud.")).toBeTruthy()
    expect(screen.getByRole('heading').textContent).toBe('Connected')
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('link', { name: /Share/ })).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('a browser that wants a tap before the passkey prompt: one step left, never connected or failed', async () => {
    getShareState.mockResolvedValue(AGENT_STATE)
    unlock.mockRejectedValueOnce(new DOMException('not allowed', 'NotAllowedError'))
    arrive()
    expect(await screen.findByText(TAP)).toBeTruthy()
    expect(screen.getByRole('heading').textContent).toBe('One step left')
    expect(screen.queryByRole('link', { name: 'Done' })).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getByRole('button', { name: 'Finish' })).toBeTruthy()
    expect(href('Cancel')).toBe('/settings/connections')
  })

  it('agent stores automatically on arrival with no click', async () => {
    arrive()
    expect(await screen.findByText(STORED)).toBeTruthy()
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(putShare).toHaveBeenCalledWith('c1', { sig: 's' })
    expect(href('Done')).toBe('/settings/connections')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('shows what it is doing while it stores', async () => {
    unlock.mockReturnValue(new Promise(() => {}))
    arrive()
    expect(await screen.findByText("Signed in as jj@dimagi.com. Finishing the connection for Eva…")).toBeTruthy()
  })

  it('shares with only the agent and no computers, canopy-web only when the row has it on', async () => {
    arrive()
    await screen.findByText(STORED)
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12'], myComputers: [], canopyWeb: true })
    cleanup()
    vi.clearAllMocks()
    getShareState.mockResolvedValue({ ...AGENT_STATE, server: { ...SERVER, on: false } })
    unlock.mockResolvedValue(ME)
    openForOwner.mockResolvedValue({ account: {}, statement: null })
    trustFor.mockResolvedValue(READY_TRUST)
    buildShare.mockResolvedValue({ share: { sig: 's' }, leftOut: [] })
    arrive()
    await screen.findByText(STORED)
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12'], myComputers: [], canopyWeb: false })
  })

  it('does it only once', async () => {
    arrive(true)
    await screen.findByText(STORED)
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(putShare).toHaveBeenCalledTimes(1)
  })

  it('takes just_connected off the address once read', async () => {
    arrive()
    await screen.findByText(STORED)
    expect(screen.getByTestId('where').textContent).not.toContain('just_connected')
    expect(screen.getByTestId('where').textContent).toContain('return_to=%2Fsettings%2Fconnections')
  })

  it("a reload without just_connected doesn't prompt", async () => {
    open()
    expect(await screen.findByRole('button', { name: 'Finish' })).toBeTruthy()
    expect(unlock).not.toHaveBeenCalled()
    expect(href('Cancel')).toBe('/settings/connections')
  })

  it("a passkey prompt the browser wouldn't open by itself: Finish opens it, and stores", async () => {
    unlock.mockRejectedValueOnce(new DOMException('not allowed', 'NotAllowedError'))
    arrive()
    const button = await screen.findByRole('button', { name: 'Finish' })
    expect(href('Cancel')).toBe('/settings/connections')
    expect(putShare).not.toHaveBeenCalled()
    fireEvent.click(button)
    expect(await screen.findByText(STORED)).toBeTruthy()
    expect(unlock).toHaveBeenCalledTimes(2)
  })

  it('reports how each attempt ended, with the step it reached', async () => {
    unlock.mockRejectedValueOnce(new DOMException('not allowed', 'NotAllowedError'))
    arrive()
    fireEvent.click(await screen.findByRole('button', { name: 'Finish' }))
    await screen.findByText(STORED)
    expect(reportConnect.mock.calls.map(([r]) => {
      const { key, agent, step, trigger, outcome, machines } = r as Record<string, unknown>
      return { key, agent, step, trigger, outcome, machines }
    })).toEqual([
      { key: 'c1', agent: 'eva', step: 'unlock', trigger: 'arrival', outcome: 'cancelled', machines: undefined },
      { key: 'c1', agent: 'eva', step: 'store', trigger: 'tap', outcome: 'ok', machines: ['eva-cloud'] },
    ])
  })

  it('a tapped prompt that closes says so', async () => {
    unlock.mockRejectedValueOnce(new DOMException('no', 'NotAllowedError'))
    unlock.mockRejectedValueOnce(new DOMException('no', 'NotAllowedError'))
    arrive()
    fireEvent.click(await screen.findByRole('button', { name: 'Finish' }))
    expect(await screen.findByText(/The passkey prompt closed before it finished/)).toBeTruthy()
    expect(screen.getByRole('heading').textContent).toBe('Not connected')
    expect(screen.getByText("Connecting Eva didn't finish, so Eva can't use jj@dimagi.com.")).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
  })

  it('a failure shows its sentence and the button to try again', async () => {
    putShare.mockRejectedValueOnce(new Error('The server said no.'))
    arrive()
    expect((await screen.findByText('The server said no.'))).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText(STORED)).toBeTruthy()
  })

  it('an already unlocked vault makes no button at all', async () => {
    arrive()
    await screen.findByText(STORED)
    expect(screen.queryByRole('button', { name: /Try again/ })).toBeNull()
    expect(screen.queryByText(/passkey/i)).toBeNull()
  })

  it('a trust question links to Share rather than guessing', async () => {
    trustFor.mockResolvedValue(ASK_TRUST)
    arrive()
    expect(await screen.findByText(/It needs a decision from you first/)).toBeTruthy()
    expect(href('Finish connecting Eva')).toBe('/w/dimagi/connections/c1?return_to=%2Fsettings%2Fconnections')
    expect(buildShare).not.toHaveBeenCalled()
    expect(putShare).not.toHaveBeenCalled()
  })

  it('machines nobody vouched for: the owner confirms them right here, with no second passkey, then it finishes', async () => {
    getShareState.mockResolvedValue(AGENT_STATE)
    trustFor.mockResolvedValueOnce(UNVOUCHED_TRUST).mockResolvedValue(READY_TRUST)
    arrive()
    expect(await screen.findByRole('heading', { name: 'One step left' })).toBeTruthy()
    expect(screen.getByRole('status').textContent).toBe(
      'Signed in as jj@dimagi.com. Confirm the runners Eva runs on, so Eva can use it there. You do this once per runner.')
    expect(screen.getByTestId('unvouched').textContent).toContain('eva-cloud')
    expect(reportConnect).toHaveBeenCalledWith(expect.objectContaining({ outcome: 'needs_vouch', machines: ['eva-cloud'] }))
    expect(putShare).not.toHaveBeenCalled()
    // Nothing else is vouched for, so there is nothing to finish without them.
    expect(screen.queryByRole('button', { name: 'Finish without them' })).toBeNull()
    expect(href('Cancel')).toBe('/settings/connections')
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and finish' }))
    expect(await screen.findByText(STORED)).toBeTruthy()
    // The key the arrival opened confirms and stores: one passkey touch in all.
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(endorseReaders).toHaveBeenCalledWith('eva', '12', ME, [
      expect.objectContaining({ kind: 'member', target: '7' }),
      expect.objectContaining({ kind: 'device', target: T }),
    ])
    expect(putShare).toHaveBeenCalledTimes(1)
  })

  it('with one machine vouched for already, it can finish without the others', async () => {
    const U = 'C'.repeat(43)
    getShareState.mockResolvedValue(partial({ ...AGENT_STATE, candidates: [
      ...AGENT_STATE.candidates, { kind: 'device', target: U, agent_id: '12', runner_name: 'eva-fleet', mine: false, public_jwk: {} },
    ] }))
    trustFor.mockResolvedValue({ ...READY_TRUST, keys: new Map([[T, {}], [U, {}]]) })
    arrive()
    expect(await screen.findByRole('heading', { name: 'One step left' })).toBeTruthy()
    expect(screen.getByTestId('unvouched').textContent).toContain('eva-fleet')
    fireEvent.click(screen.getByRole('button', { name: 'Finish without them' }))
    expect(await screen.findByText(STORED)).toBeTruthy()
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(endorseReaders).not.toHaveBeenCalled()
    expect(putShare).toHaveBeenCalledTimes(1)
  })

  it('no machine to seal to says so, with Try again and Cancel', async () => {
    getShareState.mockResolvedValue({ ...AGENT_STATE, candidates: [] })
    trustFor.mockResolvedValue({ ...READY_TRUST, assessments: new Map([['12', { endorsers: [], sealTo: [] }]]) })
    arrive()
    expect(await screen.findByText("Connecting Eva didn't finish, so Eva can't use jj@dimagi.com. None of Eva's runners are ready. Try again once one is online.")).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
    expect(href('Cancel')).toBe('/settings/connections')
    expect(buildShare).not.toHaveBeenCalled()
  })

  it('an agent row that is already shared says it can use it', async () => {
    getShareState.mockResolvedValue({ ...AGENT_STATE, state: 'active' })
    arrive()
    expect(await screen.findByText('Eva can use it.')).toBeTruthy()
    expect(href('Done')).toBe('/settings/connections')
    expect(unlock).not.toHaveBeenCalled()
  })

  it("says canopy-web couldn't be reached, without the word choose", async () => {
    getShareState.mockResolvedValue({ ...AGENT_STATE, state: 'active', server: { ...SERVER, on: true, reachable: false } })
    open()
    expect(await screen.findByText(/canopy-web couldn't be reached to turn on project screens and apps\./)).toBeTruthy()
    expect(screen.queryByText(/choose/i)).toBeNull()
  })

  it('a reconnect keeps what was signed before: the same agents and canopy-web', async () => {
    openForOwner.mockResolvedValue({ account: {}, statement: { agents: ['12', '40'], my_computers: [], canopy_web: 'T' } })
    arrive()
    await screen.findByText(STORED)
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12', '40'], myComputers: [], canopyWeb: true })
  })

  it('an earlier choice that is no longer choosable goes to Share instead of narrowing it', async () => {
    openForOwner.mockResolvedValue({ account: {}, statement: { agents: ['99'], my_computers: [], canopy_web: 'T' } })
    arrive()
    expect(await screen.findByText(/It needs a decision from you first/)).toBeTruthy()
    expect(buildShare).not.toHaveBeenCalled()
    expect(href('Finish connecting Eva')).toContain('/connections/c1?')
  })

  it('project screens on but not nameable goes to Share, never turning them off silently', async () => {
    getShareState.mockResolvedValue({ ...AGENT_STATE, server: { ...SERVER, statements_enabled: false } })
    arrive()
    expect(await screen.findByText(/It needs a decision from you first/)).toBeTruthy()
    expect(buildShare).not.toHaveBeenCalled()
  })

  it('a row with project screens off still stores with no key at all', async () => {
    getShareState.mockResolvedValue(partial({ ...AGENT_STATE, server: { available: false, provider_calls: false, on: false, reachable: false } }))
    arrive()
    await screen.findByText(/Eva can use it now/)
    expect(buildShare.mock.calls[0][2]).toEqual({ agents: ['12'], myComputers: [], canopyWeb: false })
  })

  it("a changed canopy-web key goes to Share rather than being signed", async () => {
    openForOwner.mockResolvedValue({ account: {}, statement: { agents: ['12'], my_computers: [], canopy_web: 'OLD' } })
    arrive()
    expect(await screen.findByText(/It needs a decision from you first/)).toBeTruthy()
    expect(buildShare).not.toHaveBeenCalled()
  })

  it('a reconnect that would sign something different goes to Share', async () => {
    // Before: no canopy-web. Now the row has it on, so the share would differ from what was signed.
    openForOwner.mockResolvedValue({ account: {}, statement: { agents: ['12'], my_computers: [] } })
    arrive()
    expect(await screen.findByText(/It needs a decision from you first/)).toBeTruthy()
    expect(buildShare).not.toHaveBeenCalled()
  })

  it('the arrival try never opens the passphrase dialog; the button may', async () => {
    unlock.mockRejectedValueOnce(new DOMException('no', 'NotAllowedError'))
    arrive()
    fireEvent.click(await screen.findByRole('button', { name: 'Finish' }))
    await screen.findByText(STORED)
    expect(unlock.mock.calls[0][0]).toEqual({ passkeyOnly: true })
    expect(unlock.mock.calls[1][0]).toEqual({ passkeyOnly: false })
  })

  it('the button reads the connection again before it tries', async () => {
    putShare.mockRejectedValueOnce(new Error('The server said no.'))
    arrive()
    await screen.findByText('The server said no.')
    const before = getShareState.mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await screen.findByText(STORED)
    expect(getShareState.mock.calls.length).toBeGreaterThan(before)
  })

  it('a stale statement reads again and tries once more by itself', async () => {
    putShare.mockRejectedValueOnce(new ApiError(409, 'x', { status: 409, code: 'statement_stale', error: 'statement_stale' }))
    arrive()
    await screen.findByText(STORED)
    expect(putShare).toHaveBeenCalledTimes(2)
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('does not say canopy-web could not be reached once the share sealed to it', async () => {
    getShareState.mockResolvedValueOnce({ ...AGENT_STATE, server: { ...SERVER, reachable: false } })
    getShareState.mockResolvedValue(AGENT_STATE)
    arrive()
    expect(await screen.findByText(STORED)).toBeTruthy()
    expect(screen.queryByText(/couldn't be reached/)).toBeNull()
  })

  it('Try again after a failed store reuses the key already open: no second passkey', async () => {
    putShare.mockRejectedValueOnce(new Error('The server said no.'))
    arrive()
    await screen.findByText('The server said no.')
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await screen.findByText(STORED)
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('a confirm that fails keeps the question, saying why', async () => {
    trustFor.mockResolvedValueOnce(UNVOUCHED_TRUST).mockResolvedValue(READY_TRUST)
    endorseReaders.mockRejectedValueOnce(new Error('Could not confirm who can read this agent'))
    arrive()
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm and finish' }))
    expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'Could not confirm who can read this agent')
    expect(screen.getByRole('heading').textContent).toBe('One step left')
    expect(putShare).not.toHaveBeenCalled()
  })

  it('past three computers it counts them instead of listing', async () => {
    expect(computersLine('Eva', ['a', 'b', 'c', 'd'])).toBe("It's on 4 of Eva's runners.")
    expect(computersLine('Eva', ['a', 'b'])).toBe("It's on Eva's runners: a, b.")
    expect(computersLine('Eva', [])).toBe('')
  })
})

describe('ConnectedPage, a person reconnecting', () => {
  it('says what stopped, and offers Share again with Later', async () => {
    getShareState.mockResolvedValue({ ...STATE, statement: { agents: ['12'], my_computers: ['x'], version: 2 } })
    open()
    expect(await screen.findByText(
      'Connected as jj@dimagi.com and stored in your vault. The agents or computers that used it need it shared again.',
    )).toBeTruthy()
    expect(href('Share again')).toBe('/w/dimagi/connections/c1?return_to=%2Fsettings%2Fconnections')
    expect(href('Later')).toBe('/settings/connections')
    expect(screen.queryByRole('link', { name: 'Done' })).toBeNull()
  })
})
