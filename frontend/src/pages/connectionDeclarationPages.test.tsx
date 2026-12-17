// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { openMenu } from '@/testing/interact'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const m = vi.hoisted(() => ({ getDynamicView: vi.fn(), getInstalledApp: vi.fn() }))
vi.mock('@/api/dynamicViews', async (orig) => ({ ...(await orig<typeof import('@/api/dynamicViews')>()), getDynamicView: m.getDynamicView }))
vi.mock('@/api/workspaceApps', async (orig) => ({ ...(await orig<typeof import('@/api/workspaceApps')>()), getInstalledApp: m.getInstalledApp }))
vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => ({ user: { email: 'jj@dimagi.com' } }) }))
vi.mock('@/workspace/WorkspaceProvider', () => ({ useWorkspaceList: () => [], useWorkspaceRole: () => 'member' }))
vi.mock('@/lib/scopedLinks', () => ({ useScopedPath: () => (p: string) => p, scopedPath: (_: string, p: string) => p }))
vi.mock('@/dynamicViews/DynamicViewFrame', () => ({ DynamicViewFrame: () => <div data-testid="frame" /> }))
vi.mock('@/workspaceApps/AppFrame', () => ({ AppFrame: () => <div data-testid="frame" /> }))
vi.mock('@/workspaceApps/SetupList', () => ({ SetupList: () => null }))
vi.mock('./DynamicViewsPage', () => ({ useCanEditViews: () => false }))

import DynamicViewPage from './DynamicViewPage'
import WorkspaceAppPage from './WorkspaceAppPage'
import { hasInlineLauncher, setAssistant } from '@/widget/assistant'
import { foldedKey } from '@/workspaceApps/appChrome'

const CONNECTIONS = [{ provider: 'salesforce', as: 'viewer', reads: [{ method: 'GET', path: 'query' }], writes: [{ method: 'PATCH', path: 'sobjects/Lead/*' }] }]

afterEach(cleanup)
beforeEach(() => vi.clearAllMocks())

describe('a dynamic view page', () => {
  it('says what the screen can do in Salesforce', async () => {
    m.getDynamicView.mockResolvedValue({ id: 1, title: 'Leads', code: '', sources: [], agent_tasks: [], connections: CONNECTIONS, version: 1, workspace: 'w' })
    render(<MemoryRouter initialEntries={['/w/views/1']}><Routes><Route path="/:workspace/views/:id" element={<DynamicViewPage />} /></Routes></MemoryRouter>)
    expect(await screen.findByText(/This screen can use your Salesforce:/)).toBeTruthy()
    expect(screen.getByText(/Change Leads/)).toBeTruthy()
  })
})

describe('an app page', () => {
  const app = (over: Record<string, unknown> = {}) => ({
    key: 'crm', name: 'CRM', enabled: true, my_roles: ['member'], may_maintain: false, connections: CONNECTIONS, data_model: {}, settings: {},
    pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true }, { slug: 'visit', title: 'Visit', audience: 'public', nav: true }], ...over,
  })
  const open = (url: string) => render(
    <MemoryRouter initialEntries={[url]}><Routes>
      <Route path="/:workspace/apps/:appKey" element={<WorkspaceAppPage />} />
    </Routes></MemoryRouter>,
  )

  it("says it on a member's page, from an info button in the header", async () => {
    m.getInstalledApp.mockResolvedValue(app())
    open('/w/apps/crm')
    const info = await screen.findByTestId('app-connections-info')
    await openMenu(info)
    expect(await screen.findByText(/This screen can use your Salesforce:/)).toBeTruthy()
  })

  it("does not say it on a draft's test copy, which never calls", async () => {
    m.getInstalledApp.mockResolvedValue(app({ draft: { number: 2 } }))
    open('/w/apps/crm?draft=2')
    await screen.findByTestId('frame')
    expect(screen.queryByText(/This screen can use/)).toBeNull()
    expect(screen.queryByTestId('app-connections-info')).toBeNull()
  })

  it('a full-bleed page is the frame alone, over the whole viewport', async () => {
    m.getInstalledApp.mockResolvedValue(app({ pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true, layout: 'full' }] }))
    open('/w/apps/crm')
    const box = await screen.findByTestId('app-full-bleed')
    expect(box.className).toContain('fixed inset-0')
    expect(within(box).getByTestId('frame')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'CRM' })).toBeNull()
  })

  it("a draft's test copy of a full-bleed page keeps its header and banner", async () => {
    m.getInstalledApp.mockResolvedValue(app({ draft: { number: 2 }, pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true, layout: 'full' }] }))
    open('/w/apps/crm?draft=2')
    await screen.findByTestId('frame')
    expect(screen.queryByTestId('app-full-bleed')).toBeNull()
    expect(screen.getByText('TEST COPY')).toBeTruthy()
  })

  it('a collapsible page offers the toggle and remembers it for the app', async () => {
    const store = new Map<string, string>()
    vi.stubGlobal('localStorage', { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => { store.set(k, v) }, removeItem: (k: string) => { store.delete(k) } })
    m.getInstalledApp.mockResolvedValue(app({ pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true, chrome: 'collapsible' }] }))
    open('/w/apps/crm')
    const toggle = await screen.findByRole('button', { name: "Hide canopy's top bar" })
    expect(screen.getByTestId('app-header').className).toContain('sticky')
    fireEvent.click(toggle)
    expect(window.localStorage.getItem(foldedKey('w', 'crm'))).toBe('1')
    expect(screen.getByRole('button', { name: "Show canopy's top bar" })).toBeTruthy()
    vi.unstubAllGlobals()
  })

  it("a page that does not opt in, or a draft's test copy of one that does, has no toggle", async () => {
    m.getInstalledApp.mockResolvedValue(app())
    open('/w/apps/crm')
    await screen.findByTestId('frame')
    expect(screen.queryByTestId('app-chrome-toggle')).toBeNull()
    cleanup()
    m.getInstalledApp.mockResolvedValue(app({ draft: { number: 2 }, pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true, chrome: 'collapsible' }] }))
    open('/w/apps/crm?draft=2')
    await screen.findByTestId('frame')
    expect(screen.queryByTestId('app-chrome-toggle')).toBeNull()
  })

  it('offers Canopy AI beside its tabs on a phone, and hides the floating bubble there', async () => {
    m.getInstalledApp.mockResolvedValue(app())
    const view = open('/w/apps/crm')
    await screen.findByTestId('frame')
    expect(hasInlineLauncher()).toBe(true)
    act(() => setAssistant({ toggle: vi.fn() }))
    const slot = screen.getByTestId('app-canopy-ai')
    expect(slot.className).toContain('sm:hidden')
    expect(await within(slot).findByRole('button', { name: 'Canopy AI' })).toBeTruthy()
    act(() => setAssistant(null))
    view.unmount()
    expect(hasInlineLauncher()).toBe(false)
  })
})

