// @vitest-environment jsdom
//
// The External accounts tab is ONE list: a row per account, every row alike
// (service name | status and one short detail | one action).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { leavePage } from '@/lib/leavePage'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { makeMe, makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'
import type * as MailApi from '@/api/mail'
import type * as ConnectionsApi from '@/api/connections'
import { partial, type DeepPartial } from '@/testing/partial'
import type { AgentGitHub } from '@/api/agents'
import type { ConnectionOut } from '@/api/connections'

vi.mock('@/lib/leavePage')

const m = vi.hoisted(() => ({
  getAgentSharedVaults: vi.fn(async () => []),
  getAgentCredentialStatus: vi.fn<typeof AgentsApi.getAgentCredentialStatus>(),
  getAgentGitHub: vi.fn<typeof AgentsApi.getAgentGitHub>(),
  startGoogleMint: vi.fn<typeof AgentsApi.startGoogleMint>(),
  getGoogleMint: vi.fn<typeof AgentsApi.getGoogleMint>(),
  getAgentMailbox: vi.fn<typeof MailApi.getAgentMailbox>(),
  listAgentConnections: vi.fn<typeof ConnectionsApi.listAgentConnections>(),
  role: { current: null as string | null },
}))
vi.mock(import('@/api/agents'), () => ({
  getAgentCredentialStatus: m.getAgentCredentialStatus,
  getAgentGitHub: m.getAgentGitHub,
  setAgentGitHub: vi.fn<typeof AgentsApi.setAgentGitHub>(),
  checkAgentGitHub: vi.fn<typeof AgentsApi.checkAgentGitHub>(),
  deleteAgentGitHub: vi.fn<typeof AgentsApi.deleteAgentGitHub>(),
  startGoogleMint: m.startGoogleMint,
  getGoogleMint: m.getGoogleMint,
  listAgents: vi.fn<typeof AgentsApi.listAgents>().mockResolvedValue(partial({ items: [] })),
  listProjects: vi.fn<typeof AgentsApi.listProjects>().mockResolvedValue([]),
}))
vi.mock(import('@/api/mail'), () => ({ getAgentMailbox: m.getAgentMailbox }))
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  listAgentConnections: m.listAgentConnections,
}))

const { AgentAccountsPanel } = await import('./AgentAccountsPanel')

const GITHUB = partial<AgentGitHub>({
  repo: 'dimagi-internal/eva', owner_email: 'jj@dimagi.com', lent_by_email: 'jj@dimagi.com', can_lend: true,
  create_url: 'https://github.com/settings/personal-access-tokens/new?name=canopy+eva',
  token_steps: [
    'Resource owner: choose dimagi-internal.',
    'Repository access: choose “Only select repositories” and add dimagi-internal/eva.',
  ],
  set: true, login: 'jjackson', expired: false, expiring_soon: false, checks: [], error: '',
  expires_at: '2027-02-01T10:00:00Z', in_vault: true, machines: ['m1'], eligible_machines: ['m1'],
})
const provider = (name: string, title: string, over: Record<string, unknown> = {}) =>
  ({ name, title, workspace: 'w', workspace_name: 'W', configured: true, ...over })
const conn = (over: DeepPartial<ConnectionOut> = {}) => partial<ConnectionOut>({
  id: '3', provider: 'salesforce', title: 'Salesforce', account_label: 'eva@dimagi-ai.com', workspace: 'w',
  workspace_name: 'W', instance_url: '', needs_reconnect: false, usable: true, missing_scopes: [],
  connected_at: '2026-10-01T00:00:00Z', last_used_at: null, connected_by_email: 'jj@dimagi.com',
  granted_from: null, shared_with: [], state: 'active', ...over,
})
const GOG = { name: 'gog-token', declared: true, set: true, source: 'canopy', updated_at: null }

function show(opts: { isAdmin?: boolean; email?: string | null; googleAccount?: string | null } = {}) {
  const { isAdmin = true, email = 'eva@dimagi-ai.com', googleAccount = null } = opts
  return renderApp(
    <AgentAccountsPanel agent={{ slug: 'eva', email, google_account: googleAccount, workspace: 'w' }} isAdmin={isAdmin} />,
    {
      at: '/agents/eva/settings/accounts',
      me: makeMe({ email: 'jj@dimagi.com' }),
      // The caller's role in the agent's workspace `w` (none: not a member there).
      workspaces: m.role.current ? [makeWorkspace({ slug: 'w', display_name: 'W', role: m.role.current })] : [],
    },
  )
}
const names = () => screen.getAllByRole('listitem').map((r) => r.firstElementChild!.firstElementChild!.textContent)

beforeEach(() => {
  vi.clearAllMocks()
  m.role.current = null
  m.getAgentCredentialStatus.mockResolvedValue(partial([GOG]))
  m.getAgentGitHub.mockResolvedValue(GITHUB)
  m.getAgentMailbox.mockRejectedValue(new Error('none'))
  m.listAgentConnections.mockResolvedValue(partial({
    providers: [provider('google', 'Google'), provider('salesforce', 'Salesforce')],
    connections: [],
  }))
})
afterEach(cleanup)

describe('External accounts list', () => {
  it('one row per account', async () => {
    show()
    await screen.findByText('Salesforce')
    expect(names()).toEqual(['GitHub', 'Google (gog)', 'Google', 'Salesforce'])
    // every row: a pill and one action
    for (const row of screen.getAllByRole('listitem')) {
      expect(row.querySelector('[data-slot="status-badge"]')).toBeTruthy()
      expect(within(row).getAllByRole('button').length).toBe(1)
    }
    expect(screen.queryByText(/delegated credential/i)).toBeNull()
    expect(document.querySelectorAll('table').length).toBe(0)
    expect(screen.getByTestId('github-status').textContent).toContain('acts as @jjackson')
    expect(screen.getByTestId('github-status').textContent).toContain('expires')
  })

  it('a mailbox keeps its gog row and the Google connection can still be made beside it', async () => {
    show()
    await screen.findByText('Salesforce')
    expect(names().filter((n) => n?.startsWith('Google'))).toEqual(['Google (gog)', 'Google'])
    expect(screen.getByTestId('credential-status-mailbox').textContent).toContain('eva@dimagi-ai.com')
    const row = screen.getByTestId('agent-connection-provider-google')
    expect(within(row).getByRole('button', { name: 'Connect Google' })).toBeTruthy()
    expect(row.textContent).toContain('Separate from the gog sign-in above')
  })

  it('a Connections Google connection already made is still listed', async () => {
    m.listAgentConnections.mockResolvedValue(partial({
      providers: [provider('google', 'Google'), provider('salesforce', 'Salesforce')],
      connections: [conn({ id: '9', provider: 'google', title: 'Google', account_label: 'other@dimagi.com' })],
    }))
    show()
    await screen.findByText('other@dimagi.com', { exact: false })
    expect(names()).toEqual(['GitHub', 'Google (gog)', 'Google', 'Salesforce'])
    expect(within(screen.getByTestId('agent-connection-9')).getByRole('button', { name: 'Disconnect' })).toBeTruthy()
  })

  it('Connections Google shows when no mailbox', async () => {
    m.getAgentCredentialStatus.mockResolvedValue([])
    show({ email: null })
    await screen.findByText('Salesforce')
    expect(names()).toEqual(['GitHub', 'Google', 'Salesforce'])
    expect(screen.queryByTestId('credential-status-mailbox')).toBeNull()
    expect(within(screen.getByTestId('agent-connection-provider-google')).getByRole('button', { name: 'Connect Google' })).toBeTruthy()
  })

  it('a canopy-hosted mailbox offers no Google sign-in when there is no Google account', async () => {
    m.getAgentCredentialStatus.mockResolvedValue([])
    m.getAgentMailbox.mockResolvedValue(partial({ kind: 'hosted', live: true }))
    show()
    await screen.findByTestId('credential-status-email')
    expect(screen.queryByTestId('credential-status-mailbox')).toBeNull()
    // ...but says where to name its Google account, so one can be connected
    const pointer = screen.getByTestId('credential-status-google-account')
    expect(pointer.textContent).toContain('None named')
    expect(within(pointer).getByRole('link', { name: 'Name one' }).getAttribute('href')).toBe('#reach')
  })

  it('a canopy-hosted mailbox with its own Google account offers Connect Google for that account', async () => {
    // An agent whose email canopy hosts (SES) can still own a Google account for Calendar
    // and Drive. Its sign-in (the gog-token a turn's `canopy cred google-token` reads) must
    // be reachable here, not only through an API call.
    m.getAgentCredentialStatus.mockResolvedValue([])
    m.getAgentMailbox.mockResolvedValue(partial({ kind: 'hosted', live: true }))
    show({ googleAccount: 'eva@family.example' })
    await screen.findByTestId('credential-status-email')
    const row = await screen.findByTestId('credential-status-mailbox')
    expect(screen.queryByTestId('credential-status-google-account')).toBeNull()
    expect(row.textContent).toContain('eva@family.example')
    expect(row.textContent).toContain('Not connected')
    fireEvent.click(within(row).getByRole('button', { name: 'Connect Google' }))
    await waitFor(() => expect(m.startGoogleMint).toHaveBeenCalledWith('eva'))
  })

  it('offers a sign-in link to open in another browser, and does not leave the page', async () => {
    // Signing in as the agent's own Google account usually happens in another browser;
    // Google's mid-sign-in address cannot move between browsers, the starting link can.
    const url = 'https://accounts.google.com/o/oauth2/v2/auth?state=s'
    m.startGoogleMint.mockResolvedValue(partial({ id: 'm1', runner: 'cloud-1', status: 'requested', authorize_url: '' }))
    m.getGoogleMint.mockResolvedValue(partial({ id: 'm1', status: 'awaiting', authorize_url: url }))
    const assign = vi.mocked(leavePage)
    assign.mockClear()
    m.getAgentCredentialStatus.mockResolvedValue([])
    show()
    const row = await screen.findByTestId('credential-status-mailbox')
    fireEvent.click(within(row).getByTestId('google-mint-another-browser'))
    const box = await screen.findByTestId('google-mint-elsewhere')
    expect((within(box).getByLabelText('Sign-in link') as HTMLInputElement).value).toBe(url)
    expect(within(box).getByRole('link', { name: 'Copy link' })).toBeTruthy()
    expect(screen.getByTestId('google-mint-progress').textContent).toContain('eva@dimagi-ai.com')
    expect(m.startGoogleMint).toHaveBeenCalledWith('eva')
    expect(assign).not.toHaveBeenCalled()
  })

  it('connected Google says Reconnect, not Connect', async () => {
    show()
    const row = await screen.findByTestId('credential-status-mailbox')
    expect(within(row).getByRole('button', { name: 'Reconnect' })).toBeTruthy()
    expect(within(row).queryByRole('button', { name: 'Connect Google' })).toBeNull()
    expect(row.textContent).toContain('Connected')
    fireEvent.click(within(row).getByRole('button', { name: 'Reconnect' }))
    await waitFor(() => expect(m.startGoogleMint).toHaveBeenCalledWith('eva'))
  })

  it('an unconnected mailbox says Not connected and offers Connect Google', async () => {
    m.getAgentCredentialStatus.mockResolvedValue([])
    show()
    const row = await screen.findByTestId('credential-status-mailbox')
    expect(row.textContent).toContain('Not connected')
    expect(within(row).getByRole('button', { name: 'Connect Google' })).toBeTruthy()
  })

  it('GitHub explanation is gone and Replace token opens the link and paste box', async () => {
    show()
    const row = await screen.findByTestId('agent-github')
    expect(row.textContent).not.toMatch(/delegated|sealed|Nobody can read/i)
    expect(row.textContent).not.toMatch(/Resource owner|extract/)
    expect(screen.queryByLabelText('GitHub token')).toBeNull()
    fireEvent.click(within(row).getByRole('button', { name: 'Replace token' }))
    const link = within(row).getByRole('link', { name: 'Create the token on GitHub' })
    expect(link.getAttribute('href')).toBe(GITHUB.create_url)
    expect(link.getAttribute('target')).toBe('_blank')
    const steps = within(row).getByTestId('github-token-steps')
    expect(within(steps).getAllByRole('listitem').map((li) => li.textContent)).toEqual(GITHUB.token_steps)
    expect(row.textContent).toContain('Whoever runs a machine that uses this token could extract it.')
    expect(within(row).getByLabelText('GitHub token')).toBeTruthy()
    expect(within(row).getByRole('button', { name: 'Save' })).toBeTruthy()
    expect(within(row).getByRole('button', { name: 'Withdraw' })).toBeTruthy()
  })

  it('an unset GitHub says Connect GitHub, and nobody who cannot delegate gets an action', async () => {
    m.getAgentGitHub.mockResolvedValue({ ...GITHUB, set: false, login: '' })
    show()
    expect(await screen.findByRole('button', { name: 'Connect GitHub' })).toBeTruthy()
    cleanup()
    m.getAgentGitHub.mockResolvedValue({ ...GITHUB, set: false, login: '', can_lend: false })
    show()
    await screen.findByText(/can delegate their GitHub identity/)
    expect(within(screen.getByTestId('agent-github')).queryByRole('button')).toBeNull()
  })

  it('not set up shows a link, not a disabled button', async () => {
    m.role.current = 'admin'
    m.listAgentConnections.mockResolvedValue(partial({
      providers: [provider('google', 'Google'), provider('salesforce', 'Salesforce', { configured: false })],
      connections: [],
    }))
    show()
    const row = await screen.findByTestId('agent-connection-provider-salesforce')
    expect(row.textContent).toContain('Not set up')
    expect(within(row).getByRole('link', { name: 'Set it up' }).getAttribute('href')).toBe('/w/w/settings/connections')
    expect(within(row).queryByRole('button')).toBeNull()
  })

  it('non-admin sees no Connections rows', async () => {
    show({ isAdmin: false })
    await screen.findByTestId('credential-status-mailbox')
    expect(names()).toEqual(['GitHub', 'Google (gog)'])
    expect(m.listAgentConnections).not.toHaveBeenCalled()
  })

  it('an unconnected Salesforce is a neutral pill with a primary Connect button', async () => {
    show()
    const row = await screen.findByTestId('agent-connection-provider-salesforce')
    expect(row.querySelector('[data-slot="status-badge"]')!.getAttribute('data-tone')).toBe('neutral')
    expect(within(row).getByRole('button', { name: 'Connect Salesforce' })).toBeTruthy()
  })
})
