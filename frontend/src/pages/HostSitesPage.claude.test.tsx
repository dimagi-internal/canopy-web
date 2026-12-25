// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { discoverSite, listHostSites, updateHostSite } from '@/api/hostSites'
import { HostSitesPage } from './HostSitesPage'
import { askAgentMessage } from './hostSites/ConnectSiteForm'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'
import type * as HostSitesApi from '@/api/hostSites'

vi.mock(import('@/api/hostSites'), async (real) => ({
  ...(await real()),
  listHostSites: vi.fn<typeof HostSitesApi.listHostSites>(),
  updateHostSite: vi.fn<typeof HostSitesApi.updateHostSite>(),
  discoverSite: vi.fn<typeof HostSitesApi.discoverSite>(),
}))
vi.mock(import('@/api/agents'), async (real) => ({
  ...(await real()),
  listAgents: vi.fn<typeof AgentsApi.listAgents>(async () => partial({ items: [] })),
}))
const me = vi.hoisted(() => ({ role: 'owner' }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({ workspaces: [{ slug: 'acme', role: me.role }] }),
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

afterEach(() => {
  cleanup()
  me.role = 'owner'
})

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

describe('an admin, who cannot connect a site', () => {
  it('is told an agent can prepare it for an owner, with the message owners get', async () => {
    const writeText = vi.fn(async () => undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    me.role = 'admin'
    await open({})
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
    expect(screen.getByText(/An agent can prepare a connection for an owner to check and sign/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Copy a message to send your agent' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(askAgentMessage('acme')))
    expect(askAgentMessage('acme')).toContain('for an owner to sign')
    expect(askAgentMessage('acme')).toContain('discover_site')
    vi.unstubAllGlobals()
  })

  it('reads what a new site publishes, and the message then names its address and none of the site\'s own words', async () => {
    const writeText = vi.fn(async () => undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    vi.mocked(discoverSite).mockResolvedValue({
      url: 'https://new.example/canopy/site.json', tried: [], name: 'new-site', signed_by: 'published_keys',
      registered_keys_verify: null, current: null, changes: [],
      site: { jwks_url: 'https://new.example/canopy/jwks.json', origins: ['https://new.example'], issuer: '', mcp_resource: '' },
    })
    me.role = 'admin'
    await open({})
    fireEvent.change(screen.getByLabelText('Site address'), { target: { value: 'https://new.example' } })
    fireEvent.click(screen.getByRole('button', { name: 'Read the site' }))
    await screen.findByText('new-site')
    expect(screen.getByText('https://new.example/canopy/jwks.json')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Copy a message to send your agent' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(askAgentMessage('acme', 'https://new.example')))
    expect(askAgentMessage('acme', 'https://new.example')).toContain('the address https://new.example')
    vi.unstubAllGlobals()
  })

  it('compares a connected site with what it publishes, and cannot save it', async () => {
    vi.mocked(discoverSite).mockResolvedValue({
      url: 'https://site.example/canopy/site.json', tried: [], name: 'example-site', signed_by: 'registered_keys',
      registered_keys_verify: true, changes: ['mcp_resource'],
      current: { jwks_url: '', origins: ['https://site.example'], issuer: '', mcp_resource: '' },
      site: { jwks_url: '', origins: ['https://site.example'], issuer: '', mcp_resource: 'https://site.example/mcp/' },
    })
    me.role = 'admin'
    await open({})
    fireEvent.click(screen.getByRole('button', { name: "Read the site's own documents" }))
    await screen.findByText('https://site.example/mcp/')
    expect(discoverSite).toHaveBeenCalledWith('acme', { appId: 7 })
    expect(screen.getByText(/Ask a workspace owner/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Save these values' })).toBeNull()
  })
})

describe('an editor, who can only look', () => {
  it('is offered nothing to read or prepare', async () => {
    me.role = 'editor'
    await open({})
    expect(screen.queryByLabelText('Site address')).toBeNull()
    expect(screen.queryByRole('button', { name: /own documents/ })).toBeNull()
  })
})
