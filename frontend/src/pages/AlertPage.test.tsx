// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type * as AlertsApi from '@/api/alerts'
import type { Alert } from '@/api/alerts'
import { partial } from '@/testing/partial'
import { renderWithRouter } from '@/testing/render'

const load = vi.fn<typeof AlertsApi.loadAlert>()
const act = vi.fn<typeof AlertsApi.actOnAlert>()
vi.mock(import('@/api/alerts'), () => ({ loadAlert: (...a) => load(...a), actOnAlert: (...a) => act(...a) }))
const here = { passkeys: true }
const opened = vi.fn()
vi.mock('@/auth/passkeyHere', () => ({
  PASSKEY_IN_BROWSER: 'Passkeys work in your browser, not in this app.',
  passkeysWorkHere: () => here.passkeys,
  openInBrowser: (t: string) => opened(t),
  useWhileAway: () => undefined,
}))

import { AlertPage } from './AlertPage'

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  here.passkeys = true
})

const ALERT = partial<Alert>({
  id: 7, title: 'Was this you?', body: 'A Mac asked.', page: '/alerts/7', status: 'open',
  actions: [
    { id: 'was_me', label: 'That was me', closes: true, href: '', passkey: true },
    { id: 'not_me', label: 'Not me, cancel this login', closes: true, href: '', passkey: false },
  ],
})
const show = () => renderWithRouter(<AlertPage />, { at: '/alerts/7', path: '/alerts/:alertId' })

describe('AlertPage', () => {
  it('asks the question, with both answers and a line for their AI', async () => {
    load.mockResolvedValue(ALERT)
    show()
    expect(await screen.findByRole('button', { name: 'That was me' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Not me, cancel this login' })).toBeTruthy()
    expect(screen.getByText(/^Help me with Canopy alert 7: http.*\/alerts\/7$/)).toBeTruthy()
  })

  it('says what cancelling did', async () => {
    load.mockResolvedValue(ALERT)
    act.mockResolvedValue({ ...ALERT, status: 'resolved', actions: [] })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Not me, cancel this login' }))
    expect((await screen.findByRole('status')).textContent).toContain('That login is cancelled')
    expect(act).toHaveBeenCalledWith(7, 'not_me')
  })

  it('keeps the buttons and says why when an answer fails', async () => {
    load.mockResolvedValue(ALERT)
    act.mockRejectedValue(new Error('Passkey confirmation required'))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'That was me' }))
    expect((await screen.findByRole('alert')).textContent).toContain('Passkey confirmation required')
    expect(screen.getByRole('button', { name: 'That was me' })).toBeTruthy()
  })

  it('opens the browser for a passkey the app cannot use', async () => {
    here.passkeys = false
    load.mockResolvedValue(ALERT)
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'That was me' }))
    await waitFor(() => expect(opened).toHaveBeenCalledWith('/alerts/7'))
    expect(act).not.toHaveBeenCalled()
  })

  it('tells someone it is not for that they may be signed in as someone else', async () => {
    load.mockRejectedValue(new Error('404'))
    show()
    expect(await screen.findByText(/signed in as the person it was sent to/)).toBeTruthy()
  })
})
