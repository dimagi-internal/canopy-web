// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const getTeam = vi.fn()
vi.mock('@/api/workspaces', () => ({ getTeam }))

const { TeamPage } = await import('./TeamPage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function team(over: Record<string, unknown> = {}) {
  return {
    slug: 'strategy-board-1a2b', name: 'Virtual board', workspace: 'strategy', role: 'owner', can_manage: true,
    people: [{ user_id: 1, email: 'jj@example.com', name: 'Jonathan', role: 'owner' }],
    agents: [{ slug: 'paul-graham-ai', name: 'Paul Graham', role: 'viewer', email: 'paul-graham-ai@example.com' }],
    machines: [{ name: 'cloud-ec2-live', kind: 'cloud', online: true, owner_name: 'Jonathan', agents: ['paul-graham-ai'] }],
    ...over,
  }
}

function show(path = '/w/strategy-board-1a2b/team') {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes><Route path="/w/:workspace/team" element={<TeamPage />} /></Routes>
    </MemoryRouter>,
  )
}

describe('TeamPage', () => {
  it('shows its people, agents and the machines they run on', async () => {
    getTeam.mockResolvedValue(team())
    show()
    expect(await screen.findByText('Paul Graham')).toBeTruthy()
    expect(screen.getByText('Jonathan')).toBeTruthy()
    expect(screen.getByTestId('team-machines').textContent).toContain('Runs paul-graham-ai')
  })

  it('sends accounts to connections, lent on their share screen, not to a lend of its own', async () => {
    getTeam.mockResolvedValue(team())
    show()
    await screen.findByText('Paul Graham')
    expect(screen.getByTestId('team-accounts').textContent).toContain('share screen')
    expect(screen.getByRole('link', { name: 'the workspace' }).getAttribute('href')).toBe('/w/strategy/settings/connections')
    expect(screen.queryByText('Sign in to Google')).toBeNull()
  })

  it('offers member management only to someone who may manage the team', async () => {
    getTeam.mockResolvedValue(team({ can_manage: false }))
    show()
    await screen.findByText('Paul Graham')
    expect(screen.queryByText('Add or remove people and agents')).toBeNull()
  })
})
