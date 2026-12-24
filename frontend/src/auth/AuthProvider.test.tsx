// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import type * as MeApi from '@/api/me'
import type * as CsrfApi from '@/api/csrf'
import type * as ClientV2Api from '@/api/client.v2'
import type * as VaultApi from '@/api/vault'
import { makeMe } from '@/testing/factories'

// Same hoist-then-dynamic-import pattern as InviteAcceptPage.test.tsx.
const getMe = vi.fn<typeof MeApi.getMe>()
const bootstrapCsrf = vi.fn<typeof CsrfApi.bootstrapCsrf>(async () => undefined)
const isLoginBounceInFlight = vi.fn<typeof ClientV2Api.isLoginBounceInFlight>(() => false)
const noteAuthSucceeded = vi.fn<typeof ClientV2Api.noteAuthSucceeded>()

vi.mock(import('@/api/me'), () => ({ getMe }))
vi.mock(import('@/api/csrf'), () => ({ bootstrapCsrf }))
vi.mock('@/api/client.v2', () => ({ isLoginBounceInFlight, noteAuthSucceeded }))
const getVaultSetup = vi.fn<typeof VaultApi.getVaultSetup>(async () => ({ required: false, has_passkey: true, has_vault_key: true }))
vi.mock(import('@/api/vault'), () => ({ getVaultSetup, getKeyset: vi.fn<typeof VaultApi.getKeyset>() }))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

beforeEach(() => {
  isLoginBounceInFlight.mockReturnValue(false)
})

/**
 * The Android flicker: our own Sign-in button painting for a few
 * hundred ms and then being swept away by a full-page navigation to Google.
 *
 * The cause is a race between two things that both follow a 401 on /api/me:
 * the onResponse middleware commits to `window.location.href = …` (which the
 * browser performs asynchronously), and AuthProvider transitions to `anonymous`
 * and renders. Both happen; the render lands first and is then discarded.
 *
 * Reproducing the *flicker* itself would mean asserting on paint timing. What
 * these tests pin instead is the decision underneath it — given a bounce is
 * committed, we must not render a Sign-in button the user cannot usefully
 * click. That is the part a future refactor could silently undo.
 *
 * Only reachable at all because the service worker serves /supervisor from its
 * precache (it is on NAVIGATE_FALLBACK_ALLOWLIST), so Django's own 302-to-login
 * never runs and the SPA boots anonymous. Without the SW the server redirects
 * first and none of this renders.
 */
describe('AuthProvider anonymous rendering', () => {
  async function renderProvider() {
    const { AuthProvider } = await import('./AuthProvider')
    render(
      <AuthProvider>
        <div>protected content</div>
      </AuthProvider>,
    )
  }

  it('shows continuity, not a Sign-in button, while a bounce to Google is in flight', async () => {
    getMe.mockResolvedValue(null)
    isLoginBounceInFlight.mockReturnValue(true)

    await renderProvider()

    await waitFor(() => expect(screen.getByText('Signing in…')).toBeTruthy())
    // The flicker itself: a button offering an action that is about to be
    // yanked out from under the user.
    expect(screen.queryByText('Sign in')).toBeNull()
    expect(screen.queryByText('protected content')).toBeNull()
  })

  it('shows the Sign-in button when no bounce is in flight — the loop guard held', async () => {
    getMe.mockResolvedValue(null)
    isLoginBounceInFlight.mockReturnValue(false)

    await renderProvider()

    // The case that matters most: we came back from a FAILED round-trip and the
    // guard declined to navigate again. Nothing else will move now, so hiding
    // the button behind "Signing in…" would strand the user on a dead screen.
    await waitFor(() => expect(screen.getByText('Sign in')).toBeTruthy())
    expect(screen.queryByText('Signing in…')).toBeNull()
  })

  it('renders children and clears the loop guard once authenticated', async () => {
    getMe.mockResolvedValue(makeMe({ email: 'a@dimagi.com', name: 'A', avatar_url: '' }))

    await renderProvider()

    await waitFor(() => expect(screen.getByText('protected content')).toBeTruthy())
    expect(noteAuthSucceeded).toHaveBeenCalled()
  })

  it('asks a person with no vault key to set one up before anything else', async () => {
    getMe.mockResolvedValue(makeMe({ email: 'a@dimagi.com', name: 'A', avatar_url: '' }))
    getVaultSetup.mockResolvedValueOnce({ required: true, has_passkey: false, has_vault_key: false })

    await renderProvider()

    await waitFor(() => expect(screen.getByTestId('vault-setup')).toBeTruthy())
    expect(screen.queryByText('protected content')).toBeNull()
  })

  it('never locks anyone out when the check itself fails', async () => {
    getMe.mockResolvedValue(makeMe({ email: 'a@dimagi.com', name: 'A', avatar_url: '' }))
    getVaultSetup.mockRejectedValueOnce(new Error('boom'))

    await renderProvider()

    await waitFor(() => expect(screen.getByText('protected content')).toBeTruthy())
  })
})
