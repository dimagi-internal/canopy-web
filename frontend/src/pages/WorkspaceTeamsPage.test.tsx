// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { makeWorkspace } from '@/testing/factories'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const listTeams = vi.fn<typeof WorkspacesApi.listTeams>()
const createTeam = vi.fn<typeof WorkspacesApi.createTeam>()
const refresh = vi.fn(async () => {})
const role = { current: 'owner' }
vi.mock(import('@/api/workspaces'), () => ({ listTeams, createTeam }))

const { WorkspaceTeamsPage } = await import('./WorkspaceTeamsPage')
const { renderApp } = await import('@/testing/render')

afterEach(() => { cleanup(); vi.clearAllMocks(); role.current = 'owner' })

function show() {
  renderApp(
    <Routes>
      <Route path="/w/:workspace/settings/teams" element={<WorkspaceTeamsPage />} />
      <Route path="/w/:workspace/settings/members" element={<div>people page</div>} />
    </Routes>,
    {
      at: '/w/strategy/settings/teams',
      workspaces: [makeWorkspace({ slug: 'strategy', display_name: 'Strategy', role: role.current })],
      refreshWorkspaces: refresh,
    },
  )
}

describe('WorkspaceTeamsPage', () => {
  it('lists my teams', async () => {
    listTeams.mockResolvedValue(partial([{ slug: 'strategy-board-1a2b', name: 'Virtual board', people: 1, agents: 3 }]))
    show()
    expect((await screen.findByText('Virtual board')).getAttribute('href')).toBe('/w/strategy-board-1a2b/team')
    expect(screen.getByText('1 person, 3 agents')).toBeTruthy()
  })

  it('makes one and opens its people', async () => {
    listTeams.mockResolvedValue([])
    createTeam.mockResolvedValue(partial({ slug: 'strategy-board-1a2b' }))
    show()
    fireEvent.change(await screen.findByLabelText('Make a team'), { target: { value: 'Virtual board' } })
    fireEvent.click(screen.getByRole('button', { name: 'Make team' }))
    await waitFor(() => expect(screen.getByText('people page')).toBeTruthy())
    expect(createTeam).toHaveBeenCalledWith('strategy', 'Virtual board')
    expect(refresh).toHaveBeenCalled()
  })

  it('offers no form to someone who cannot manage members', async () => {
    role.current = 'editor'
    listTeams.mockResolvedValue([])
    show()
    expect(await screen.findByText('You are not in a team here.')).toBeTruthy()
    expect(screen.queryByLabelText('Make a team')).toBeNull()
  })
})
