// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const listMenuWorkspaceApps = vi.fn()
const addWorkspaceAppToMenu = vi.fn()
const removeWorkspaceAppFromMenu = vi.fn()
const setAppMenu = vi.fn()
vi.mock('@/api/localApps', () => ({ listMenuWorkspaceApps, addWorkspaceAppToMenu, removeWorkspaceAppFromMenu }))
vi.mock('@/components/AppLayout/appMenuStore', () => ({ setAppMenu }))

const { MenuAppsPanel } = await import('./MenuAppsPanel')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('MenuAppsPanel (Settings → Your menu)', () => {
  it('lists apps from every workspace, grouped, and adds one to the account menu', async () => {
    listMenuWorkspaceApps.mockResolvedValue([
      { workspace: 'dimagi', workspace_name: 'Dimagi', key: 'crm', name: 'CRM', in_menu: false },
      { workspace: 'marshellis', workspace_name: 'Marshellis', key: 'home', name: 'Home', in_menu: false },
    ])
    addWorkspaceAppToMenu.mockResolvedValue({ items: [] })
    render(<MenuAppsPanel />)
    const home = (await screen.findByLabelText('Home (Marshellis) in my menu')) as HTMLInputElement
    expect(screen.getByText('Dimagi')).toBeTruthy()
    fireEvent.click(home)
    await waitFor(() => expect(addWorkspaceAppToMenu).toHaveBeenCalledWith('marshellis', 'home'))
    expect(setAppMenu).toHaveBeenCalledWith({ items: [] })
    await waitFor(() => expect(home.checked).toBe(true))
  })

  it('takes an app out', async () => {
    listMenuWorkspaceApps.mockResolvedValue([{ workspace: 'marshellis', workspace_name: 'Marshellis', key: 'home', name: 'Home', in_menu: true }])
    removeWorkspaceAppFromMenu.mockResolvedValue({ items: [] })
    render(<MenuAppsPanel />)
    fireEvent.click(await screen.findByLabelText('Home (Marshellis) in my menu'))
    await waitFor(() => expect(removeWorkspaceAppFromMenu).toHaveBeenCalledWith('marshellis', 'home'))
  })
})
