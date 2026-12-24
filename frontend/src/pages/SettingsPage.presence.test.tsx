// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
// SettingsPage is a routed page and now reads the query string — the GitHub
// OAuth callback returns the browser to /settings?github=… — so it needs a
// Router here, which is what every other page test in this repo already does.
import { Route, Routes, useLocation } from 'react-router-dom'
import type * as PresenceApi from '@/api/presence'
import type * as HarnessApi from '@/api/harness'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import type * as TokensApi from '@/api/tokens'

// NOTE ON CONVENTION: canopy-web has no @testing-library/jest-dom and no
// user-event package. Assertions use toBeTruthy()/toBe(), interactions use
// fireEvent, and every DOM test carries the `@vitest-environment jsdom`
// docblock above — the vitest config sets no global environment.
//
// vi.mock is hoisted above these declarations by vitest's transform, but the
// factory below isn't *called* until the mocked modules are actually
// imported — which happens on the dynamic imports below, well after these
// consts are assigned. Same pattern as RunnerAssignments.test.tsx.


const getPresencePreference = vi.fn<typeof PresenceApi.getPresencePreference>()
const setPresencePreference = vi.fn<typeof PresenceApi.setPresencePreference>()
vi.mock(import('@/api/presence'), () => ({ getPresencePreference, setPresencePreference }))

// TokensPanel (mounted after Presence) fetches on
// mount. Mocked here purely so rendering the full SettingsPage in these
// presence-focused tests doesn't also hit the (unmocked, jsdom-unreachable)
// tokens endpoint.
vi.mock(import('@/api/tokens'), () => ({
  listTokens: vi.fn<typeof TokensApi.listTokens>().mockResolvedValue([]),
  mintToken: vi.fn<typeof TokensApi.mintToken>(),
  revokeToken: vi.fn<typeof TokensApi.revokeToken>(),
  listAuthorizedApps: vi.fn<typeof TokensApi.listAuthorizedApps>().mockResolvedValue({ mcp_url: '', apps: [] }),
  disconnectAuthorizedApp: vi.fn<typeof TokensApi.disconnectAuthorizedApp>(),
}))

// RunnersPanel lists the boxes you administer; not what these tests are about.
vi.mock(import('@/api/harness'), () => ({ listRunners: vi.fn<typeof HarnessApi.listRunners>().mockResolvedValue([]) }))
// DeviceKeysPanel likewise (DeviceKeysTable.test.tsx covers it).
vi.mock(import('@/api/deviceKeys'), () => ({ listRunnerDeviceKeys: vi.fn<typeof DeviceKeysApi.listRunnerDeviceKeys>().mockResolvedValue([]) }))
// ActAsYouPanel likewise (ActAsYouPanel.test.tsx covers it).
vi.mock('@/components/settings/ActAsYouPanel', () => ({ ActAsYouPanel: () => null }))
// And DelegatedCredentialsPanel (DelegatedCredentialsPanel.test.tsx covers it).
vi.mock('@/components/settings/DelegatedCredentialsPanel', () => ({ DelegatedCredentialsPanel: () => null }))
// ContactDetailsPanel likewise (ContactDetailsPanel.test.tsx covers it).
vi.mock('@/components/settings/ContactDetailsPanel', () => ({ ContactDetailsPanel: () => null }))

// Profile (the section bare /settings opens) reads you and your workspaces.
vi.mock('@/workspace/WorkspaceProvider', () => ({ useWorkspace: () => ({ workspaces: [] }) }))
vi.mock('@/auth/AuthProvider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/auth/AuthProvider')>()),
  useAuth: () => ({ status: 'anonymous' }),
}))

const { SettingsPage } = await import('./SettingsPage')
const { PRESENCE_PREFERENCE_CHANGED_EVENT } = await import('@/presence/events')
const { usePresenceReconnectNonce } = await import('@/presence/usePresenceReconnectNonce')
const { withRouter } = await import('@/testing/render')

// Settings is sections (`/settings/:section`); Presence is in Account.
function AtSettings({ path }: { path: string }) {
  return withRouter(
    <Routes>
      <Route path="/settings" element={<SettingsPage />} />
      <Route path="/settings/:section" element={<><SettingsPage /><Where /></>} />
    </Routes>,
    { at: path },
  )
}
function Where() {
  const { pathname, search, hash } = useLocation()
  return <output data-testid="where">{pathname + search + hash}</output>
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('SettingsPage presence toggle', () => {
  it('dispatches the presence-reconnect signal after a successful PATCH, and the app shell bumps its remount key in response', async () => {
    getPresencePreference.mockResolvedValue({ show_presence: true })
    setPresencePreference.mockResolvedValue({ show_presence: false })

    // Stand-in for AppLayout's remount key — this is the SAME hook AppLayout
    // uses (`<PresenceHeaderBadge key={usePresenceReconnectNonce()} />`),
    // rendered independently so this test doesn't need to mount the whole
    // shell (WorkspaceProvider/AuthProvider/router context) to observe it.
    const shell = renderHook(() => usePresenceReconnectNonce())
    expect(shell.result.current).toBe(0)

    render(
      <AtSettings path="/settings/account" />,
    )

    const checkbox = await screen.findByRole('switch', { name: /show me as viewing/i })
    expect(checkbox.getAttribute('aria-checked')).toBe('true')

    await act(async () => {
      fireEvent.click(checkbox)
      // Let the optimistic setState + the PATCH promise + the dispatched
      // event's listeners all flush.
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(setPresencePreference).toHaveBeenCalledWith(false)
    expect(checkbox.getAttribute('aria-checked')).toBe('false')
    // The event actually fired (same-tab path)...
    await waitFor(() => expect(shell.result.current).toBe(1))
  })

  it('does not dispatch the signal, and reverts the checkbox, if the PATCH fails', async () => {
    getPresencePreference.mockResolvedValue({ show_presence: true })
    setPresencePreference.mockRejectedValue(new Error('network error'))

    const handler = vi.fn()
    window.addEventListener(PRESENCE_PREFERENCE_CHANGED_EVENT, handler)

    render(
      <AtSettings path="/settings/account" />,
    )
    const checkbox = await screen.findByRole('switch', { name: /show me as viewing/i })

    await act(async () => {
      fireEvent.click(checkbox)
      await Promise.resolve()
      await Promise.resolve()
    })

    await waitFor(() => expect(checkbox.getAttribute('aria-checked')).toBe('true')) // reverted
    expect(handler).not.toHaveBeenCalled()

    window.removeEventListener(PRESENCE_PREFERENCE_CHANGED_EVENT, handler)
  })

  it("the checkbox's accessible name is just the label, not the help sentence", async () => {
    getPresencePreference.mockResolvedValue({ show_presence: true })

    render(
      <AtSettings path="/settings/account" />,
    )

    // Resolves only if the accessible name is exactly this — a leaked help
    // sentence in the name (the a11y bug this fixes) would make this throw.
    const checkbox = await screen.findByRole('switch', { name: 'Show me as viewing' })
    expect(checkbox.getAttribute('aria-describedby')).toBe('presence-toggle-help')
    expect(screen.getByText(/they cannot see you/i)).toBeTruthy()
  })
})

describe('SettingsPage sections', () => {
  it.each([
    ['/settings', '/settings/profile'],
    ['/settings#vault-key', '/settings/security#vault-key'],
    ['/settings?device_key=7#your-runners', '/settings/security?device_key=7#your-runners'],
    ['/settings?github=connected', '/settings/connections?github=connected'],
    ['/settings?connection=salesforce&status=ok', '/settings/connections?connection=salesforce&status=ok'],
    ['/settings#canopy-projects', '/settings/runners#canopy-projects'],
    ['/settings/account#passkeys', '/settings/security#passkeys'],
    ['/settings/nope', '/settings/profile'],
  ])('an old address %s opens %s', async (from, to) => {
    getPresencePreference.mockResolvedValue({ show_presence: true })
    render(<AtSettings path={from} />)
    expect((await screen.findByTestId('where')).textContent).toBe(to)
  })
})
