// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { AccountMenuEntry } from '@/api/accountMenu'

const listMenuAvailable = vi.fn()
const putInMenu = vi.fn()
const takeOutOfMenu = vi.fn()
const setAccountMenuOrder = vi.fn()
const getAccountMenu = vi.fn()
const getMenuAgents = vi.fn()
const setMenuAgents = vi.fn()
vi.mock('@/api/accountMenu', () => ({
  listMenuAvailable, putInMenu, takeOutOfMenu, setAccountMenuOrder, getAccountMenu, getMenuAgents, setMenuAgents,
}))

const { PersonalMenuPanel } = await import('./PersonalMenuPanel')
const { resetAccountMenuForTests } = await import('@/components/AppLayout/accountMenuStore')

afterEach(() => {
  cleanup()
  resetAccountMenuForTests()
  vi.clearAllMocks()
})

const base: AccountMenuEntry = {
  id: '', kind: 'local', label: '', path: '/', source: '', workspace: '', workspace_name: '', pick: '', agents: [],
  chosen: false, links: [], pages: [], page_menu: null, local_app: '', local_item: '', app_key: '', settings_path: '',
}
const voice: AccountMenuEntry = {
  ...base, id: 'local:meeting-assistant:voice-session', label: 'Voice assistant', source: 'Meeting assistant',
  pick: 'agent', agents: [{ slug: 'hal', name: 'Hal', workspace: 'dimagi' }], local_app: 'meeting-assistant',
  local_item: 'voice-session', settings_path: '/w/dimagi/apps/personal/meeting-assistant',
}
const home: AccountMenuEntry = {
  ...base, id: 'workspace:marshellis:home', kind: 'workspace', label: 'Home', source: 'Home', workspace: 'marshellis',
  workspace_name: 'Marshellis', app_key: 'home', pages: [{ slug: 'a', title: 'A', path: '/a' }, { slug: 'b', title: 'B', path: '/b' }],
}
const draw = () => render(<MemoryRouter><PersonalMenuPanel /></MemoryRouter>)

describe('PersonalMenuPanel (Settings → Personal menu)', () => {
  it("offers a local app's item beside workspace apps, grouped by where each comes from, and adds one", async () => {
    getAccountMenu.mockResolvedValue({ items: [home] })
    listMenuAvailable.mockResolvedValue([
      { id: voice.id, kind: 'local', label: 'Voice assistant', source: 'Meeting assistant', group: 'On your computers', in_menu: false },
      { id: home.id, kind: 'workspace', label: 'Home', source: 'Home', group: 'Marshellis', in_menu: true },
      { id: 'workspace:dimagi:sales', kind: 'workspace', label: 'Sales', source: 'Sales', group: 'Dimagi', in_menu: false },
    ])
    putInMenu.mockResolvedValue({ items: [home, voice] })
    draw()
    const computers = await screen.findByRole('group', { name: 'On your computers' })
    expect(screen.queryByRole('group', { name: 'Marshellis' })).toBeNull()          // Home is in already
    fireEvent.click(within(computers).getByRole('button', { name: 'Add Voice assistant to your menu' }))
    await waitFor(() => expect(putInMenu).toHaveBeenCalledWith(voice.id))
    expect(await screen.findByText('Meeting assistant · every agent you can use')).toBeTruthy()
  })

  it('keeps each entry’s settings beside it: agents for Voice assistant, its app’s own page, order, removal', async () => {
    getAccountMenu.mockResolvedValue({ items: [voice, home] })
    listMenuAvailable.mockResolvedValue([])
    getMenuAgents.mockResolvedValue([{ slug: 'hal', name: 'Hal', workspace: 'dimagi' }])
    setAccountMenuOrder.mockResolvedValue({ items: [home, voice] })
    takeOutOfMenu.mockResolvedValue({ items: [voice] })
    draw()
    expect(await screen.findByText('Marshellis · 2 pages')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'App settings' }).getAttribute('href')).toBe(voice.settings_path)
    fireEvent.click(screen.getByRole('button', { name: 'Agents' }))
    expect(await screen.findByTestId('choose-agents')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Move Home up' }))
    await waitFor(() => expect(setAccountMenuOrder).toHaveBeenCalledWith([home.id, voice.id]))
    fireEvent.click(screen.getByRole('button', { name: 'Take Home out of your menu' }))
    await waitFor(() => expect(takeOutOfMenu).toHaveBeenCalledWith(home.id))
  })
})
