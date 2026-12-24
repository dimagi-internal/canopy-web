// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { listHostSites, updateHostSite } from '@/api/hostSites'
import { HostSitesPage } from './HostSitesPage'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'
import type * as HostSitesApi from '@/api/hostSites'

vi.mock(import('@/api/hostSites'), async (real) => ({
  ...(await real()),
  listHostSites: vi.fn<typeof HostSitesApi.listHostSites>(),
  updateHostSite: vi.fn<typeof HostSitesApi.updateHostSite>(),
}))
vi.mock(import('@/api/agents'), async (real) => ({
  ...(await real()),
  listAgents: vi.fn<typeof AgentsApi.listAgents>(async () => partial({ items: [] })),
}))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({ workspaces: [{ slug: 'acme', role: 'owner' }] }),
}))
vi.mock('@/pages/hostSites/SiteHealthTable', () => ({ SiteHealthTable: () => null }))
vi.mock('@/pages/hostSites/SiteNeedsTable', () => ({ SiteNeedsSection: () => null }))

function site(over: object) {
  return {
    id: 7, name: 'example-site', origins: ['https://site.example'], agents: [], public_keys: [],
    default_agent: '', host_issuer: '', host_mcp_resource: '', jwks_url: '', revoked: false,
    may_call_claude: false, can_set_may_call_claude: true, reply_mode: 'final',
    live_probe: {}, traffic: {}, runner_requirements: [], ...over,
  } as unknown as Awaited<ReturnType<typeof listHostSites>>[number]
}

async function open(over: object) {
  vi.mocked(listHostSites).mockResolvedValue([site(over)])
  render(
    <MemoryRouter initialEntries={['/w/acme/settings/host-sites']}>
      <Routes><Route path="/w/:workspace/settings/host-sites" element={<HostSitesPage />} /></Routes>
    </MemoryRouter>,
  )
  await screen.findByText('example-site')
}

afterEach(cleanup)

describe('letting a site call Claude', () => {
  it('is a switch a superuser turns on', async () => {
    vi.mocked(updateHostSite).mockResolvedValue(site({ may_call_claude: true }))
    await open({})
    const toggle = screen.getByRole('switch', { name: 'Direct Claude calls' })
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(toggle)
    await waitFor(() => expect(updateHostSite).toHaveBeenCalledWith('acme', 7, { may_call_claude: true }))
  })

  it('is only stated to everyone else', async () => {
    await open({ may_call_claude: true, can_set_may_call_claude: false })
    expect(screen.queryByRole('switch', { name: 'Direct Claude calls' })).toBeNull()
    expect(screen.getByText("May call Claude on canopy's subscriptions")).toBeTruthy()
  })
})
