// @vitest-environment jsdom
/**
 * The signed-in side panel: the tab's page when one matches, the list of apps when none does or when
 * asked for, and the rule that keeps it safe: a page opened from the list never gets `canopy.browser`,
 * even the very page that would get it from a matching tab.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { BrowserApp, BrowserHomeApp, InstalledApp } from '@/api/workspaceApps'
import { ExtensionLink, type Context } from './extensionBridge'

const api = vi.hoisted(() => ({
  listBrowserApps: vi.fn<typeof WorkspaceAppsApi.listBrowserApps>(),
  listBrowserHome: vi.fn<typeof WorkspaceAppsApi.listBrowserHome>(),
  getInstalledApp: vi.fn<typeof WorkspaceAppsApi.getInstalledApp>(),
}))
vi.mock(import('@/api/workspaceApps'), () => api)
const choicesApi = vi.hoisted(() => ({
  getConnectionChoices: vi.fn<typeof ConnectionsApi.getConnectionChoices>(async () => ({ signin_path: 'canopy_web', gmail_mode: { 'dimagi/sales': 'local' } })),
  setConnectionChoices: vi.fn<typeof ConnectionsApi.setConnectionChoices>(),
}))
vi.mock(import('@/api/connections'), () => choicesApi)
// The frame itself is the sandbox; here only what the panel hands it matters.
vi.mock('@/workspaceApps/AppFrame', () => ({
  AppFrame: ({ page, browser }: { page: { slug: string }; browser?: unknown }) => (
    <div data-testid="frame" data-page={page.slug} data-browser={browser ? 'yes' : 'no'} />
  ),
}))

import { SignedInPanel, siteHost } from './ExtPanelPage'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'
import type * as ConnectionsApi from '@/api/connections'
import { partial } from '@/testing/partial'

const EXT = 'chrome-extension://lkbpnpoflndilnhefmhjpmdibdcopcfo'
const GMAIL = 'https://mail.google.com/mail/u/0/#inbox/a'
const GMAIL_B = 'https://mail.google.com/mail/u/0/#inbox/b'
const OTHER = 'https://example.com/page'

const GMAIL_PANEL: BrowserApp = {
  workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'sales', app_name: 'Sales', page_slug: 'gmail-panel',
  page_title: 'Gmail panel', adapter: 'gmail', capabilities: ['read_open_email'], acts: [], events: ['email_opened'],
  matches: ['https://mail.google.com/*'],
}
const HOME: BrowserHomeApp[] = [{
  workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'sales', app_name: 'Sales',
  pages: [{ slug: 'today', title: 'Today' }, { slug: 'gmail-panel', title: 'Gmail panel' }], tab_hosts: ['mail.google.com'], providers: [],
}]
const page = (slug: string, title: string) => ({ slug, title, audience: 'member', role: 'member', kind: 'bundle' })
const INSTALLED = partial<InstalledApp>({
  key: 'sales', name: 'Sales', my_roles: ['member'], data_model: {}, settings: {}, connections: [],
  pages: [page('today', 'Today'), page('settings', 'Settings'), page('gmail-panel', 'Gmail panel')],
})

const ctx = (url: string | null): Context => ({ tab: url ? { id: 7, url, title: 't' } : null, adapters: [{ name: 'gmail', ready: true }] })

function panel(url: string | null) {
  const link = new ExtensionLink([EXT], { parent: {}, ancestor: EXT, post: () => {} }, { context: () => {}, event: () => {} })
  const listeners = { current: new Set<(event: string, data: unknown, tabId: number, adapter: string) => void>() }
  const me = { email: 'a@dimagi.com', name: 'A' } as never
  const el = (u: string | null) => <SignedInPanel link={link} context={ctx(u)} listeners={listeners} me={me} />
  const r = render(el(url))
  return { link, tab: (u: string | null) => r.rerender(el(u)) }
}

const frame = () => screen.findByTestId('frame')

beforeEach(() => {
  api.listBrowserApps.mockImplementation(async (url: string) => (url.startsWith('https://mail.google.com/') ? [GMAIL_PANEL] : []))
  api.listBrowserHome.mockResolvedValue(HOME)
  api.getInstalledApp.mockResolvedValue(INSTALLED)
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('the side panel when nothing matches the tab', () => {
  it('shows the list of apps, not a dead end, and opens a home page with no tab access', async () => {
    panel(OTHER)
    expect((await screen.findByTestId('no-match')).textContent).toContain('example.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Open Sales: Today' }))
    const f = await frame()
    expect(f.dataset.page).toBe('today')
    expect(f.dataset.browser).toBe('no')
  })

  it('shows the list on a tab with no URL (a new tab)', async () => {
    panel(null)
    expect(await screen.findByRole('button', { name: 'Open Sales: Today' })).toBeTruthy()
    expect(screen.getByTestId('no-match').textContent).toContain('Pick an app')
  })
})

describe('the side panel on a matching tab', () => {
  it('draws the tab\'s page with canopy.browser, and its bar gets to the list and back', async () => {
    panel(GMAIL)
    expect((await frame()).dataset.browser).toBe('yes')
    fireEvent.click(screen.getByRole('button', { name: 'Your apps' }))
    expect(await screen.findByRole('button', { name: 'Open Sales: Today' })).toBeTruthy()
    expect(screen.queryByTestId('no-match')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Back to Sales' }))
    const f = await frame()
    expect([f.dataset.page, f.dataset.browser]).toEqual(['gmail-panel', 'yes'])
  })

  it('never gives a page opened from the list the tab, even the page the tab matches', async () => {
    panel(GMAIL)
    await frame()
    fireEvent.click(screen.getByRole('button', { name: 'Your apps' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Gmail panel' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Back to Sales' })).toBeNull())
    const f = await frame()
    expect([f.dataset.page, f.dataset.browser]).toEqual(['gmail-panel', 'no'])
  })

  it('keeps a page opened from the list across tabs with the same matches, and goes back to the tab on new ones', async () => {
    const p = panel(OTHER)
    fireEvent.click(await screen.findByRole('button', { name: 'Open Sales: Today' }))
    expect((await frame()).dataset.page).toBe('today')
    // Another site that matches nothing: the person stays where they went.
    await act(async () => p.tab('https://example.org/'))
    expect((await frame()).dataset.page).toBe('today')
    // Gmail brings a page for the tab: the panel follows the tab.
    await act(async () => p.tab(GMAIL))
    await waitFor(async () => expect((await frame()).dataset.page).toBe('gmail-panel'))
    expect((await frame()).dataset.browser).toBe('yes')
    // Asked for the list on Gmail, it stays there while the person moves between emails.
    fireEvent.click(screen.getByRole('button', { name: 'Your apps' }))
    await screen.findByRole('button', { name: 'Back to Sales' })
    await act(async () => p.tab(GMAIL_B))
    expect(screen.getByRole('button', { name: 'Back to Sales' })).toBeTruthy()
  })
})

describe("the panel's Sign-ins", () => {
  it('ends the list of apps with the sign-in choice, and saves the way the person picks', async () => {
    choicesApi.setConnectionChoices.mockImplementation(async (patch) =>
      ({ signin_path: patch.signin_path ?? 'canopy_web', gmail_mode: { 'dimagi/sales': 'local' } }))
    panel(OTHER)
    const section = await screen.findByTestId('panel-signin-choice')
    expect(section.textContent).toContain('How your apps reach Google and Salesforce')
    fireEvent.click(screen.getByRole('radio', { name: /Through the Dimagi Canopy extension/ }))
    await waitFor(() => expect(choicesApi.setConnectionChoices).toHaveBeenCalledWith({ signin_path: 'extension' }))
  })
})

describe('siteHost', () => {
  it('names a site and nothing else', () => {
    expect(siteHost('https://example.com/x')).toBe('example.com')
    expect(siteHost('chrome://newtab/')).toBeNull()
    expect(siteHost(null)).toBeNull()
    expect(siteHost('not a url')).toBeNull()
  })
})

describe("the panel's Gmail mode", () => {
  it('says the mode chosen in Settings, and only links there: the panel never switches it', async () => {
    const { link } = panel(GMAIL)
    const open = vi.spyOn(link, 'open').mockImplementation(() => {})
    const label = await screen.findByTestId('mode-label')
    await waitFor(() => expect(label.textContent).toContain('Gmail: Local'))
    expect(screen.queryByRole('radio')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Change' }))
    expect(open.mock.calls[0][0]).toMatch(/\/settings\/connections#apps-on-this-computer$/)
    expect(choicesApi.setConnectionChoices).not.toHaveBeenCalled()
  })
})
