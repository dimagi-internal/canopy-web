// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { AccountMenuEntry } from '@/api/accountMenu'

const listAddableApps = vi.fn()
const addAppToMenu = vi.fn()
const removeAppFromMenu = vi.fn()
const setAccountMenuOrder = vi.fn()
const getAccountMenu = vi.fn()
vi.mock('@/api/accountMenu', () => ({ listAddableApps, addAppToMenu, removeAppFromMenu, setAccountMenuOrder, getAccountMenu }))

const { MenuAppsPanel } = await import('./MenuAppsPanel')
const { resetAccountMenuForTests, setAccountMenu } = await import('@/components/AppLayout/accountMenuStore')

afterEach(() => {
  cleanup()
  resetAccountMenuForTests()
  vi.clearAllMocks()
})

const entry = (id: string, label: string, workspace_name = ''): AccountMenuEntry => ({
  id, kind: workspace_name ? 'workspace' : 'local', label, path: '/', source: label, workspace: '', workspace_name,
  pick: '', agents: [], chosen: false, links: [], pages: [], page_menu: null, local_app: '', local_item: '', app_key: '',
})
const voice = entry('local:meeting-assistant:voice', 'Voice assistant')
const home = entry('workspace:marshellis:home', 'Home', 'Marshellis')

describe('MenuAppsPanel (Settings → Your menu)', () => {
  it('lists apps from every workspace, grouped, and adds one to the menu', async () => {
    getAccountMenu.mockResolvedValue({ items: [] })
    listAddableApps.mockResolvedValue([
      { workspace: 'dimagi', workspace_name: 'Dimagi', key: 'crm', name: 'CRM', in_menu: false },
      { workspace: 'marshellis', workspace_name: 'Marshellis', key: 'home', name: 'Home', in_menu: false },
    ])
    addAppToMenu.mockResolvedValue({ items: [home] })
    render(<MenuAppsPanel />)
    const box = (await screen.findByLabelText('Home (Marshellis) in my menu')) as HTMLInputElement
    expect(screen.getByText('Dimagi')).toBeTruthy()
    fireEvent.click(box)
    await waitFor(() => expect(addAppToMenu).toHaveBeenCalledWith('marshellis', 'home'))
    await waitFor(() => expect(box.checked).toBe(true))
    expect(screen.getByRole('list', { name: 'Your menu, in order' }).textContent).toContain('Home')
  })

  it('arranges every entry, whichever app added it', async () => {
    listAddableApps.mockResolvedValue([])
    setAccountMenu({ items: [voice, home] })
    setAccountMenuOrder.mockResolvedValue({ items: [home, voice] })
    render(<MenuAppsPanel />)
    expect((screen.getByRole('button', { name: 'Move Voice assistant up' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Move Home up' }))
    await waitFor(() => expect(setAccountMenuOrder).toHaveBeenCalledWith([home.id, voice.id]))
    await waitFor(() => expect(screen.getAllByRole('listitem')[0].textContent).toContain('Home'))
  })
})
