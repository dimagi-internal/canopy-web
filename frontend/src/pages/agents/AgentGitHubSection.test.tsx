// @vitest-environment jsdom
//
// An agent acts on GitHub as whoever delegated it a token: its owner or an admin.
// Anyone the server says may delegate (`can_lend`) gets the
// pre-filled GitHub form and the paste box; anyone else is told whose it is. A refused token
// shows the server's own reason — that sentence (wrong resource owner, repo not
// selected) is the whole diagnosis.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'

import { makeMe } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'
import type { AgentGitHub } from '@/api/agents'
import { partial } from '@/testing/partial'

const { getAgentGitHub, setAgentGitHub, checkAgentGitHub, deleteAgentGitHub } = vi.hoisted(() => ({
  getAgentGitHub: vi.fn<typeof AgentsApi.getAgentGitHub>(),
  setAgentGitHub: vi.fn<typeof AgentsApi.setAgentGitHub>(),
  checkAgentGitHub: vi.fn<typeof AgentsApi.checkAgentGitHub>(),
  deleteAgentGitHub: vi.fn<typeof AgentsApi.deleteAgentGitHub>(),
}))
vi.mock(import('@/api/agents'), () => ({ getAgentGitHub, setAgentGitHub, checkAgentGitHub, deleteAgentGitHub }))

const { AgentGitHubSection } = await import('./AgentGitHubSection')

const UNSET = partial<AgentGitHub>({
  repo: 'dimagi-internal/echo',
  owner_email: 'olive@dimagi.com',
  lent_by_email: '',
  can_lend: true,
  create_url: 'https://github.com/settings/personal-access-tokens/new?name=canopy+echo',
  token_steps: ['Repository access: choose “Only select repositories” and add dimagi-internal/echo.'],
  set: false, login: '', name: '', expired: false, expiring_soon: false, checks: [], error: '',
})
const WORKING = {
  ...UNSET, set: true, lent_by_email: 'olive@dimagi.com', login: 'olive', name: 'Olive', expires_at: '2026-12-01T10:00:00Z',
  checks: [{ repo: 'dimagi-internal/echo', ok: true, detail: 'can open pull requests' }],
}

function show(email: string) {
  return renderApp(<AgentGitHubSection slug="echo" />, { me: makeMe({ email }) })
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentGitHubSection', () => {
  it('gives the owner the pre-filled GitHub form and a paste box', async () => {
    getAgentGitHub.mockResolvedValue(UNSET)
    show('olive@dimagi.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }))
    await waitFor(() => expect(screen.getByTestId('github-setup')).toBeTruthy())
    expect(screen.getByRole('link', { name: 'Create the token on GitHub' }).getAttribute('href'))
      .toBe(UNSET.create_url)
    expect(screen.getByTestId('github-setup').textContent).toContain('dimagi-internal/echo')
    expect((screen.getByLabelText('GitHub token') as HTMLInputElement).type).toBe('password')
    // 1Password otherwise takes the box for a sign-in form and offers to sign in to canopy.
    expect(screen.getByLabelText('GitHub token').getAttribute('data-1p-ignore')).toBe('true')
  })

  it('gives an admin the paste box too, and says whose token is in force', async () => {
    getAgentGitHub.mockResolvedValue({ ...WORKING, lent_by_email: 'ada@dimagi-ai.com', login: 'ada' })
    show('ada@dimagi-ai.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Replace token' }))
    await waitFor(() => expect(screen.getByTestId('github-setup')).toBeTruthy())
    expect(screen.getByTestId('github-status').textContent).toContain('acts as @ada')
    expect(screen.getByRole('button', { name: 'Withdraw' })).toBeTruthy()
  })

  it('offers Withdraw only to the person whose token is in force', async () => {
    getAgentGitHub.mockResolvedValue(WORKING)
    show('ada@dimagi-ai.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Replace token' }))
    await waitFor(() => expect(screen.getByTestId('github-setup')).toBeTruthy())
    expect(screen.queryByRole('button', { name: 'Withdraw' })).toBeNull()
  })

  it('says so when no machine can open a delegated token yet, and nothing about sealing', async () => {
    getAgentGitHub.mockResolvedValue({ ...UNSET, eligible_machines: [] })
    show('olive@dimagi.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }))
    const text = (await screen.findByTestId('github-who-can-open')).textContent
    expect(text).toContain('needs an approved device key first')
    cleanup()
    getAgentGitHub.mockResolvedValue({ ...UNSET, eligible_machines: ['cloud-ec2-2', 'jj-mbp-cdp'] })
    show('olive@dimagi.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }))
    await screen.findByTestId('github-setup')
    expect(screen.queryByTestId('github-who-can-open')).toBeNull()
    expect(screen.getByTestId('agent-github').textContent).not.toContain('Nobody can read it')
  })

  it('does not list machines, and offers no re-check for a token in the vault', async () => {
    getAgentGitHub.mockResolvedValue({ ...WORKING, in_vault: true, machines: ['cloud-ec2-2'],
                                       checked_by: 'cloud-ec2-2', checked_at: '2026-10-26T10:00:00Z' })
    show('olive@dimagi.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Replace token' }))
    await screen.findByTestId('github-setup')
    expect(screen.getByTestId('agent-github').textContent).not.toContain('cloud-ec2-2')
    expect(screen.queryByRole('button', { name: 'Check now' })).toBeNull()
  })

  it('tells its person to replace a token a machine found no longer works', async () => {
    getAgentGitHub.mockResolvedValue({ ...WORKING, in_vault: true, no_longer_works: true })
    show('olive@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('agent-github').textContent).toContain('Not working'))
    expect(screen.getByTestId('agent-github').textContent).toContain('no longer works — olive@dimagi.com replaces it')
  })

  it('tells anyone else it is the owner’s or an admin’s to delegate', async () => {
    getAgentGitHub.mockResolvedValue({ ...UNSET, can_lend: false })
    show('someone@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('agent-github')).toBeTruthy())
    expect(screen.queryByTestId('github-setup')).toBeNull()
    expect(screen.getByTestId('agent-github').textContent).toContain('or one of its')
  })

  it('shows the server’s reason when a pasted token is refused', async () => {
    getAgentGitHub.mockResolvedValue(UNSET)
    setAgentGitHub.mockRejectedValue(new Error('dimagi-internal/echo: the token cannot see this repo'))
    show('olive@dimagi.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }))
    await waitFor(() => expect(screen.getByLabelText('GitHub token')).toBeTruthy())
    fireEvent.change(screen.getByLabelText('GitHub token'), { target: { value: 'github_pat_x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('cannot see this repo'))
  })

  it('lists the repos whose agentless turns borrow this identity, read-only', async () => {
    getAgentGitHub.mockResolvedValue({ ...WORKING, identity_for_repos: ['canopy-web', 'connect-labs'] })
    show('someone@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('github-identity-for-repos')).toBeTruthy())
    const text = screen.getByTestId('github-identity-for-repos').textContent
    expect(text).toContain('canopy-web')
    expect(text).toContain('connect-labs')
  })

  it('says nothing about repos when none borrow it', async () => {
    getAgentGitHub.mockResolvedValue(WORKING)
    show('someone@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('github-status')).toBeTruthy())
    expect(screen.queryByTestId('github-identity-for-repos')).toBeNull()
  })

  it('says who it acts as and what it can do once set', async () => {
    getAgentGitHub.mockResolvedValue(WORKING)
    show('someone@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('github-status').textContent).toContain('@olive'))
    expect(screen.getByTestId('agent-github').textContent).toContain('Working')
    // Only a failing check is worth a line.
    expect(screen.queryByTestId('github-checks')).toBeNull()
    cleanup()
    getAgentGitHub.mockResolvedValue({ ...WORKING, checks: [{ repo: 'dimagi-internal/echo', ok: false, detail: 'cannot open pull requests' }] })
    show('someone@dimagi.com')
    await waitFor(() => expect(screen.getByTestId('github-checks').textContent).toContain('cannot open pull requests'))
  })
})
