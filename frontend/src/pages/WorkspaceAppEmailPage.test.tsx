// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'

vi.mock(import('@/auth/AuthProvider'), async (orig) => ({ ...(await orig()), useAuth: () => partial({ user: partial({ email: 'admin@dimagi.com' }) }) }))
vi.mock(import('@/api/workspaceApps'), async (orig) => ({ ...(await orig()), getInstalledApp: vi.fn<typeof Apps.getInstalledApp>() }))
vi.mock(import('@/api/appEmail'), async (orig) => ({
  ...(await orig()), getAppEmail: vi.fn<typeof Api.getAppEmail>(), listAppEmails: vi.fn<typeof Api.listAppEmails>(),
  updateAppEmail: vi.fn<typeof Api.updateAppEmail>(), updateAppMessage: vi.fn<typeof Api.updateAppMessage>(),
  actOnAppEmails: vi.fn<typeof Api.actOnAppEmails>(),
}))

import * as Api from '@/api/appEmail'
import * as Apps from '@/api/workspaceApps'
import { partial } from '@/testing/partial'
import WorkspaceAppEmailPage from './WorkspaceAppEmailPage'

const message = partial<Api.AppMessage>({
  action: 'reject', effect: 0, name: 'Not moving forward', action_label: 'Reject and email', to: 'the applicant',
  set_off_by: 'someone with the recruiter role', state: 'new', setting_on: true, own_words: true, digest: 'D', why: 'you applied',
  sample: { to: 'a@example.org', subject: 'Your application', body: 'Hi Ada', invite: false, problems: [] },
})
const screenOf = (over: Partial<Api.AppEmailScreen> = {}) => partial<Api.AppEmailScreen>({
  server_off: '', workspace_on: true, on: false, paused_reason: '', reply_to: '', changed_by: '', may_turn_on: true,
  may_stop_workspace: true, sender: 'Hiring, Dimagi (via Canopy)', messages: [message], counts: {}, sent_today: 0,
  limits: { app: 500 }, ...over,
})
const held = partial<Api.AppEmailRow>({
  id: 7, state: 'held', status: 'held — x', name: 'Not moving forward', kind: 'app', to: 'ada@gmial.com', subject: 'S', body: 'B',
  hidden: false, erased: false, releasable: true, created_at: '2026-12-01T10:00:00Z', by: 'r@dimagi.com', released_by: '',
  reasons: [{ code: 'address_typo', text: 'gmial.com is one letter from gmail.com', hard: false }],
})
const open = () => renderWithRouter(<WorkspaceAppEmailPage />, { at: '/w/dimagi/apps/hiring/customize/email', path: '/w/:workspace/apps/:appKey/customize/email' })

afterEach(cleanup)

describe("an app's email", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(Apps.getInstalledApp).mockResolvedValue(partial({ key: 'hiring', name: 'Hiring', may_maintain: true }))
    vi.mocked(Api.listAppEmails).mockResolvedValue([])
  })

  it('is off, and an admin allows a message after reading it', async () => {
    vi.mocked(Api.getAppEmail).mockResolvedValue(screenOf())
    vi.mocked(Api.updateAppMessage).mockResolvedValue(screenOf({ messages: [{ ...message, state: 'approved' }] }))
    open()
    expect(await screen.findByText('Email is off')).toBeTruthy()
    expect(screen.queryByText('Allow this message')).toBeNull() // not before it is opened
    fireEvent.click(screen.getByText('Not moving forward'))
    expect(screen.getByText('Hi Ada')).toBeTruthy()
    fireEvent.click(screen.getByText('Allow this message'))
    expect(await screen.findByText('Allowed')).toBeTruthy()
    expect(Api.updateAppMessage).toHaveBeenCalledWith('dimagi', 'hiring', expect.objectContaining({ action: 'reject' }), { stopped: false, digest: 'D' })
  })

  it('offers a maintainer no way to turn it on', async () => {
    vi.mocked(Api.getAppEmail).mockResolvedValue(screenOf({ may_turn_on: false, may_stop_workspace: false }))
    open()
    fireEvent.click(await screen.findByText('Not moving forward'))
    expect(screen.queryByText('Turn email on')).toBeNull()
    expect(screen.queryByText('Allow this message')).toBeNull()
    expect(screen.getByText('Send me a test')).toBeTruthy()
  })

  it('says why a message is held and releases it', async () => {
    vi.mocked(Api.getAppEmail).mockResolvedValue(screenOf({ on: true, reply_to: 'p@dimagi.com', counts: { held: 1 } }))
    vi.mocked(Api.listAppEmails).mockResolvedValue([held])
    vi.mocked(Api.actOnAppEmails).mockResolvedValue([{ id: 7, ok: true, status: 'queued' }])
    open()
    expect(await screen.findByText('Held: gmial.com is one letter from gmail.com.')).toBeTruthy()
    fireEvent.click(screen.getByText('Send it'))
    await waitFor(() => expect(Api.actOnAppEmails).toHaveBeenCalledWith('dimagi', 'hiring', [7], 'release'))
    expect(await screen.findByText('Released 1.')).toBeTruthy()
  })
})
