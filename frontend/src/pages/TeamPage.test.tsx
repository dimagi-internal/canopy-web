// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import type * as WorkspacesApi from '@/api/workspaces'
import type { TeamPageOut } from '@/api/workspaces'
import { partial, type DeepPartial } from '@/testing/partial'

const getTeam = vi.fn<typeof WorkspacesApi.getTeam>()
const setTeamPurpose = vi.fn<typeof WorkspacesApi.setTeamPurpose>()
vi.mock(import('@/api/workspaces'), () => ({ getTeam, setTeamPurpose }))

const { TeamPage } = await import('./TeamPage')
const { renderWithRouter } = await import('@/testing/render')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function team(over: DeepPartial<TeamPageOut> = {}) {
  return partial<TeamPageOut>({
    slug: 'strategy-board-1a2b', name: 'Virtual board', workspace: 'strategy', role: 'owner', can_manage: true,
    people: [{ user_id: 1, email: 'jj@example.com', name: 'Jonathan', role: 'owner' }],
    agents: [{ slug: 'paul-graham-ai', name: 'Paul Graham', role: 'viewer', email: 'paul-graham-ai@example.com' }],
    machines: [{ name: 'cloud-ec2-live', kind: 'cloud', online: true, owner_name: 'Jonathan', agents: ['paul-graham-ai'] }],
    ...over,
  })
}

function show(path = '/w/strategy-board-1a2b/team') {
  renderWithRouter(<TeamPage />, { at: path, path: '/w/:workspace/team' })
}

describe('TeamPage', () => {
  it('shows its people, agents and the machines they run on', async () => {
    getTeam.mockResolvedValue(team())
    show()
    expect(await screen.findByText('Paul Graham')).toBeTruthy()
    expect(screen.getByText('Jonathan')).toBeTruthy()
    expect(screen.getByTestId('team-machines').textContent).toContain('Runs paul-graham-ai')
  })

  it("sends accounts to connections, lent on each connection's own page, not to a lend of its own", async () => {
    getTeam.mockResolvedValue(team())
    show()
    await screen.findByText('Paul Graham')
    expect(screen.getByTestId('team-accounts').textContent).toContain('pick these agents on its page')
    expect(screen.getByRole('link', { name: 'the workspace' }).getAttribute('href')).toBe('/w/strategy/settings/connections')
    expect(screen.queryByText('Sign in to Google')).toBeNull()
  })

  it('says what the team is for, and lets a manager change it', async () => {
    getTeam.mockResolvedValue(team({ purpose: 'Advice on decks' }))
    setTeamPurpose.mockResolvedValue(team({ purpose: 'Advice on hard calls' }))
    show()
    expect(await screen.findByText('Advice on decks')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    fireEvent.change(screen.getByLabelText('What this team is for', { selector: 'textarea' }), { target: { value: 'Advice on hard calls' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByText('Advice on hard calls')).toBeTruthy()
    expect(setTeamPurpose).toHaveBeenCalledWith('strategy-board-1a2b', 'Advice on hard calls')
  })

  it('keeps what was typed when saving fails', async () => {
    getTeam.mockResolvedValue(team({ purpose: '' }))
    setTeamPurpose.mockRejectedValue(new Error('Could not save it'))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Add it' }))
    fireEvent.change(screen.getByLabelText('What this team is for', { selector: 'textarea' }), { target: { value: 'Mine' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect((await screen.findByRole('alert')).textContent).toBe('Could not save it')
    expect((screen.getByLabelText('What this team is for', { selector: 'textarea' }) as HTMLTextAreaElement).value).toBe('Mine')
  })

  it('offers no edit to someone who may not manage it, and no empty heading', async () => {
    getTeam.mockResolvedValue(team({ can_manage: false, purpose: '' }))
    show()
    await screen.findByText('Paul Graham')
    expect(screen.queryByTestId('team-purpose')).toBeNull()
  })

  it('offers member management only to someone who may manage the team', async () => {
    getTeam.mockResolvedValue(team({ can_manage: false }))
    show()
    await screen.findByText('Paul Graham')
    expect(screen.queryByText('Add or remove people and agents')).toBeNull()
  })
})
