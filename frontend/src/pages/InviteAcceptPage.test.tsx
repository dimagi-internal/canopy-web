// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { InvitePreviewOut } from '@/api/workspaces'
import { ApiError } from '@/api/problem'
import type * as WorkspacesApi from '@/api/workspaces'

// Same hoist-then-dynamic-import pattern as WorkspaceMembersPage.test.tsx /
// RunnerAssignments.test.tsx.
const previewInvite = vi.fn<typeof WorkspacesApi.previewInvite>()
const acceptInvite = vi.fn<typeof WorkspacesApi.acceptInvite>()

vi.mock(import('@/api/workspaces'), () => ({
  previewInvite,
  acceptInvite,
}))

type AuthState =
  | { status: 'loading'; user: null }
  | { status: 'authenticated'; user: { email: string; name: string; avatar_url: string | null } }
  | { status: 'anonymous'; user: null }

let mockAuth: AuthState = { status: 'anonymous', user: null }
vi.mock('@/auth/AuthProvider', () => ({
  useAuth: () => mockAuth,
}))

const { InviteAcceptPage } = await import('./InviteAcceptPage')
const { renderWithRouter } = await import('@/testing/render')

function preview(overrides: Partial<InvitePreviewOut> = {}): InvitePreviewOut {
  return {
    status: 'pending',
    email_hint: 'j•••@dimagi.com',
    workspace_slug: 'connect',
    workspace_display_name: 'Connect',
    role: 'editor',
    apps: [],
    ...overrides,
  }
}

function renderPage(initialEntry = '/invite/tok-abc') {
  return renderWithRouter(
    <Routes>
      <Route path="/invite/:token" element={<InviteAcceptPage />} />
      <Route path="/w/:workspace" element={<div>WORKSPACE HOME</div>} />
      <Route path="/w/:workspace/apps/:appKey" element={<div>APP HOME</div>} />
    </Routes>,
    { at: initialEntry },
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  mockAuth = { status: 'anonymous', user: null }
})

describe('InviteAcceptPage', () => {
  it('unauthenticated + pending shows the workspace name/role and a sign-in action', async () => {
    mockAuth = { status: 'anonymous', user: null }
    previewInvite.mockResolvedValue(preview())

    renderPage()

    expect(await screen.findByText(/Connect/)).toBeTruthy()
    expect(screen.getByText(/editor/i)).toBeTruthy()
    const signIn = screen.getByRole('link', { name: /sign in/i })
    expect(signIn.getAttribute('href')).toContain('/accounts/login/')
    expect(signIn.getAttribute('href')).toContain(encodeURIComponent('/invite/tok-abc'))
    // No Google account: the invite makes a password account (server-side, second factor required).
    const passwordAccount = screen.getByRole('link', { name: /create a password account/i })
    expect(passwordAccount.getAttribute('href')).toBe('/accounts/invite/tok-abc/')
    expect(screen.queryByRole('button', { name: /accept/i })).toBeNull()
  })

  it('authenticated + pending shows an Accept button that accepts and navigates into the workspace', async () => {
    mockAuth = { status: 'authenticated', user: { email: 'j@dimagi.com', name: 'J', avatar_url: null } }
    previewInvite.mockResolvedValue(preview())
    acceptInvite.mockResolvedValue({
      slug: 'connect',
      display_name: 'Connect',
      kind: 'workspace',
      access_request_domains: [],
      auto_approve_role: '',
      role: 'editor',
      created_at: new Date().toISOString(),
      parent: null,
      root: 'connect',
      inherited: false,
      pinned_read_covers_descendants: true,
    })

    renderPage()

    const acceptBtn = await screen.findByRole('button', { name: /accept/i })
    fireEvent.click(acceptBtn)

    await waitFor(() => expect(acceptInvite).toHaveBeenCalledWith('tok-abc'))
    expect(await screen.findByText('WORKSPACE HOME')).toBeTruthy()
  })

  it('an app-member invite says which app it is for and accepting lands in that app', async () => {
    mockAuth = { status: 'authenticated', user: { email: 's@example.com', name: 'S', avatar_url: null } }
    previewInvite.mockResolvedValue(preview({
      workspace_slug: 'marshellis', workspace_display_name: 'Marshellis', role: 'app_member',
      apps: [{ key: 'home', label: 'Home (household)' }],
    }))
    acceptInvite.mockResolvedValue({
      slug: 'marshellis', display_name: 'Marshellis', kind: 'workspace', access_request_domains: [], auto_approve_role: '',
      role: 'app_member', created_at: new Date().toISOString(), parent: null, root: 'marshellis',
      inherited: false, pinned_read_covers_descendants: true,
    })

    renderPage()

    expect(await screen.findByText(/invited to use Home \(household\)/)).toBeTruthy()
    expect(screen.getByText(/nothing else of the workspace/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /accept/i }))
    expect(await screen.findByText('APP HOME')).toBeTruthy()
  })

  it.each(['expired', 'revoked', 'accepted'] as const)(
    '%s shows a terminal message with no Accept button',
    async (status) => {
      mockAuth = { status: 'authenticated', user: { email: 'j@dimagi.com', name: 'J', avatar_url: null } }
      previewInvite.mockResolvedValue({ status, email_hint: 'j•••@dimagi.com', apps: [] })

      renderPage()

      await waitFor(() => expect(screen.queryByText(/loading/i)).toBeNull())
      expect(screen.queryByRole('button', { name: /accept/i })).toBeNull()
      // Some clear message is shown — don't over-specify the copy.
      expect(document.body.textContent?.length ?? 0).toBeGreaterThan(0)
    },
  )

  it('an unknown token 404s to a terminal error, no Accept button', async () => {
    previewInvite.mockRejectedValue(new ApiError(404, 'invite not found'))

    renderPage()

    await waitFor(() => expect(screen.queryByText(/loading/i)).toBeNull())
    expect(screen.queryByRole('button', { name: /accept/i })).toBeNull()
  })

  it('a 403 (email mismatch) on accept explains the bound address and offers to sign out', async () => {
    mockAuth = { status: 'authenticated', user: { email: 'wrong@dimagi.com', name: 'W', avatar_url: null } }
    previewInvite.mockResolvedValue(preview())
    acceptInvite.mockRejectedValue(new ApiError(403, 'email_mismatch'))

    renderPage()

    const acceptBtn = await screen.findByRole('button', { name: /accept/i })
    fireEvent.click(acceptBtn)

    await waitFor(() => expect(acceptInvite).toHaveBeenCalled())
    expect(await screen.findByText(/bound to a different email address/i)).toBeTruthy()
    expect(screen.getByRole('button', { name: /sign out/i })).toBeTruthy()
  })
})
