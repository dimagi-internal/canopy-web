// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { WorkspaceOut } from '@/api/workspaces'

// The shell around an installed app's page: the whole width, and a top bar the page may let fold away
// (`workspaceApps/appChrome.ts`).

const listWorkspaces = vi.fn<() => Promise<WorkspaceOut[]>>()
vi.mock('@/api/workspaces', () => ({ listWorkspaces }))

const { AppLayout } = await import('./AppLayout')
const { AuthContext } = await import('@/auth/AuthProvider')
const { ThemeProvider } = await import('@/theme/ThemeProvider')
const { setAppChrome } = await import('@/workspaceApps/appChrome')

function renderAt(path: string) {
  listWorkspaces.mockResolvedValue([])
  return render(
    <MemoryRouter initialEntries={[path]}>
      <ThemeProvider>
        <AuthContext.Provider value={{ status: 'authenticated', user: {
          name: 'J', email: 'jj@dimagi.com', avatar_url: '', can_create_workspace: true,
          memory_enabled: false, memory_paused: false, passkeys_here: true, google_only: false,
        } }}>
          <AppLayout />
        </AuthContext.Provider>
      </ThemeProvider>
    </MemoryRouter>,
  )
}

afterEach(() => {
  act(() => setAppChrome(null))
  cleanup()
  vi.clearAllMocks()
})

describe("the shell around an app's page", () => {
  it('gives an app page the whole width, unpadded', () => {
    renderAt('/w/dimagi/apps/sales/today')
    const main = screen.getByRole('main')
    expect(main.className).toBe('w-full')
  })

  it('keeps the padded container everywhere else', () => {
    renderAt('/w/dimagi/apps')
    expect(screen.getByRole('main').className).toContain('max-w-7xl')
  })

  it('a page that does not opt in keeps a plain top bar', () => {
    renderAt('/w/dimagi/apps/sales/today')
    const bar = screen.getByTestId('canopy-top-bar')
    expect(bar.className).not.toContain('sticky')
  })

  it('on a collapsible page the bar sticks, slides away while scrolled down, and is gone when folded', () => {
    renderAt('/w/dimagi/apps/sales/today')
    act(() => setAppChrome({ collapsible: true, folded: false, away: false }))
    const bar = screen.getByTestId('canopy-top-bar')
    expect(bar.className).toContain('sticky')
    expect(bar.className).not.toContain('-translate-y-full')
    act(() => setAppChrome({ away: true }))
    expect(screen.getByTestId('canopy-top-bar').className).toContain('-translate-y-full')
    act(() => setAppChrome({ folded: true }))
    expect(screen.queryByTestId('canopy-top-bar')).toBeNull()
    act(() => setAppChrome({ folded: false, away: false }))
    expect(screen.getByTestId('canopy-top-bar')).toBeTruthy()
  })

  it('ignores a collapsible flag left over on any other page', () => {
    renderAt('/w/dimagi/tasks')
    act(() => setAppChrome({ collapsible: true, folded: true, away: true }))
    const bar = screen.getByTestId('canopy-top-bar')
    expect(bar.className).not.toContain('sticky')
  })
})
