// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen } from '@testing-library/react'
import { makeMe } from '@/testing/factories'
import type * as GuestsApi from '@/api/guests'
import type * as WorkspacesApi from '@/api/workspaces'

// vi.mock is hoisted above these declarations by vitest's transform, but the
// factory isn't *called* until the mocked modules are actually imported —
// which happens on the dynamic imports below. Same pattern as
// SettingsPage.presence.test.tsx / AppLayout.test.tsx.
const listWorkspaces = vi.fn<typeof WorkspacesApi.listWorkspaces>()
// FirstRunPage (rendered by both RootRedirect and TenantRedirect in the
// zero-workspace case this file pins) fetches the self-join capability list
// on mount — an unmocked call throws inside the effect and fails the test
// with an unhandled rejection even though the assertions themselves pass.
const listRequestableWorkspaces = vi.fn<typeof WorkspacesApi.listRequestableWorkspaces>().mockResolvedValue([])
vi.mock(import('@/api/workspaces'), () => ({ listWorkspaces, listRequestableWorkspaces }))
vi.mock(import('@/api/guests'), () => ({ listGuestWorkspaces: vi.fn<typeof GuestsApi.listGuestWorkspaces>().mockResolvedValue([]) }))
vi.mock('./pages/home/HomePage', () => ({ HomePage: () => <p>Home page</p> }))

const { RootRedirect, TenantRedirect, HomeRoute, SessionsRedirect } = await import('./router')
const { Routes, Route, useLocation } = await import('react-router-dom')
const { WorkspaceProvider } = await import('@/workspace/WorkspaceProvider')
// Dynamic too: the helper imports the workspace provider, and so the mocked API above.
const { renderApp } = await import('@/testing/render')

/**
 * Pins the branch's headline fix: a zero-workspace user used to render `null`
 * at both `RootRedirect` (bare "/") and `TenantRedirect` (legacy flat tenant
 * paths). Revert either back to `return null` and this test fails — see the
 * fix-wave report for the revert-and-observe evidence.
 */
function renderWithEmptyWorkspaces(node: React.ReactElement) {
  return renderApp(<WorkspaceProvider urlSlug={null}>{node}</WorkspaceProvider>, {
    at: '/',
    me: makeMe({ name: 'Jonathan Jackson', email: 'jj@dimagi.com' }),
  })
}

describe('the first-run screen renders for a zero-workspace user', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('RootRedirect ("/") renders FirstRunPage rather than a blank page', async () => {
    listWorkspaces.mockResolvedValue([])

    renderWithEmptyWorkspaces(<RootRedirect />)

    expect(await screen.findByText('Welcome to Canopy')).toBeTruthy()
  })

  it('TenantRedirect (legacy flat tenant path) renders FirstRunPage rather than a blank page', async () => {
    listWorkspaces.mockResolvedValue([])

    renderWithEmptyWorkspaces(<TenantRedirect to="agents" />)

    expect(await screen.findByText('Welcome to Canopy')).toBeTruthy()
  })
})

/** `/` and `/home` follow the server's landing (`MeOut.landing`): a person whose only standing is
 *  one app lands in it; everyone else gets Home. */
describe('a one-app member lands in their app', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  function renderAt(path: string, landing: string | null) {
    return renderApp(
      <WorkspaceProvider urlSlug={null}>
        <Routes>
          <Route path="/" element={<RootRedirect />} />
          <Route path="/home" element={<HomeRoute />} />
          <Route path="/w/:workspace/apps/:appKey/" element={<p>The home app</p>} />
        </Routes>
      </WorkspaceProvider>,
      { at: path, me: makeMe({ name: 'Addy', email: 'addy@example.org', can_create_workspace: false, landing }) },
    )
  }

  it.each(['/', '/home'])('%s opens the one app', async (path) => {
    listWorkspaces.mockResolvedValue([])
    renderAt(path, '/w/house/apps/home/')
    expect(await screen.findByText('The home app')).toBeTruthy()
  })

  it('/home stays Home with no landing', async () => {
    listWorkspaces.mockResolvedValue([])
    renderAt('/home', null)
    expect(await screen.findByText('Home page')).toBeTruthy()
  })
})

/** Slack, push and mail links, and join links, carry a session's workspace address. */
describe('a session address opens in /ide', () => {
  afterEach(cleanup)

  function Where() {
    const { pathname, search, hash } = useLocation()
    return <p data-testid="where">{pathname + search + hash}</p>
  }

  it.each([
    ['/w/acme/sessions/s1?x=1#m2', '/ide/s1?x=1#m2'],
    ['/w/acme/chat/s1', '/ide/s1'],
    ['/w/acme/sessions?agent=hal', '/ide?agent=hal'],
    ['/w/acme/chat', '/ide'],
  ])('%s → %s', async (from, to) => {
    renderApp(
      <Routes>
        {['sessions', 'sessions/:id', 'chat', 'chat/:id'].map((p) => (
          <Route key={p} path={`/w/:workspace/${p}`} element={<SessionsRedirect />} />
        ))}
        <Route path="*" element={<Where />} />
      </Routes>,
      { at: from, me: makeMe({}) },
    )
    expect((await screen.findByTestId('where')).textContent).toBe(to)
  })
})
