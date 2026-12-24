// @vitest-environment jsdom
//
// The tenant half of the credential model: where every secret an agent uses lives.
// All of it is canopy vaults now — a workspace vault for what agents share, each
// agent's own vault, a runner's own login.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor } from '@testing-library/react'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'

const { listAgents } = vi.hoisted(() => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>() }))

vi.mock(import('@/api/agents'), () => ({ listAgents }))
vi.mock('./WorkspaceVaultsSection', () => ({ WorkspaceVaultsSection: () => <div data-testid="workspace-vaults" /> }))

const { WorkspaceSecretsPage } = await import('./WorkspaceSecretsPage')
const { renderWithRouter } = await import('@/testing/render')

function show() {
  return renderWithRouter(
    <WorkspaceSecretsPage />,
    { at: '/w/connect/settings/secrets', path: '/w/:workspace/settings/secrets' },
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceSecretsPage', () => {
  it('states the model: canopy vaults at every level', async () => {
    listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 0 })
    show()
    await waitFor(() => expect(screen.getByTestId('workspace-secrets')).toBeTruthy())
    const text = screen.getByTestId('workspace-secrets').textContent ?? ''
    expect(text).toContain('canopy vault')
    expect(screen.getByTestId('workspace-vaults')).toBeTruthy()
    expect(text).toContain('Each agent’s own vault')
    expect(text).toContain('What a runner itself holds')
  })

  it('links to each agent in this workspace for its own vault', async () => {
    listAgents.mockResolvedValue(partial({
      items: [
        { slug: 'hal', name: 'Hal', workspace: 'connect' },
        { slug: 'eva', name: 'Eva', workspace: 'dimagi' },   // another tenant
      ],
      total: 2, offset: 0, limit: 20,
    }))
    show()
    await waitFor(() => expect(screen.getByTestId('agent-vault-link-hal')).toBeTruthy())
    expect(screen.getByTestId('agent-vault-link-hal').getAttribute('href'))
      .toBe('/w/connect/agents/hal/settings/security')
    expect(screen.queryByTestId('agent-vault-link-eva')).toBeNull()
  })
})
