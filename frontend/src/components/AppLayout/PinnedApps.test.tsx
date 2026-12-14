// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const listMenuApps = vi.fn()
vi.mock('@/api/workspaceApps', () => ({ listMenuApps }))

const { PinnedApps } = await import('./AppLayout')
const { resetMenuAppsForTests } = await import('./menuAppsStore')

afterEach(() => {
  cleanup()
  resetMenuAppsForTests()
  vi.clearAllMocks()
})

const home = { workspace: 'marshellis', workspace_name: 'Marshellis', app_key: 'home', app_name: 'Home' }

describe('PinnedApps (the account menu)', () => {
  it('links each app the person added straight to it', async () => {
    listMenuApps.mockResolvedValue([home])
    render(<MemoryRouter><PinnedApps onNavigate={() => {}} /></MemoryRouter>)
    const link = await screen.findByRole('link', { name: 'Home' })
    expect(link.getAttribute('href')).toBe('/w/marshellis/apps/home')
  })

  it('names the workspace when the apps span more than one, and shows nothing when there are none', async () => {
    listMenuApps.mockResolvedValue([home, { workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'crm', app_name: 'CRM' }])
    render(<MemoryRouter><PinnedApps onNavigate={() => {}} /></MemoryRouter>)
    expect((await screen.findByRole('link', { name: /CRM/ })).textContent).toContain('Dimagi')
    cleanup()
    resetMenuAppsForTests()
    listMenuApps.mockResolvedValue([])
    render(<MemoryRouter><PinnedApps onNavigate={() => {}} /></MemoryRouter>)
    await Promise.resolve()
    expect(screen.queryByTestId('pinned-apps')).toBeNull()
  })
})
