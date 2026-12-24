// @vitest-environment jsdom
/**
 * Settings → Connections, "Your apps on this computer": the sign-in path shown read-only (it is chosen in the
 * extension's side panel), Gmail's mode written through the page's one copy of the person's choices
 * (`connections/choices.ts`), and only apps with a page beside Gmail offered a mode.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getConnectionChoices: vi.fn<typeof ConnectionsApi.getConnectionChoices>(),
  setConnectionChoices: vi.fn<typeof ConnectionsApi.setConnectionChoices>(),
  listBrowserHome: vi.fn<typeof WorkspaceAppsApi.listBrowserHome>(),
}))
vi.mock(import('@/api/connections'), () => ({
  getConnectionChoices: api.getConnectionChoices, setConnectionChoices: api.setConnectionChoices,
}))
vi.mock(import('@/api/workspaceApps'), () => ({ listBrowserHome: api.listBrowserHome }))

import { AppsOnThisComputerPanel, gmailRows } from './AppsOnThisComputerPanel'
import type * as ConnectionsApi from '@/api/connections'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'

const SALES = { workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'sales', app_name: 'Sales', pages: [], tab_hosts: ['mail.google.com'], providers: [] }
const HIRING = { workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'hiring', app_name: 'Hiring', pages: [], tab_hosts: [], providers: [] }

beforeEach(() => {
  api.getConnectionChoices.mockResolvedValue({ signin_path: 'canopy_web', gmail_mode: {} })
  api.setConnectionChoices.mockImplementation(async (patch) => ({
    signin_path: patch.signin_path ?? 'canopy_web',
    gmail_mode: Object.fromEntries(Object.entries(patch.gmail_mode ?? {}).flatMap(([k, v]) => (v ? [[k, v]] : []))),
  }))
  api.listBrowserHome.mockResolvedValue([SALES, HIRING])
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('Your apps on this computer', () => {
  it('shows the sign-in path read-only and says to change it in the side panel', async () => {
    render(<AppsOnThisComputerPanel extensionStatus={<p>extension status</p>} />)
    const chosen = await screen.findByTestId('signin-path-chosen')
    expect(chosen.textContent).toContain('Through canopy-web')
    expect(chosen.textContent).toContain("Change this in the Dimagi Canopy extension's side panel.")
    expect(screen.queryByRole('radio', { name: /Through/ })).toBeNull()
  })

  it("offers Gmail's mode only for apps with a page beside Gmail, and saves it", async () => {
    render(<AppsOnThisComputerPanel />)
    const local = await screen.findByRole('radio', { name: 'Local' })
    expect(screen.queryByText(/Hiring/)).toBeNull()
    fireEvent.click(local)
    await waitFor(() => expect(api.setConnectionChoices).toHaveBeenCalledWith({ gmail_mode: { 'dimagi/sales': 'local' } }))
  })
})

describe('gmailRows', () => {
  it('keeps an app whose mode was chosen even when the list no longer shows it', () => {
    expect(gmailRows([SALES], { signin_path: 'canopy_web', gmail_mode: { 'other/app': 'local' } }).map((r) => r.ref))
      .toEqual(['dimagi/sales', 'other/app'])
  })
})
