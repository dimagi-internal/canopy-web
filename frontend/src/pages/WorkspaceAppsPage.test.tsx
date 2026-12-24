// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { matchRoutes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const getStore = vi.fn<typeof LocalAppsApi.getLocalAppStore>()
const listMine = vi.fn<typeof LocalAppsApi.listMyLocalApps>()
const stop = vi.fn<typeof LocalAppsApi.stopLocalAppRun>()
vi.mock(import('@/api/localApps'), () => ({
  getLocalAppStore: (...a) => getStore(...a),
  listMyLocalApps: (...a) => listMine(...a),
  stopLocalAppRun: (...a) => stop(...a),
}))

const listInstalled = vi.fn<typeof WorkspaceAppsApi.listInstalledApps>()
const listStore = vi.fn<typeof WorkspaceAppsApi.listAppStore>()
vi.mock(import('@/api/workspaceApps'), () => ({
  listInstalledApps: (...a) => listInstalled(...a),
  listAppStore: (...a) => listStore(...a),
  appStoreScreenshotUrl: () => '/shot.png',
  installApp: vi.fn<typeof WorkspaceAppsApi.installApp>(),
  uninstallApp: vi.fn<typeof WorkspaceAppsApi.uninstallApp>(),
  updateInstalledApp: vi.fn<typeof WorkspaceAppsApi.updateInstalledApp>(),
}))

import { NOT_PAGES } from '@/guide/coverage'
import { shouldServeShell } from '@/pwa/navigation-fallback'
import { routeTable } from '@/router'
import WorkspaceAppsPage from './WorkspaceAppsPage'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as LocalAppsApi from '@/api/localApps'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'
import { partial } from '@/testing/partial'

const HIRING_STORE = { key: 'hiring', name: 'Hiring', description: 'An applicant tracker.', tagline: '', publisher: 'canopy', version: '2.2.0', cover: 'c.png' }
const HIRING = { key: 'hiring', name: 'Hiring', description: 'An applicant tracker.', template: 'hiring', template_version: '2.2.0', live_version: 3, enabled: true, public: false, has_public_pages: true, has_draft: false, upgrade_available: null }
const APP = { key: 'meeting-assistant', name: 'Meeting assistant', description: 'Live feedback.', version: '0.1.0', tagline: '', installed: false }
const RUN = { id: 'run-1', version: '0.1.0', started_at: '', finished_at: null, state: 'listening', counts: { sent: 4 }, stop_reason: '', stop_requested: false, running: true }
const INSTALL = {
  id: 3, key: 'meeting-assistant', name: 'Meeting assistant', workspace: 'dimagi', computer: { id: 'r1', name: 'Jon laptop' },
  settings: {}, settings_spec: {}, agents: [], version: '0.1.0', needs_acceptance: true, changes: [], digest: 'd', refusal: null, last_run: RUN,
}

function Where() {
  const { pathname, search } = useLocation()
  return <div data-testid="where">{pathname + search}</div>
}

function open(path = '/w/dimagi/apps') {
  return renderApp(<><WorkspaceAppsPage /><Where /></>, {
    at: path, path: '/w/:workspace/apps',
    workspaces: [makeWorkspace({ slug: 'dimagi', role: 'admin' })],
  })
}

beforeEach(() => {
  listInstalled.mockResolvedValue(partial([HIRING]))
  listStore.mockResolvedValue(partial([HIRING_STORE, { ...HIRING_STORE, key: 'other', name: 'Other' }]))
  getStore.mockResolvedValue({ apps: [APP] })
  listMine.mockResolvedValue([INSTALL])
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('the Apps page', () => {
  it('opens on Workspace apps, and asks for nothing personal until that tab is open', async () => {
    open()
    expect(screen.getByRole('tab', { name: 'Workspace apps' }).getAttribute('aria-selected')).toBe('true')
    await screen.findAllByTestId('app-store-card')
    expect(getStore).not.toHaveBeenCalled()
    expect(listMine).not.toHaveBeenCalled()
  })

  it('moves between tabs through the URL', async () => {
    open()
    fireEvent.click(screen.getByRole('tab', { name: 'Personal apps' }))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/dimagi/apps?tab=personal'))
    await screen.findByText('Live feedback.')
    fireEvent.click(screen.getByRole('tab', { name: 'Workspace apps' }))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/dimagi/apps'))
  })

  it('draws both tabs through the same lists', async () => {
    const parts = async () => ({
      headings: (await screen.findAllByRole('heading', { level: 2 })).map((h) => h.textContent),
      list: await screen.findByTestId('app-installed-list'),
      row: await screen.findAllByTestId('app-installed-row'),
      grid: await screen.findByTestId('app-store-grid'),
      card: await screen.findAllByTestId('app-store-card'),
    })
    open()
    const workspace = await parts()
    const shape = [workspace.list.className, workspace.row[0].className, workspace.grid.className, workspace.card[0].className]
    expect(workspace.headings).toEqual(['Installed', 'App store'])
    cleanup()
    open('/w/dimagi/apps?tab=personal')
    const personal = await parts()
    expect(personal.headings).toEqual(['Installed', 'App store'])
    expect([personal.list.className, personal.row[0].className, personal.grid.className, personal.card[0].className]).toEqual(shape)
  })

  it('names no place in either tab, and has no switch', async () => {
    const { container } = open('/w/dimagi/apps?tab=personal')
    await screen.findByTestId('app-installed-list')
    expect(container.textContent?.toLowerCase()).not.toContain('runs on your computer')
    expect(container.textContent?.toLowerCase()).not.toContain('experimental')
    expect(screen.queryByRole('switch')).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })
})

describe('Workspace apps', () => {
  it('keeps what an admin could do, with no Unreleased badge', async () => {
    const { container } = open()
    const row = (await screen.findAllByTestId('app-installed-row'))[0]
    expect(within(row).getByRole('link', { name: 'Hiring' }).getAttribute('href')).toBe('/w/dimagi/apps/hiring')
    // One version on the card; the template is behind Details.
    expect(row.textContent).toContain('version 3')
    expect(within(row).getByText('Details').closest('details')?.textContent).toContain('From template hiring 2.2.0')
    expect(within(row).getByLabelText('On')).toBeTruthy()
    expect(within(row).getByLabelText('Public pages')).toBeTruthy()
    expect(within(row).getByRole('button', { name: 'Remove' })).toBeTruthy()
    // Hiring is installed, so the store lists only the other one: an installed app
    // is in Installed above, not a second time here.
    const cards = await screen.findAllByTestId('app-store-card')
    expect(cards).toHaveLength(1)
    const [other] = cards
    expect(other.textContent).not.toContain('Hiring')
    expect(within(other).getAllByRole('link')[0].getAttribute('href')).toBe('/w/dimagi/apps/store?template=other')
    expect(other.querySelector('img')?.getAttribute('src')).toBe('/shot.png')
    expect(other.textContent).toContain('by canopy · 2.2.0')
    expect(other.textContent).toContain('Screenshots and details')
    expect(within(other).getByRole('button', { name: 'Install' })).toBeTruthy()
    expect(container.textContent).not.toContain('Unreleased')
  })
})

describe('Personal apps', () => {
  it('badges each app Unreleased, and sends Install to the app page, where the computer is chosen', async () => {
    open('/w/dimagi/apps?tab=personal')
    const card = (await screen.findAllByTestId('app-store-card'))[0]
    expect(within(card).getByText('Unreleased')).toBeTruthy()
    expect(within(card).getByRole('link', { name: 'Details' }).getAttribute('href')).toBe('/w/dimagi/apps/personal/meeting-assistant')
    expect(within(card).getByRole('link', { name: 'Install' }).getAttribute('href')).toBe('/w/dimagi/apps/personal/meeting-assistant#install')
  })

  it('leaves one already installed out of the store, since Installed lists it', async () => {
    getStore.mockResolvedValue({ apps: [{ ...APP, installed: true }] })
    open('/w/dimagi/apps?tab=personal')
    expect(await screen.findByText('Every app in the store is installed.')).toBeTruthy()
    expect(screen.queryByTestId('app-store-card')).toBeNull()
  })

  it("shows every copy, whichever workspace it lands in, with what's running, Stop and needs-acceptance", async () => {
    listMine.mockResolvedValue([INSTALL, { ...INSTALL, id: 5, workspace: 'elsewhere', needs_acceptance: false, last_run: null, computer: { id: 'r2', name: 'Other laptop' } }])
    stop.mockResolvedValue(RUN)
    open('/w/dimagi/apps?tab=personal')
    const [first, second] = await screen.findAllByTestId('app-installed-row')
    expect(first.textContent).toContain('Jon laptop · version 0.1.0')
    expect(first.textContent).toContain('Running: listening (sent 4)')
    expect(first.textContent).toContain('Unreleased')
    expect(within(first).getByRole('link', { name: 'needs your acceptance' }).getAttribute('href')).toBe('/w/dimagi/apps/personal/meeting-assistant')
    expect(second.textContent).toContain('Other laptop')
    expect(within(second).queryByRole('button', { name: 'Stop' })).toBeNull()
    fireEvent.click(within(first).getByRole('button', { name: 'Stop' }))
    await waitFor(() => expect(stop).toHaveBeenCalledWith('run-1'))
  })

  it('offers no Stop for a run that has ended', async () => {
    listMine.mockResolvedValue([{
      ...INSTALL, needs_acceptance: false,
      last_run: { ...RUN, running: false, finished_at: '2026-11-03T10:00:00Z', stop_reason: 'meeting_ended', counts: {} },
    }])
    open('/w/dimagi/apps?tab=personal')
    expect((await screen.findByTestId('app-installed-row')).textContent).toContain('Ended: meeting ended')
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()
  })
})

describe('reaching it', () => {
  const leaf = (path: string) => matchRoutes(routeTable, path)?.at(-1)?.route.path

  it('routes personal pages ahead of a web app, and keeps /app and the web apps as they were', () => {
    expect(leaf('/w/dimagi/apps/personal/meeting-assistant')).toBe('/w/:workspace/apps/personal/:key')
    expect(leaf('/w/dimagi/apps/personal/review/9')).toBe('/w/:workspace/apps/personal/review/:id')
    expect(leaf('/w/dimagi/apps/store')).toBe('/w/:workspace/apps/store')
    expect(leaf('/w/dimagi/apps/hiring')).toBe('/w/:workspace/apps/:appKey/:page?')
    expect(leaf('/w/dimagi/apps/hiring/customize')).toBe('/w/:workspace/apps/:appKey/customize')
    expect(leaf('/app')).toBe('/app')
  })

  it('has no second page at the root: /apps only redirects, and the service worker lets it through', () => {
    expect(leaf('/apps')).toBe('/apps')
    expect(NOT_PAGES['/apps']).toContain('redirect')
    expect(leaf('/apps/local/x')).toBe('*')
    for (const path of ['/apps', '/apps/', '/canopy/apps']) expect(shouldServeShell(path)).toBe(true)
    expect(shouldServeShell('/apps-elsewhere')).toBe(false)
    expect(shouldServeShell('/apps/local/x')).toBe(false)
  })
})
