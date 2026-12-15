// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const getTeam = vi.fn()
const lendTeamGoogle = vi.fn()
const getTeamGoogleLend = vi.fn()
const withdrawTeamLent = vi.fn()
vi.mock('@/api/workspaces', () => ({ getTeam, lendTeamGoogle, getTeamGoogleLend, withdrawTeamLent }))

const { TeamPage, lendOutcome } = await import('./TeamPage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

const lent = {
  id: 7, name: 'google-delegated-eva@dimagi-ai.com', label: '', provider: 'google', account: 'eva@dimagi-ai.com',
  services: ['drive', 'docs'], lent_by_email: 'jj@dimagi.com', lent_by_name: 'Jonathan', purpose: '',
  machines: ['cloud-ec2-live'], waiting: [], in_force: true, can_withdraw: true,
  created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
}

function team(over: Record<string, unknown> = {}) {
  return {
    slug: 'strategy-board-1a2b', name: 'Virtual board', workspace: 'strategy', role: 'owner', can_manage: true,
    people: [{ user_id: 1, email: 'jj@dimagi.com', name: 'Jonathan', role: 'owner' }],
    agents: [{ slug: 'paul-graham-ai', name: 'Paul Graham', role: 'viewer', email: 'paul-graham-ai@dimagi.ai' }],
    machines: [{ name: 'cloud-ec2-live', kind: 'cloud', online: true, owner_name: 'Jonathan', agents: ['paul-graham-ai'] }],
    lent: [lent], ...over,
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
  it('shows its people, agents, machines and the accounts lent to it', async () => {
    getTeam.mockResolvedValue(team())
    show()
    expect(await screen.findByText('Paul Graham')).toBeTruthy()
    expect(screen.getByTestId('team-machines').textContent).toContain('Runs paul-graham-ai')
    expect(screen.getByTestId('team-lent').textContent).toContain('eva@dimagi-ai.com')
    expect(screen.getByTestId('team-lent').textContent).toContain('Opens on cloud-ec2-live')
    expect(screen.getByTestId('team-lend')).toBeTruthy()
  })

  it('offers no lending to someone who cannot manage the team', async () => {
    getTeam.mockResolvedValue(team({ can_manage: false, lent: [{ ...lent, can_withdraw: false }] }))
    show()
    await screen.findByText('Paul Graham')
    expect(screen.queryByTestId('team-lend')).toBeNull()
    expect(screen.queryByText('Withdraw')).toBeNull()
  })

  it('starts the sign-in and goes to Google', async () => {
    getTeam.mockResolvedValue(team({ lent: [] }))
    lendTeamGoogle.mockResolvedValue({ id: 'm1', runner: 'cloud-ec2-live', status: 'requested' })
    getTeamGoogleLend.mockResolvedValue({ id: 'm1', status: 'awaiting', authorize_url: 'https://accounts.google.com/x' })
    const assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, assign })
    show()
    fireEvent.change(await screen.findByLabelText('Lend a Google account'), { target: { value: 'eva@dimagi-ai.com' } })
    fireEvent.click(screen.getByText('Sign in to Google'))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://accounts.google.com/x'))
    expect(lendTeamGoogle).toHaveBeenCalledWith('strategy-board-1a2b', 'eva@dimagi-ai.com', ['drive', 'docs', 'sheets', 'slides'])
    vi.unstubAllGlobals()
  })

  it('says how a lend ended', () => {
    expect(lendOutcome('ok')?.ok).toBe(true)
    expect(lendOutcome('wrong-account')?.ok).toBe(false)
    expect(lendOutcome(null)).toBeNull()
  })
})
