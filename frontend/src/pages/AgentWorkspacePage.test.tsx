// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor } from '@testing-library/react'
import { Route, Routes, useLocation, useOutletContext } from 'react-router-dom'
import { renderApp } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'
import type * as WorkApi from '@/api/work'
import { partial } from '@/testing/partial'

const { getAgent, getAgentHold, countTasks } = vi.hoisted(() => ({
  getAgent: vi.fn<typeof AgentsApi.getAgent>(),
  getAgentHold: vi.fn<typeof AgentsApi.getAgentHold>(),
  countTasks: vi.fn<typeof WorkApi.countTasks>(),
}))
vi.mock(import('@/api/agents'), () => ({ getAgent, getAgentHold }))
vi.mock(import('@/api/work'), () => ({ countTasks }))
vi.mock('@/components/agents/AgentLeftNav', () => ({
  AgentLeftNav: ({ waiting }: { waiting?: number }) => <span data-testid="badge">{waiting ?? ''}</span>,
}))
vi.mock('@/components/alerts/AlertList', () => ({ AlertList: () => null }))
vi.mock('@/components/agents/AgentHold', () => ({ AgentHoldBanner: () => null }))

const { AgentWorkspacePage } = await import('./AgentWorkspacePage')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function Where() {
  const loc = useLocation()
  const { waiting } = useOutletContext<{ waiting?: number }>()
  return <span data-testid="where">{`${loc.pathname}${loc.search} ${waiting ?? ''}`}</span>
}

function show(entry: string) {
  return renderApp(
    <Routes>
      <Route path="/w/:workspace/agents/:slug" element={<AgentWorkspacePage />}>
        <Route path="*" element={<Where />} />
      </Route>
    </Routes>,
    { at: entry, workspaces: [] },
  )
}

describe('AgentWorkspacePage', () => {
  it("moves to the agent's one address, in its home workspace, keeping the tab and query", async () => {
    // /w/dimagi/agents/hal showed "Nothing from Hal is waiting on you" while the
    // Agents table linked Hal to /w/connect: one agent, two pages, two scopes.
    getAgent.mockResolvedValue(partial({ slug: 'hal', name: 'Hal', workspace: 'connect' }))
    getAgentHold.mockResolvedValue(partial({ held: false }))
    countTasks.mockResolvedValue(2)
    show('/w/dimagi/agents/hal/tasks?tab=waiting')
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/connect/agents/hal/tasks?tab=waiting 2'))
    // Its waiting count is the Tasks tab's list, counted and pinned to its home workspace.
    expect(countTasks).toHaveBeenCalledWith({ agent: 'hal', waiting: 'me' }, 'connect')
    expect(screen.getByTestId('badge').textContent).toBe('2')
  })

  it('stays put at its home address', async () => {
    getAgent.mockResolvedValue(partial({ slug: 'hal', name: 'Hal', workspace: 'connect' }))
    getAgentHold.mockResolvedValue(partial({ held: false }))
    countTasks.mockResolvedValue(0)
    show('/w/connect/agents/hal/overview')
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/connect/agents/hal/overview 0'))
  })
})
