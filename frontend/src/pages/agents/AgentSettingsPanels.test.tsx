// @vitest-environment jsdom
//
// The credential panels of an agent's Settings: its secrets and who can open
// them (the Security tab), and its External accounts.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { ApiError } from '@/api/problem'
import type * as AgentsApi from '@/api/agents'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import type { VaultKeysetOut } from '@/api/vault'
import { partial } from '@/testing/partial'

const { getAgentCredentialStatus, setAgentCredentials,
        deleteAgentCredential, startGoogleMint, revealZkValue } = vi.hoisted(() => {
  return {
    getAgentCredentialStatus: vi.fn<typeof AgentsApi.getAgentCredentialStatus>(),
    setAgentCredentials: vi.fn<typeof AgentsApi.setAgentCredentials>(),
    deleteAgentCredential: vi.fn<typeof AgentsApi.deleteAgentCredential>(),
    startGoogleMint: vi.fn<typeof AgentsApi.startGoogleMint>(),
    revealZkValue: vi.fn(),
  }
})

vi.mock(import('@/api/agents'), () => ({
  getAgentSharedVaults: vi.fn<typeof AgentsApi.getAgentSharedVaults>(async () => []),
  getAgentCredentialStatus, setAgentCredentials,
  deleteAgentCredential, startGoogleMint, getGoogleMint: vi.fn<typeof AgentsApi.getGoogleMint>(),
  // The GitHub section has its own tests; here it only has to not throw.
  getAgentGitHub: () => new Promise(() => {}),
}))

// Device keys + the read log have their own tests (DeviceKeysTable.test.tsx).
const { getCredentialAlerts, getPatRotation, setPatRotation, rotatePatNow } = vi.hoisted(() => ({
  getCredentialAlerts: vi.fn<typeof DeviceKeysApi.getCredentialAlerts>(),
  getPatRotation: vi.fn<typeof DeviceKeysApi.getPatRotation>(),
  setPatRotation: vi.fn<typeof DeviceKeysApi.setPatRotation>(),
  rotatePatNow: vi.fn<typeof DeviceKeysApi.rotatePatNow>(),
}))
vi.mock(import('@/api/deviceKeys'), () => ({
  getAgentDeviceKeys: () => Promise.resolve([]),
  giveCanopyLogin: vi.fn<typeof DeviceKeysApi.giveCanopyLogin>(),
  getCredentialReads: () => Promise.resolve([]),
  approveRunnerDeviceKey: vi.fn<typeof DeviceKeysApi.approveRunnerDeviceKey>(),
  revokeRunnerDeviceKey: vi.fn<typeof DeviceKeysApi.revokeRunnerDeviceKey>(),
  getCredentialAlerts, getPatRotation, setPatRotation, rotatePatNow,
}))
// Reveal opens the value in the browser with the person's vault key (`revealZkValue`,
// tested in src/vault); here it only has to be called.
vi.mock('@/vault/operations', async (orig) => ({
  ...(await orig<typeof import('@/vault/operations')>()),
  revealZkValue,
}))
// No vault key on the agent yet: Save goes through the passkey-gated route.
vi.mock(import('@/api/vault'), async (orig) => ({
  ...(await orig()),
  getZkState: () => Promise.reject(new Error('off')),
  getKeyset: () => Promise.resolve(partial<VaultKeysetOut>({ exists: true })),
}))
vi.mock(import('@/api/mail'), () => ({ getAgentMailbox: () => Promise.reject(new Error('none')) }))

const ROTATION = {
  enabled: false, period_days: 30, last_rotated_at: null, next_due_at: null,
  enabled_by_email: '', history: [],
}

const { AgentSecretsPanel } = await import('./AgentSecretsPanel')
const { AgentAccountsPanel } = await import('./AgentAccountsPanel')
const { AgentSecurityPanel } = await import('./AgentSecurityPanel')

const AGENT = { slug: 'echo', workspace: 'connect' }

const inRouter = (ui: React.ReactElement) => renderWithRouter(ui)

beforeEach(() => {
  getCredentialAlerts.mockResolvedValue([])
  getPatRotation.mockResolvedValue(ROTATION)
  getAgentCredentialStatus.mockResolvedValue([])
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('Security — its secrets', () => {
  it('changes a key in its row, through the passkey-gated route', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'NOVA_API_KEY', declared: true, set: true, source: 'canopy-web', updated_at: null },
    ]))
    setAgentCredentials.mockResolvedValue(partial([
      { name: 'NOVA_API_KEY', declared: true, set: true, source: 'canopy-web', updated_at: '2026-10-22T00:00:00Z' },
    ]))
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Change NOVA_API_KEY' }))
    fireEvent.change(screen.getByLabelText('New value for NOVA_API_KEY'), { target: { value: 'new-key' } })
    fireEvent.click(screen.getByTestId('vault-save-NOVA_API_KEY'))
    await waitFor(() => expect(setAgentCredentials).toHaveBeenCalledWith('echo', { NOVA_API_KEY: 'new-key' }))
  })

  it('stores a JSON key file from disk on one line on Save (a value with a line break is not an env var)', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'GOOGLE_PROVISIONER_KEY', declared: true, set: false, source: 'unset', updated_at: null },
    ]))
    setAgentCredentials.mockResolvedValue([])
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Set GOOGLE_PROVISIONER_KEY' }))
    const key = '{\n  "type": "service_account"\n}\n'
    fireEvent.change(screen.getByTestId('upload-GOOGLE_PROVISIONER_KEY'), { target: { files: [new File([key], 'key.json')] } })
    await waitFor(() => expect((screen.getByLabelText('New value for GOOGLE_PROVISIONER_KEY') as HTMLTextAreaElement).value)
      .toBe('{"type": "service_account"}'))
    fireEvent.click(screen.getByTestId('vault-save-GOOGLE_PROVISIONER_KEY'))
    await waitFor(() => expect(setAgentCredentials).toHaveBeenCalledWith(
      'echo', { GOOGLE_PROVISIONER_KEY: '{"type": "service_account"}' }))
  })

  it('says what needs you: a declared key with no value, a stored one nothing declares', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'NOVA_API_KEY', declared: true, set: false, source: '', updated_at: null },
      { name: 'OLD_TOKEN', declared: false, set: true, source: 'canopy-web', updated_at: null },
      { name: 'OCS_API_TOKEN', declared: true, set: true, source: 'canopy-web', updated_at: null },
    ]))
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    const summary = await screen.findByTestId('agent-credentials-summary')
    expect(summary.textContent).toContain('1 stored secret(s) nothing declares')
    expect(summary.textContent).toContain('1 declared secret(s) have no value')
    expect(within(screen.getByTestId('vault-row-NOVA_API_KEY')).getByText('no value')).toBeTruthy()
    expect(within(screen.getByTestId('vault-row-OLD_TOKEN')).getByText('not declared')).toBeTruthy()
  })

  it('reveals one stored value on demand, and hides it again', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'nova-api-key', declared: true, set: true, source: 'canopy', updated_at: null },
    ]))
    revealZkValue.mockResolvedValue('the-plaintext')
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    fireEvent.click(await screen.findByTestId('reveal-nova-api-key'))
    await waitFor(() => expect(screen.getByTestId('revealed-nova-api-key').textContent).toContain('the-plaintext'))
    expect(revealZkValue).toHaveBeenCalledWith('echo', 'nova-api-key', expect.any(Function))
    fireEvent.click(screen.getByTestId('reveal-nova-api-key'))
    expect(screen.queryByTestId('revealed-nova-api-key')).toBeNull()
  })

  it('shows the server’s reason when a reveal is refused', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'nova-api-key', declared: true, set: true, source: 'canopy', updated_at: null },
    ]))
    revealZkValue.mockRejectedValue(
      new ApiError(403, 'Confirm it’s you with your passkey, then try again.', {
        detail: 'Confirm it’s you with your passkey, then try again.',
      }),
    )
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    fireEvent.click(await screen.findByTestId('reveal-nova-api-key'))
    expect((await screen.findByTestId('vault-error')).textContent).toBe(
      'Confirm it’s you with your passkey, then try again.',
    )
  })

  it('offers a viewer who cannot edit no Reveal, and says who can', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'nova-api-key', declared: true, set: true, source: 'canopy', updated_at: null },
    ]))
    inRouter(<AgentSecretsPanel agent={{ ...AGENT, name: 'Echo' }} canEdit={false} />)
    await screen.findByTestId('vault-row-nova-api-key')
    expect(screen.queryByTestId('reveal-nova-api-key')).toBeNull()
    const note = screen.getByTestId('credentials-note')
    expect(note.textContent).toContain('asks for your passkey')
    expect(note.textContent).toContain('Only Echo’s admins can change or reveal them.')
    expect(getCredentialAlerts).not.toHaveBeenCalled()
  })

  it('shows read alerts naming a key in its read history', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'canopy-pat', declared: true, set: true, source: 'canopy-web', updated_at: null,
        last_read_at: '2026-10-16T00:00:00Z', read_count: 3 },
    ]))
    getCredentialAlerts.mockResolvedValue(partial([
      { id: 1, kind: 'no-turn', detail: 'a box read outside a turn', refs: ['canopy-pat'], user_email: '',
        runner: '', runner_name: '', turn_id: '', occurrences: 4, notified: true,
        created_at: '2026-10-16T00:00:00Z', last_seen_at: '2026-10-16T00:10:00Z' },
    ]))
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    // The row says only when it was last used; the log is behind its Activity button.
    const activity = await screen.findByTestId('vault-details-canopy-pat')
    expect(screen.queryByTestId('cred-alerts-canopy-pat')).toBeNull()
    fireEvent.click(activity)
    expect(await screen.findByTestId('cred-alerts-canopy-pat')).toBeTruthy()
  })
})

describe('External accounts', () => {
  // An agent with declared 0 secrets and a mailbox set still gets the button;
  // otherwise re-minting its mailbox needs a terminal and a hand-written secret.
  it('puts the unconnected mailbox and its action on one row, first in the list after GitHub', async () => {
    getAgentCredentialStatus.mockResolvedValue([])
    inRouter(<AgentAccountsPanel agent={{ ...AGENT, email: 'echo@dimagi-ai.com' }} />)
    const mailbox = await screen.findByTestId('credential-status-mailbox')
    expect(mailbox.textContent).toContain('Not connected')
    expect(within(mailbox).getByRole('button', { name: 'Connect Google' })).toBeTruthy()
    expect(screen.getByTestId('agent-accounts').querySelector('[role="list"]')).toBe(screen.getByTestId('credential-status'))
  })

  it('offers no mailbox row to an agent with neither a mailbox nor a gog-token', async () => {
    getAgentCredentialStatus.mockResolvedValue([])
    inRouter(<AgentAccountsPanel agent={AGENT} />)
    await waitFor(() => expect(getAgentCredentialStatus).toHaveBeenCalled())
    expect(screen.queryByText('Connect Google')).toBeNull()
    expect(screen.queryByTestId('credential-status-mailbox')).toBeNull()
  })

  it('reads a stored gog-token as a connected mailbox', async () => {
    getAgentCredentialStatus.mockResolvedValue(partial([
      { name: 'gog-token', declared: true, set: true, source: 'canopy', updated_at: null },
    ]))
    inRouter(<AgentAccountsPanel agent={AGENT} />)
    expect((await screen.findByTestId('credential-status-mailbox')).textContent).toContain('Connected')
  })
})

describe('Security — about the agent', () => {
  it('shows the canopy login and a closed test vault key', async () => {
    inRouter(<AgentSecurityPanel agent={AGENT} canEdit />)
    expect(await screen.findByTestId('agent-canopy-login')).toBeTruthy()
    expect(screen.getByTestId('vault-section-agent-test-key').getAttribute('aria-expanded')).toBe('false')
  })

  it('lists read alerts', async () => {
    getCredentialAlerts.mockResolvedValue(partial([
      { id: 1, kind: 'no-turn', detail: 'a box read outside a turn', refs: ['canopy-pat'], user_email: '',
        runner: '', runner_name: '', turn_id: '', occurrences: 4, notified: true,
        created_at: '2026-10-16T00:00:00Z', last_seen_at: '2026-10-16T00:10:00Z' },
    ]))
    getAgentCredentialStatus.mockResolvedValue([])
    inRouter(<AgentSecretsPanel agent={AGENT} />)
    const section = await screen.findByTestId('agent-credential-alerts')
    expect(within(section).getByText('Read outside a turn')).toBeTruthy()
    expect(within(section).getByText('4×')).toBeTruthy()
  })

  it('shows neither to someone who cannot edit', async () => {
    inRouter(<AgentSecurityPanel agent={AGENT} canEdit={false} />)
    await screen.findByTestId('agent-security')
    expect(screen.queryByTestId('agent-pat-rotation')).toBeNull()
    expect(getCredentialAlerts).not.toHaveBeenCalled()
  })
})
