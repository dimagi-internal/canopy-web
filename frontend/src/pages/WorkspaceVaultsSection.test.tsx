// @vitest-environment jsdom
//
// A workspace's vaults, one row each, each linking to its own page (VaultTabs.test.tsx
// covers what is on it). Values never appear: only names and counts.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ listWorkspaceVaults: vi.fn<typeof VaultApi.listWorkspaceVaults>(), createWorkspaceVault: vi.fn<typeof VaultApi.createWorkspaceVault>() }))
vi.mock(import('@/api/vault'), () => api)
const role = { current: 'owner' }

const { WorkspaceVaultsSection } = await import('./WorkspaceVaultsSection')

/** The section for `dimagi`, as someone holding `role.current` there. */
const renderSection = () =>
  renderApp(<WorkspaceVaultsSection slug="dimagi" />, { workspaces: [makeWorkspace({ slug: 'dimagi', role: role.current })] })

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceVaultsSection', () => {
  it('lists each vault, what it serves, and links to its page', async () => {
    api.listWorkspaceVaults.mockResolvedValue(partial([
      { vault_id: 'v1', workspace: 'dimagi', name: 'Shared', kv: 1, secrets: ['gog-oauth-client'],
        attachments: [{ id: 3, agent: null, workspace: 'dimagi' }], you: 'owner', members: [] },
      { vault_id: 'v2', workspace: 'dimagi', name: 'cloud-ec2-2 Claude credentials', kv: 0, secrets: [],
        attachments: [{ id: 4, agent: null, workspace: null, runner: 'r1', runner_name: 'cloud-ec2-2' }], you: 'owner', members: [] },
    ]))
    renderSection()
    const shared = await screen.findByText('Shared')
    expect(shared.getAttribute('href')).toBe('/w/dimagi/vaults/v1')
    expect(screen.getByTestId('ws-vault-v1').textContent).toContain('every agent in dimagi and below')
    expect(screen.getByTestId('ws-vault-v2').textContent).toContain('runner cloud-ec2-2')
    expect(screen.getByTestId('ws-vault-v2').textContent).toContain('none yet')
  })

  it('makes a locked vault when asked, and says which vaults are locked', async () => {
    api.listWorkspaceVaults.mockResolvedValue(partial([
      { vault_id: 'v1', workspace: 'dimagi', name: 'CI tokens', kv: 1, secrets: [], attachments: [], you: 'owner',
        members: [], approved_jobs_only: true },
    ]))
    api.createWorkspaceVault.mockResolvedValue(partial({ vault_id: 'v2', workspace: 'dimagi' }))
    renderSection()
    expect((await screen.findByTestId('ws-vault-v1')).textContent).toContain('locked')
    fireEvent.change(screen.getByLabelText('New vault name'), { target: { value: 'More tokens' } })
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'New vault' }))
    await waitFor(() => expect(api.createWorkspaceVault).toHaveBeenCalledWith('dimagi', 'More tokens', true))
  })

  it('offers New vault only to an owner, who is the only one the server lets make one', async () => {
    api.listWorkspaceVaults.mockResolvedValue([])
    renderSection()
    expect(await screen.findByTestId('ws-vault-create')).toBeTruthy()
    cleanup()
    role.current = 'admin'
    try {
      renderSection()
      expect(await screen.findByText('No vaults yet.')).toBeTruthy()
      expect(screen.queryByTestId('ws-vault-create')).toBeNull()
    } finally {
      role.current = 'owner'
    }
  })
})
