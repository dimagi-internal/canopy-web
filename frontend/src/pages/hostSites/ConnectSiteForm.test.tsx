// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HostSite } from '@/api/hostSites'
import type * as HostSitesApi from '@/api/hostSites'
import type { AgentOut } from '@/api/agents'

const registerHostSite = vi.fn<typeof HostSitesApi.registerHostSite>()
const discoverSite = vi.fn<typeof HostSitesApi.discoverSite>()
vi.mock(import('@/api/hostSites'), async (real) => ({
  ...(await real()),
  registerHostSite: (...args) => registerHostSite(...args),
  discoverSite: (...args) => discoverSite(...args),
}))

const { ConnectSiteForm, askAgentMessage } = await import('./ConnectSiteForm')
const { SITE_FIELDS } = await import('./fields')

const AGENTS = [{ slug: 'echo', name: 'Echo' }, { slug: 'hal', name: 'Hal' }] as AgentOut[]
const KEYS = 'https://site.example/jwks.json'
const field = (name: keyof typeof SITE_FIELDS) => screen.getByLabelText<HTMLInputElement>(SITE_FIELDS[name])
const type = (name: keyof typeof SITE_FIELDS, value: string) => fireEvent.change(field(name), { target: { value } })
const tick = (name: RegExp) => fireEvent.click(screen.getByRole('checkbox', { name }))
const connect = () => fireEvent.click(screen.getByRole('button', { name: 'Connect' }))

beforeEach(() => {
  registerHostSite.mockResolvedValue({ id: 9, name: 'reports' } as HostSite)
  render(<MemoryRouter><ConnectSiteForm slug="acme" agents={AGENTS} onConnected={async () => {}} /></MemoryRouter>)
})
afterEach(() => {
  cleanup()
  vi.resetAllMocks()
})

describe('connecting a site', () => {
  it('asks a site that only reports for its name and keys, and nothing else', async () => {
    expect(screen.queryByLabelText(SITE_FIELDS.origins)).toBeNull()
    expect(screen.queryByLabelText(SITE_FIELDS.host_issuer)).toBeNull()
    type('name', 'reports')
    type('jwks_url', KEYS)
    connect()
    await screen.findByText(/Connected reports/)
    expect(registerHostSite).toHaveBeenCalledWith('acme', {
      name: 'reports', jwks_url: KEYS, public_keys: [], origins: [], agents: [], show_on_canopy_pages: false,
      host_issuer: '', host_mcp_resource: '',
    })
  })

  it('leaves nothing behind for the next site, its keys above all', async () => {
    type('name', 'reports')
    type('jwks_url', KEYS)
    connect()
    await screen.findByText(/Connected reports/)
    expect(field('name').value).toBe('')
    expect(field('jwks_url').value).toBe('')
    expect(field('public_keys').value).toBe('')
  })

  it('has every field by its one name, in order, once every purpose is ticked', () => {
    tick(/Show agents on the site/)
    tick(/use the site's tools as the visitor/)
    const page = document.body.textContent
    const places = Object.entries(SITE_FIELDS)
      .filter(([key]) => !['default_agent', 'reply_webhook_url', 'reply_mode'].includes(key)) // on the card
      .map(([key, label]) => {
        const at = [...document.querySelectorAll('label, [role="group"] > p')].findIndex((e) => e.textContent.startsWith(label))
        expect(at, `${key}: ${label} in ${page}`).toBeGreaterThanOrEqual(0)
        return at
      })
    expect(places).toEqual([...places].sort((a, b) => a - b))
  })

  it('says beside the field what is missing, goes there, and asks canopy nothing', async () => {
    tick(/Show agents on the site/)
    connect()
    expect(await screen.findByText('Give the site a name.')).toBeTruthy()
    expect(screen.getByText(/Give this, or paste a Public key/)).toBeTruthy()
    expect(screen.getByText(/Add at least one address/)).toBeTruthy()
    await waitFor(() => expect(document.activeElement).toBe(field('name')))
    type('public_keys', '-----BEGIN PUBLIC KEY-----')
    expect(screen.queryByText(/Give this, or paste a Public key/)).toBeNull()
    expect(registerHostSite).not.toHaveBeenCalled()
  })

  it("puts canopy's refusal beside the field it is about, and keeps what was typed", async () => {
    registerHostSite.mockRejectedValue(new Error('bad_jwks_url: the Signing keys URL must be https'))
    type('name', 'reports')
    type('jwks_url', 'http://site.example/jwks.json')
    connect()
    const said = await screen.findByText('the Signing keys URL must be https')
    expect(field('jwks_url').getAttribute('aria-describedby')).toBe(said.id)
    expect(field('jwks_url').value).toBe('http://site.example/jwks.json')
  })

  it('sends nothing for a purpose that was unticked again', async () => {
    type('name', 'reports')
    type('jwks_url', KEYS)
    tick(/Show agents on the site/)
    type('origins', 'https://site.example')
    fireEvent.click(screen.getByRole('button', { name: 'Echo' }))
    tick(/Show agents on the site/)
    connect()
    await screen.findByText(/Connected reports/)
    expect(registerHostSite.mock.calls[0][1]).toMatchObject({ origins: [], agents: [] })
  })

  it('ticks what the site says it does, and Enter in the address reads the site without connecting it', async () => {
    discoverSite.mockResolvedValue({
      url: 'https://site.example/.well-known/canopy-site.json', tried: [], name: 'portal', signed_by: 'published_keys',
      registered_keys_verify: null, changes: [],
      site: { jwks_url: KEYS, origins: ['https://site.example'], issuer: 'https://site.example', mcp_resource: 'https://site.example/mcp/' },
    })
    const address = screen.getByLabelText('Site address')
    fireEvent.change(address, { target: { value: 'https://site.example' } })
    fireEvent.keyDown(address, { key: 'Enter' })
    await waitFor(() => expect(field('origins').value).toBe('https://site.example'))
    expect(field('name').value).toBe('portal')
    expect(field('jwks_url').value).toBe(KEYS)
    expect(field('host_mcp_resource').value).toBe('https://site.example/mcp/')
    expect(registerHostSite).not.toHaveBeenCalled()
  })

  it('offers the message that has an agent prepare it for signing', () => {
    expect(screen.getByRole('button', { name: 'Copy a message to send your agent' })).toBeTruthy()
    expect(askAgentMessage('acme')).toMatch(/"acme".*workspace\.host_site\.connect.*Name and Signing keys URL/)
  })
})
