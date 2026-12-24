// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { enabled } from '@/testing/interact'
import { renderWithRouter } from '@/testing/render'
import type { AccountMenuEntry } from '@/api/accountMenu'
import type * as AccountMenuApi from '@/api/accountMenu'

const listMenuAvailable = vi.fn<typeof AccountMenuApi.listMenuAvailable>()
const putInMenu = vi.fn<typeof AccountMenuApi.putInMenu>()
const takeOutOfMenu = vi.fn<typeof AccountMenuApi.takeOutOfMenu>()
const setAccountMenuOrder = vi.fn<typeof AccountMenuApi.setAccountMenuOrder>()
const getAccountMenu = vi.fn<typeof AccountMenuApi.getAccountMenu>()
const getEntryChildren = vi.fn<typeof AccountMenuApi.getEntryChildren>()
const setEntryChildren = vi.fn<typeof AccountMenuApi.setEntryChildren>()
vi.mock(import('@/api/accountMenu'), () => ({
  listMenuAvailable, putInMenu, takeOutOfMenu, setAccountMenuOrder, getAccountMenu, getEntryChildren, setEntryChildren,
}))

const { PersonalMenuPanel } = await import('./PersonalMenuPanel')
const { resetAccountMenuForTests } = await import('@/components/AppLayout/accountMenuStore')

afterEach(() => {
  cleanup()
  resetAccountMenuForTests()
  vi.clearAllMocks()
})

const kid = (id: string) => ({ id, label: id, path: `/${id}` })
const voice: AccountMenuEntry = {
  id: 'store:meeting-assistant:voice-session', label: 'Voice assistant', path: '/listen/voice',
  source: 'Meeting assistant', group: 'Canopy', children: [kid('hal'), kid('ace')], child_menu: null,
  choosable: true, chosen: false,
}
const home: AccountMenuEntry = {
  id: 'workspace:marshellis:home', label: 'Home', path: '/w/marshellis/apps/home', source: 'Home', group: 'Marshellis',
  children: [kid('week'), kid('guide')], child_menu: null, choosable: true, chosen: false,
}
const draw = () => renderWithRouter(<PersonalMenuPanel />)

describe('PersonalMenuPanel (Settings → Personal menu)', () => {
  it("offers canopy's apps beside workspace apps, grouped by where each comes from, and adds one", async () => {
    getAccountMenu.mockResolvedValue({ items: [home] })
    listMenuAvailable.mockResolvedValue([
      { id: voice.id, label: 'Voice assistant', source: 'Meeting assistant', group: 'Canopy', in_menu: false },
      { id: home.id, label: 'Home', source: 'Home', group: 'Marshellis', in_menu: true },
      { id: 'workspace:dimagi:sales', label: 'Sales', source: 'Sales', group: 'Dimagi', in_menu: false },
    ])
    putInMenu.mockResolvedValue({ items: [home, voice] })
    draw()
    const canopy = await screen.findByRole('group', { name: 'Canopy' })
    expect(screen.queryByRole('group', { name: 'Marshellis' })).toBeNull()          // Home is in already
    fireEvent.click(within(canopy).getByRole('button', { name: 'Add Voice assistant to your menu' }))
    await waitFor(() => expect(putInMenu).toHaveBeenCalledWith(voice.id))
    expect(await screen.findByText('Meeting assistant · Canopy · all 2 under it')).toBeTruthy()
  })

  it('gives every entry the same controls: choose what shows under it, order, removal', async () => {
    getAccountMenu.mockResolvedValue({ items: [voice, home] })
    listMenuAvailable.mockResolvedValue([])
    getEntryChildren.mockResolvedValue({ id: home.id, label: 'Home', children: home.children.map((c) => ({ ...c, shown: true })) })
    setAccountMenuOrder.mockResolvedValue({ items: [home, voice] })
    takeOutOfMenu.mockResolvedValue({ items: [voice] })
    draw()
    expect(await screen.findByText('Marshellis · all 2 under it')).toBeTruthy()
    expect(screen.getAllByRole('button', { name: 'Choose…' })).toHaveLength(2)        // the same for both
    fireEvent.click(screen.getAllByRole('button', { name: 'Choose…' })[1])
    expect(await screen.findByTestId('choose-children')).toBeTruthy()
    fireEvent.click(await enabled(screen.getByRole('button', { name: 'Move Home up' })))
    await waitFor(() => expect(setAccountMenuOrder).toHaveBeenCalledWith([home.id, voice.id]))
    fireEvent.click(await enabled(screen.getByRole('button', { name: 'Take Home out of your menu' })))
    await waitFor(() => expect(takeOutOfMenu).toHaveBeenCalledWith(home.id))
  })
})
