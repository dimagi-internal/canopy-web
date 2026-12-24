// @vitest-environment jsdom
// Opening something in another workspace moves the switcher; the shell says
// so, unless the person moved it themselves with the switcher.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import type { WorkspaceOut } from '@/api/workspaces'
import { makeMe } from '@/testing/factories'
import type { AgentRosterRow } from '@/api/agents'
import type * as WorkspacesApi from '@/api/workspaces'
import type * as AgentsApi from '@/api/agents'

const listWorkspaces = vi.fn<typeof WorkspacesApi.listWorkspaces>()
vi.mock(import('@/api/workspaces'), () => ({ listWorkspaces }))

// The client pins the tenant from the URL (client.v2's rewrite), so answer by
// the URL the page is on when it asks — the same thing the server keys on.
let currentWorkspace = ''
const AGENTS: Record<string, string[]> = { strategy: [], connect: ['ace', 'hal'] }
const listAgentRoster = vi.fn<typeof AgentsApi.listAgentRoster>(async () =>
  (AGENTS[currentWorkspace] ?? []).map(
    (slug) => ({ slug, name: slug.toUpperCase(), url: `/w/${currentWorkspace}/agents/${slug}` }) as unknown as AgentRosterRow,
  ),
)
vi.mock(import('@/api/agents'), () => ({ listAgentRoster }))

const { AppLayout, SWITCHED } = await import('./AppLayout')
const { AgentsPage } = await import('@/pages/AgentsPage')
const { AuthContext } = await import('@/auth/AuthProvider')
const { ThemeProvider } = await import('@/theme/ThemeProvider')

function mount() {
  listWorkspaces.mockResolvedValue([
    { slug: 'strategy', display_name: 'Strategy' },
    { slug: 'connect', display_name: 'Connect' },
  ] as WorkspaceOut[])
  const router = createMemoryRouter(
    [{ element: <AppLayout />, children: [{ path: '/w/:workspace/agents', element: <AgentsPage /> }] }],
    { initialEntries: ['/w/strategy/agents'] },
  )
  router.subscribe((s) => {
    currentWorkspace = s.location.pathname.split('/')[2] ?? ''
  })
  currentWorkspace = 'strategy'
  render(
    <ThemeProvider>
      <AuthContext.Provider
        value={{
          status: 'authenticated',
          user: makeMe({ name: 'J' }),
        }}
      >
        <RouterProvider router={router} />
      </AuthContext.Provider>
    </ThemeProvider>,
  )
  return router
}

describe('AppLayout — a move to another workspace', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('says so when a link opened something in another workspace', async () => {
    const router = mount()
    expect(await screen.findByText('No agents in this workspace')).toBeTruthy()
    await act(async () => {
      await router.navigate('/w/connect/agents')
    })
    const notice = await screen.findByRole('status')
    expect(notice.textContent).toContain('Opened in Connect')
    expect(notice.textContent).toContain('moved from Strategy')
  })

  it('stays quiet when the person used the switcher', async () => {
    const router = mount()
    expect(await screen.findByText('No agents in this workspace')).toBeTruthy()
    await act(async () => {
      await router.navigate('/w/connect/agents', { state: SWITCHED })
    })
    expect(await screen.findByText('ACE')).toBeTruthy()
    expect(screen.queryByText(/Opened in/)).toBeNull()
  })
})
