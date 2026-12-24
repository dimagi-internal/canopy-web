// @vitest-environment jsdom
// Switching workspace must reload the page's data.
//
// React Router reuses a route's element when only a PARAM changes, so
// /w/strategy/agents → /w/connect/agents kept AgentsPage mounted, and its
// fetch-on-mount never ran again: the header said "Connect" while the list
// still showed Strategy's agents (here, none — "No agents in this workspace").
// AppLayout keys its <Outlet> on :workspace so EVERY tenant page remounts.
// This drives the real AgentsPage through the real shell, not a stand-in.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import type { WorkspaceOut } from '@/api/workspaces'
import type { AgentRosterRow } from '@/api/agents'
import { makeMe } from '@/testing/factories'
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

const { AppLayout } = await import('./AppLayout')
const { AgentsPage } = await import('@/pages/AgentsPage')
const { AuthContext } = await import('@/auth/AuthProvider')
const { ThemeProvider } = await import('@/theme/ThemeProvider')

describe('AppLayout — switching workspace', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('reloads the Agents list for the new workspace', async () => {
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
        <AuthContext.Provider value={{ status: 'authenticated', user: makeMe({ name: 'J' }) }}>
          <RouterProvider router={router} />
        </AuthContext.Provider>
      </ThemeProvider>,
    )
    expect(await screen.findByText('No agents in this workspace')).toBeTruthy()

    await act(async () => {
      await router.navigate('/w/connect/agents')
    })

    expect(await screen.findByText('ACE')).toBeTruthy()
    expect(screen.getByText('HAL')).toBeTruthy()
    expect(screen.queryByText('No agents in this workspace')).toBeNull()
    expect(listAgentRoster).toHaveBeenCalledTimes(2)
  })
})
