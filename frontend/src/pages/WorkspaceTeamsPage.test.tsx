// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const listTeams = vi.fn()
const createTeam = vi.fn()
const refresh = vi.fn(async () => {})
const role = vi.hoisted(() => ({ current: 'owner' }))
vi.mock('@/api/workspaces', () => ({ listTeams, createTeam }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({ workspaces: [{ slug: 'strategy', display_name: 'Strategy', role: role.current }], refresh }),
}))

const { WorkspaceTeamsPage } = await import('./WorkspaceTeamsPage')

afterEach(() => { cleanup(); vi.clearAllMocks(); role.current = 'owner' })

function show() {
  render(
    <MemoryRouter initialEntries={['/w/strategy/settings/teams']}>
      <Routes>
        <Route path="/w/:workspace/settings/teams" element={<WorkspaceTeamsPage />} />
        <Route path="/w/:workspace/settings/members" element={<div>people page</div>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('WorkspaceTeamsPage', () => {
  it('lists my teams', async () => {
    listTeams.mockResolvedValue([{ slug: 'strategy-board-1a2b', name: 'Virtual board', people: 1, agents: 3 }])
    show()
    expect((await screen.findByText('Virtual board')).getAttribute('href')).toBe('/w/strategy-board-1a2b/agents')
    expect(screen.getByText('1 person, 3 agents')).toBeTruthy()
  })

  it('makes one and opens its people', async () => {
    listTeams.mockResolvedValue([])
    createTeam.mockResolvedValue({ slug: 'strategy-board-1a2b' })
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
