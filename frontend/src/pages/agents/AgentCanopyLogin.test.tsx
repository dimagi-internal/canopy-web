// @vitest-environment jsdom
// An agent's own canopy login: one click makes it (no terminal), it renews itself, and one
// button replaces it now.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import type * as AgentsApi from '@/api/agents'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const dk = vi.hoisted(() => ({
  getPatRotation: vi.fn<typeof DeviceKeysApi.getPatRotation>(), giveCanopyLogin: vi.fn<typeof DeviceKeysApi.giveCanopyLogin>(), setPatRotation: vi.fn<typeof DeviceKeysApi.setPatRotation>(), rotatePatNow: vi.fn<typeof DeviceKeysApi.rotatePatNow>(),
}))
vi.mock(import('@/api/deviceKeys'), () => dk)
const agents = vi.hoisted(() => ({ getAgentCredentialStatus: vi.fn<typeof AgentsApi.getAgentCredentialStatus>() }))
vi.mock(import('@/api/agents'), () => agents)
const vault = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>() }))
vi.mock(import('@/api/vault'), () => vault)
const ops = vi.hoisted(() => ({ vaultKeyForFlow: vi.fn(), prepareRecoveryCode: vi.fn() }))
vi.mock('@/vault/operations', () => ops)
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('@/vault/prf')>()), browserSupportsPrf: vi.fn(async () => true) }))

const { AgentCanopyLogin } = await import('./AgentCanopyLogin')

const ROTATION = { enabled: true, period_days: 30, last_rotated_at: null, next_due_at: null, enabled_by_email: '', history: [] }
const stored = (set: boolean) => agents.getAgentCredentialStatus.mockResolvedValue(
  set ? partial([{ name: 'CANOPY_WEB_PAT', set: true }]) : [])

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const WAITING = { purpose: 'canopy_login', approval_id: 9, approval_key: 'APR-9', approval_path: '/w/family/approvals/9',
                  approval_url: 'https://c/w/family/approvals/9', requested_at: '2026-12-21T10:00:00Z', may_approve: true }

describe('AgentCanopyLogin', () => {
  it('files the login for approval, and sends whoever may approve it straight to its page', async () => {
    stored(false)
    dk.getPatRotation.mockResolvedValue({ ...ROTATION, enabled: false, waiting: null })
    vault.getKeyset.mockResolvedValue(partial({ exists: true }))
    dk.giveCanopyLogin.mockResolvedValue(partial({ user_email: 'scout@marshellis.com', created_user: true, token_id: 1,
                                           rotation_enabled: false, waiting: WAITING }))
    const go = vi.fn()
    render(<AgentCanopyLogin slug="scout" canEdit go={go} />)
    fireEvent.click(await screen.findByTestId('canopy-login-give'))
    await waitFor(() => expect(go).toHaveBeenCalledWith('/w/family/approvals/9'))
    expect((await screen.findByTestId('canopy-login-waiting')).textContent).toMatch(/waits for someone who manages its vault.*APR-9/)
    expect(screen.queryByTestId('canopy-login-give')).toBeNull()
  })

  it('shows a login waiting for someone else to approve, with a link, and sends nobody anywhere', async () => {
    stored(true)
    const waiting = { ...WAITING, purpose: 'pat_rotation', may_approve: false }
    dk.getPatRotation.mockResolvedValue({ ...ROTATION, waiting })
    const go = vi.fn()
    render(<AgentCanopyLogin slug="scout" canEdit go={go} />)
    const shown = await screen.findByTestId('canopy-login-waiting')
    expect(shown.textContent).toMatch(/A new login waits.*current one keeps working/)
    expect(screen.getByTestId('canopy-login-approval').getAttribute('href')).toBe('/w/family/approvals/9')
    expect(screen.getByTestId('canopy-login-approval').textContent).toBe('See the request')
    expect((screen.getByTestId('pat-rotate-now') as HTMLButtonElement).disabled).toBe(true)
    expect(go).not.toHaveBeenCalled()
  })

  it('making a new login now goes to its approval when the clicker may approve it', async () => {
    stored(true)
    dk.getPatRotation.mockResolvedValue({ ...ROTATION, waiting: null })
    dk.rotatePatNow.mockResolvedValue({ ...ROTATION, waiting: { ...WAITING, purpose: 'pat_rotation' } })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const go = vi.fn()
    render(<AgentCanopyLogin slug="scout" canEdit go={go} />)
    fireEvent.click(await screen.findByTestId('pat-rotate-now'))
    await waitFor(() => expect(go).toHaveBeenCalledWith('/w/family/approvals/9'))
  })

  it('offers its login in one click when it has none', async () => {
    stored(false)
    dk.getPatRotation.mockResolvedValue({ ...ROTATION, enabled: false })
    vault.getKeyset.mockResolvedValue(partial({ exists: true }))
    dk.giveCanopyLogin.mockResolvedValue(partial({ user_email: 'scout@marshellis.com', created_user: true, token_id: 1, rotation_enabled: true }))
    const onChanged = vi.fn()
    render(<AgentCanopyLogin slug="scout" canEdit onChanged={onChanged} />)
    fireEvent.click(await screen.findByTestId('canopy-login-give'))
    expect((await screen.findByTestId('canopy-login-note')).textContent).toMatch(/scout@marshellis.com.*renews itself/)
    expect(dk.giveCanopyLogin).toHaveBeenCalledWith('scout')
    expect(onChanged).toHaveBeenCalled()
    await waitFor(() => expect(screen.queryByTestId('canopy-login-give')).toBeNull())
  })

  it('someone with no key sets it up first — recovery code kept before the login is made', async () => {
    stored(false)
    dk.getPatRotation.mockResolvedValue({ ...ROTATION, enabled: false })
    vault.getKeyset.mockResolvedValue(partial({ exists: false }))
    ops.vaultKeyForFlow.mockResolvedValue({ me: { userId: '1', scalar: new Uint8Array(32) }, replaced: [] })
    const commit = vi.fn(async () => ({}))
    ops.prepareRecoveryCode.mockResolvedValue({ code: 'CODE-1234', commit })
    dk.giveCanopyLogin.mockResolvedValue(partial({ user_email: 'scout@marshellis.com', created_user: true, token_id: 1, rotation_enabled: true }))
    render(<AgentCanopyLogin slug="scout" canEdit />)
    fireEvent.click(await screen.findByTestId('canopy-login-give'))
    expect((await screen.findByTestId('canopy-login-code')).textContent).toContain('CODE-1234')
    expect(dk.giveCanopyLogin).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('canopy-login-saved'))
    fireEvent.click(screen.getByTestId('canopy-login-continue'))
    await waitFor(() => expect(dk.giveCanopyLogin).toHaveBeenCalledWith('scout'))
    expect(commit).toHaveBeenCalled()
  })

  it('shows a stored login with its renewal, and turns renewal off', async () => {
    stored(true)
    dk.getPatRotation.mockResolvedValue(ROTATION)
    dk.setPatRotation.mockResolvedValue({ ...ROTATION, enabled: false })
    render(<AgentCanopyLogin slug="scout" canEdit />)
    expect((await screen.findByTestId('canopy-login-ok')).textContent).toContain('Stored ✓')
    expect(screen.queryByTestId('canopy-login-give')).toBeNull()
    const box = (await screen.findByTestId('pat-rotation-enabled')) as HTMLInputElement
    expect(box.getAttribute('aria-checked')).toBe('true')
    expect(screen.getByText(/every 30 days/)).toBeTruthy()
    fireEvent.click(box)
    await waitFor(() => expect(dk.setPatRotation).toHaveBeenCalledWith('scout', false, 30))
    await waitFor(() => expect(screen.getByTestId('pat-rotation-summary').textContent).toContain('will stop working when it expires'))
  })

  it('makes a new login now: renews when renewal is on, makes one afresh when it is off', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    stored(true)
    dk.getPatRotation.mockResolvedValue(ROTATION)
    dk.rotatePatNow.mockResolvedValue({ ...ROTATION, last_rotated_at: '2026-10-30T00:00:00Z' })
    render(<AgentCanopyLogin slug="scout" canEdit />)
    fireEvent.click(await screen.findByTestId('pat-rotate-now'))
    await waitFor(() => expect(dk.rotatePatNow).toHaveBeenCalledWith('scout'))
    expect(dk.giveCanopyLogin).not.toHaveBeenCalled()
    cleanup()

    dk.getPatRotation.mockResolvedValue({ ...ROTATION, enabled: false })
    vault.getKeyset.mockResolvedValue(partial({ exists: true }))
    dk.giveCanopyLogin.mockResolvedValue({ user_email: 'scout@marshellis.com', created_user: false, token_id: 2, rotation_enabled: false, rotation_note: '' })
    render(<AgentCanopyLogin slug="scout" canEdit />)
    fireEvent.click(await screen.findByTestId('pat-rotate-now'))
    await waitFor(() => expect(dk.giveCanopyLogin).toHaveBeenCalledWith('scout'))
  })

  it('shows someone who cannot edit the state and none of the controls', async () => {
    stored(true)
    render(<AgentCanopyLogin slug="scout" canEdit={false} />)
    expect((await screen.findByTestId('canopy-login-ok')).textContent).toContain('Stored ✓')
    expect(screen.queryByTestId('pat-rotation-enabled')).toBeNull()
    expect(screen.queryByTestId('pat-rotate-now')).toBeNull()
    expect(dk.getPatRotation).not.toHaveBeenCalled()
  })
})
