// @vitest-environment jsdom
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { listMyConnections, getInstalledApp } = vi.hoisted(() => ({ listMyConnections: vi.fn<typeof ConnectionsApi.listMyConnections>(), getInstalledApp: vi.fn<typeof WorkspaceAppsApi.getInstalledApp>() }))
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  listMyConnections,
}))
vi.mock(import('@/api/workspaceApps'), async (orig) => ({
  ...(await orig()),
  getInstalledApp,
}))

import { AllowAccessPage, appOf, appUses, DEFAULT_GRANT_MINUTES, GRANT_CHOICES, LONGEST_GRANT_MINUTES } from './AllowAccessPage'
import type * as ConnectionsApi from '@/api/connections'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'
import { partial } from '@/testing/partial'

const at = (url: string) => renderWithRouter(<AllowAccessPage />, { at: url, path: '/w/:workspace/connections/:provider/allow' })

/** What the form would send, as the server reads it. */
function sent(): Record<string, string> {
  const form = screen.getByTestId('allow-access').querySelector('form') as HTMLFormElement
  return Object.fromEntries(Array.from(new FormData(form).entries()).filter(([k]) => k !== 'length')) as Record<string, string>
}

beforeEach(() => {
  vi.clearAllMocks()
  listMyConnections.mockResolvedValue({
    providers: [{ name: 'salesforce', title: 'Salesforce', workspace: 'w', workspace_name: 'W', configured: true }],
    connections: [], temporary: [],
  })
})
afterEach(cleanup)

describe('AllowAccessPage', () => {
  it('speaks for the app that asked, for that app alone, with what it does with Salesforce', async () => {
    getInstalledApp.mockResolvedValue(partial({ name: 'Sales', connections: [{ provider: 'salesforce',
      reads: [{ method: 'GET', path: 'query' }],
      writes: [{ method: 'POST', path: 'sobjects/Lead' }, { method: 'POST', path: 'sobjects/Task' }, { method: 'POST', path: 'sobjects/EmailMessageRelation' }] }] }))
    at('/w/w/connections/salesforce/allow?for_app=w%2Fsales&return_to=%2Fw%2Fw%2Fapps%2Fsales%2Ftoday')
    expect(await screen.findByRole('heading', { name: 'Sales wants to use your Salesforce' })).toBeTruthy()
    expect(getInstalledApp).toHaveBeenCalledWith('w', 'sales', null, '')
    expect(screen.getByTestId('app-uses').textContent).toContain('See the Salesforce records you can see')
    expect(screen.getByTestId('app-uses').textContent).toContain('Create and update leads and tasks when you click to')
    const page = screen.getByTestId('allow-access').textContent ?? ''
    expect(page).toContain('Only Sales uses it.')
    expect(page).not.toContain('Other apps')
    expect(sent()).toMatchObject({ for_app: 'w/sales', return_to: '/w/w/apps/sales/today' })
  })

  it('without an app asking, is for the pages in no app, and sends no for_app', async () => {
    at('/w/w/connections/salesforce/allow?return_to=%2Fw%2Fw%2Fapps%2Fsales')
    expect(await screen.findByRole('heading', { name: 'Use your Salesforce here' })).toBeTruthy()
    expect(getInstalledApp).not.toHaveBeenCalled()
    expect(sent()).not.toHaveProperty('for_app')
  })

  it('for an agent’s own login, says where the agent’s connection is made and offers no form', async () => {
    listMyConnections.mockResolvedValue({ providers: [{ name: 'salesforce', title: 'Salesforce', workspace: 'w', workspace_name: 'W', configured: true }],
      connections: [], temporary: [], own_agent: { slug: 'eva', name: 'Eva', workspace: 'w' } })
    at('/w/w/connections/salesforce/allow?own_agent=eva&return_to=%2Fw%2Fw%2Fapps%2Fsales')
    const page = await screen.findByTestId('use-the-agents-connection')
    expect(page.querySelector('form')).toBeNull()
    expect(screen.getByRole('link', { name: /Eva.s accounts page/ }).getAttribute('href')).toBe('/w/w/agents/eva/settings/accounts')
    expect(screen.getByRole('link', { name: 'Go back' }).getAttribute('href')).toBe('/w/w/apps/sales')
  })

  it('a link naming an agent the server does not say I am still shows the ordinary page', async () => {
    at('/w/w/connections/salesforce/allow?own_agent=eva')
    expect(await screen.findByRole('heading', { name: 'Use your Salesforce here' })).toBeTruthy()
    expect(screen.queryByTestId('use-the-agents-connection')).toBeNull()
  })

  it('reads the asking app from for_app', () => {
    expect(appOf('dimagi/sales')).toEqual({ workspace: 'dimagi', key: 'sales' })
    expect(appOf('')).toBeNull()
    expect(appOf('sales')).toBeNull()
    expect(appUses([{ provider: 'google', reads: [{ path: 'gmail/messages' }] }], 'salesforce', 'Salesforce')).toEqual([])
  })

  it('offers 1 day, 7 days and 30 days, a week chosen, and posts the start', async () => {
    at('/w/w/connections/salesforce/allow?return_to=%2Fw%2Fw%2Fapps%2Fsales%2Fmotions')
    expect(await screen.findByRole('heading', { name: 'Use your Salesforce here' })).toBeTruthy()
    expect(GRANT_CHOICES.map((c) => c.label)).toEqual(['1 day', '7 days', '30 days'])
    expect(DEFAULT_GRANT_MINUTES).toBe(7 * 24 * 60)
    const form = screen.getByTestId('allow-access').querySelector('form') as HTMLFormElement
    expect(form.method).toBe('post')
    expect(form.getAttribute('action')).toBe('/auth/connections/salesforce/w/start/')
    expect(sent()).toMatchObject({ temporary: '1', for_screens: '1', minutes: String(7 * 24 * 60), return_to: '/w/w/apps/sales/motions' })
    expect(sent()).toHaveProperty('csrfmiddlewaretoken')
    fireEvent.click(screen.getByLabelText('1 day'))
    expect(sent().minutes).toBe(String(24 * 60))
    fireEvent.click(screen.getByLabelText('30 days'))
    expect(sent().minutes).toBe(String(LONGEST_GRANT_MINUTES))
    expect(screen.getByRole('button', { name: 'Continue to Salesforce' })).toBeTruthy()
  })

  it('never offers more than the server allows', () => {
    expect(Math.max(...GRANT_CHOICES.map((c) => c.minutes))).toBeLessThanOrEqual(LONGEST_GRANT_MINUTES)
  })

  it('says plainly that canopy holds the sign-in until the end, and how to end it sooner', async () => {
    at('/w/w/connections/salesforce/allow')
    const page = await screen.findByTestId('allow-access')
    expect(page.textContent).toContain('canopy holds your Salesforce sign-in and can use it')
    expect(page.textContent).toContain('canopy ends it at Salesforce and deletes it')
    expect(page.textContent).toContain('Settings → Connections')
  })

  it('never sends the browser anywhere but this site afterwards', async () => {
    at('/w/w/connections/salesforce/allow?return_to=https%3A%2F%2Fevil.example%2F')
    await screen.findByTestId('allow-access')
    expect(sent().return_to).toBe('/settings')
  })
})
