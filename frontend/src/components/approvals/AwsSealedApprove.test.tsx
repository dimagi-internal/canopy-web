// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

const approveSealedGrant = vi.fn()
const machinesToSealTo = vi.fn()
const makeSealedSession = vi.fn()
const putSealedSession = vi.fn<typeof AwsSealedApi.putSealedSession>()
const vouchForMachineKeys = vi.fn()
const unlock = vi.fn()
const getAwsGrant = vi.fn<typeof AwsSealedApi.getAwsGrant>()
vi.mock('@/aws/sealedSession', () => ({
  approveSealedGrant: (...a: unknown[]) => approveSealedGrant(...a),
  machinesToSealTo: (...a: unknown[]) => machinesToSealTo(...a),
  makeSealedSession: (...a: unknown[]) => makeSealedSession(...a),
  vouchForMachineKeys: (...a: unknown[]) => vouchForMachineKeys(...a),
  selfOf: (ks: { user_id: string }) => ({ userId: ks.user_id, publicJwk: {} }),
  SealedSessionError: class extends Error {},
}))
vi.mock(import('@/api/awsSealed'), () => ({
  getAwsGrant: (...a) => getAwsGrant(...a),
  getSealing: async () => partial({ grant: 5, machines: {} }),
  putSealedSession: (...a) => putSealedSession(...a),
}))
vi.mock(import('@/api/vault'), () => ({ getKeyset: async () => partial({ user_id: '7' }) }))
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: () => unlock(), element: null }) }))
vi.mock('@/vault/UnlockPrompt', () => ({ useUnlockPrompt: () => ({ prompt: vi.fn(), element: null }) }))
vi.mock('@/vault/trust', () => ({ savePins: vi.fn() }))

import { MemoryRouter } from 'react-router-dom'
import type { ApprovalCard } from '@/api/approvals'
import { AwsSealedApprove } from './AwsSealedApprove'
import type * as AwsSealedApi from '@/api/awsSealed'
import type { AwsRoleRequest } from '@/api/awsSealed'
import { partial } from '@/testing/partial'

const CARD = { id: 9, can_decide: true, status: 'pending' } as unknown as ApprovalCard
const STEP = { agent: 'ace', request: 5 }
const SESSION = { valueZk: 'zks1:x', expiresAt: '2030-01-01T01:00:00Z' }

const inMinutes = (m: number) => new Date(Date.now() + m * 60_000).toISOString()
const grant = (ends: number, keysEnd: number) => partial<AwsRoleRequest>({
  id: 5, status: 'approved', expires_at: inMinutes(ends), sealed_session_expires_at: inMinutes(keysEnd),
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AwsSealedApprove', () => {
  it('approves in one step: the grant, its keys and the approval together', async () => {
    approveSealedGrant.mockResolvedValue({ kind: 'approved', card: { ...CARD, status: 'done' }, session: SESSION })
    const onCard = vi.fn()
    render(<AwsSealedApprove card={CARD} step={STEP} comment="ok" onCard={onCard} />)
    expect(screen.getByTestId('aws-sealed-approve').textContent).toContain('One passkey touch approves')
    fireEvent.click(screen.getByTestId('aws-sealed-run'))
    await waitFor(() => expect(screen.getByTestId('aws-sealed-done')).toBeTruthy())
    expect(approveSealedGrant).toHaveBeenCalledTimes(1)
    expect(approveSealedGrant.mock.calls[0].slice(0, 2)).toEqual([9, 'ok'])
    expect(onCard).toHaveBeenCalledWith({ ...CARD, status: 'done' })
    expect(putSealedSession).not.toHaveBeenCalled()   // the approval carried the session
  })

  it('asks about people not trusted yet, then approves with them accepted', async () => {
    approveSealedGrant
      .mockResolvedValueOnce({ kind: 'trust', people: [{ by: '9', email: 'bo@dimagi.com', jkt: 'abcd', status: 'new', covers: [] }] })
      .mockResolvedValueOnce({ kind: 'approved', card: CARD, session: SESSION })
    render(<AwsSealedApprove card={CARD} step={STEP} comment="" onCard={() => undefined} />)
    fireEvent.click(screen.getByTestId('aws-sealed-run'))
    expect((await screen.findByTestId('trust-people')).textContent).toContain('bo@dimagi.com')
    fireEvent.click(screen.getByTestId('trust-people-accept'))
    await waitFor(() => expect(screen.getByTestId('aws-sealed-done')).toBeTruthy())
    expect([...approveSealedGrant.mock.calls[1][2]]).toEqual(['9'])
  })

  it('shows an RSA key nobody confirmed, then approves with it confirmed', async () => {
    approveSealedGrant
      .mockResolvedValueOnce({ kind: 'keys', keys: [{ kid: 'onqU6Y2Z79oG9qiX', machines: ['box-1', 'box-2'], fleet: {
        id: 'f1', name: 'dimagi-fleet-1', workspace: 'dimagi', rsa_approved_by: 'jj@dimagi.com', rsa_approved_at: '2026-12-05T12:00:00Z' } }] })
      .mockResolvedValueOnce({ kind: 'approved', card: CARD, session: SESSION })
    render(<MemoryRouter><AwsSealedApprove card={CARD} step={STEP} comment="" onCard={() => undefined} /></MemoryRouter>)
    fireEvent.click(screen.getByTestId('aws-sealed-run'))
    const prompt = await screen.findByTestId('confirm-machine-keys')
    expect(prompt.textContent).toContain('ONQU 6Y2Z 79OG 9QIX')
    // The fleet they approved, never a list of machines they cannot place.
    expect(prompt.textContent).toContain('ace runs on the fleet dimagi-fleet-1')
    expect(prompt.textContent).toContain('jj@dimagi.com approved this key')
    expect(prompt.textContent).not.toContain('box-1')
    expect(prompt.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/settings/topology/fleets/f1')
    fireEvent.click(screen.getByTestId('confirm-machine-keys-accept'))
    await waitFor(() => expect(screen.getByTestId('aws-sealed-done')).toBeTruthy())
    expect([...approveSealedGrant.mock.calls[1][4]]).toEqual(['onqU6Y2Z79oG9qiX'])
    expect(screen.queryByTestId('confirm-machine-keys')).toBeNull()
  })

  it('a refusal says why and leaves the button to try again', async () => {
    approveSealedGrant.mockRejectedValue(new Error('The passkey step was unsuccessful.'))
    render(<AwsSealedApprove card={CARD} step={STEP} comment="" onCard={() => undefined} />)
    fireEvent.click(screen.getByTestId('aws-sealed-run'))
    expect((await screen.findByTestId('aws-sealed-error')).textContent).toContain('unsuccessful')
    expect(screen.getByTestId('aws-sealed-run')).toBeTruthy()
  })

  it('renewing makes new keys with one touch and hands them over, never approving again', async () => {
    getAwsGrant.mockResolvedValue(grant(120, 20))
    unlock.mockResolvedValue({ userId: '7', publicJwk: {} })
    machinesToSealTo.mockResolvedValue({ to: [{ kind: 'device', target: 't', publicJwk: {} }], vouch: ['k1'] })
    makeSealedSession.mockResolvedValue(SESSION)
    putSealedSession.mockResolvedValue(partial({}))
    render(<AwsSealedApprove card={{ ...CARD, status: 'done', can_decide: false }} step={STEP} comment="" renew
                             onCard={() => undefined} />)
    fireEvent.click(await screen.findByTestId('aws-sealed-run'))
    await waitFor(() => expect(screen.getByTestId('aws-sealed-done')).toBeTruthy())
    expect(unlock).toHaveBeenCalledTimes(1)
    expect(approveSealedGrant).not.toHaveBeenCalled()
    expect(putSealedSession).toHaveBeenCalledWith('ace', 5, { value_zk: 'zks1:x', expires_at: '2030-01-01T01:00:00Z' })
    expect(vouchForMachineKeys.mock.calls[0][2]).toEqual(['k1'])
  })

  it('renewing asks about a key before the touch, so it still takes one', async () => {
    getAwsGrant.mockResolvedValue(grant(120, 20))
    unlock.mockResolvedValue({ userId: '7', publicJwk: {} })
    machinesToSealTo
      .mockResolvedValueOnce({ keys: [{ kid: 'onqU6Y2Z79oG9qiX', machines: ['my-laptop'] }] })
      .mockResolvedValueOnce({ to: [], vouch: ['onqU6Y2Z79oG9qiX'] })
    makeSealedSession.mockResolvedValue(SESSION)
    putSealedSession.mockResolvedValue(partial({}))
    render(<AwsSealedApprove card={{ ...CARD, status: 'done', can_decide: false }} step={STEP} comment="" renew
                             onCard={() => undefined} />)
    fireEvent.click(await screen.findByTestId('aws-sealed-run'))
    expect((await screen.findByTestId('confirm-machine-keys')).textContent).toContain('ace runs on my-laptop')
    expect(unlock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('confirm-machine-keys-accept'))
    await waitFor(() => expect(screen.getByTestId('aws-sealed-done')).toBeTruthy())
    expect(unlock).toHaveBeenCalledTimes(1)
  })

  it('an approved grant whose keys last as long as it does says so, with no button to press', async () => {
    getAwsGrant.mockResolvedValue(grant(15, 15))
    render(<AwsSealedApprove card={{ ...CARD, status: 'done', can_decide: false }} step={STEP} comment="" renew
                             onCard={() => undefined} />)
    expect((await screen.findByTestId('aws-sealed-held')).textContent).toContain('nothing more to do')
    expect(screen.queryByTestId('aws-sealed-run')).toBeNull()
  })

  it('never offers new keys when too little of the grant is left for AWS to make them', async () => {
    getAwsGrant.mockResolvedValue(grant(8, 2))
    render(<AwsSealedApprove card={{ ...CARD, status: 'done', can_decide: false }} step={STEP} comment="" renew
                             onCard={() => undefined} />)
    await screen.findByTestId('aws-sealed-held')
    expect(screen.queryByTestId('aws-sealed-run')).toBeNull()
  })
})
