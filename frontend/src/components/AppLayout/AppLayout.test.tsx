// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen } from '@testing-library/react'
import { makeMe } from '@/testing/factories'
import type { WorkspaceOut } from '@/api/workspaces'
import type * as WorkspacesApi from '@/api/workspaces'

// vi.mock is hoisted above these declarations by vitest's transform, but the
// factory isn't *called* until the mocked modules are actually imported —
// which happens on the dynamic imports below. Same pattern as
// SettingsPage.presence.test.tsx / RunnerAssignments.test.tsx.

const listWorkspaces = vi.fn<typeof WorkspacesApi.listWorkspaces>()
vi.mock(import('@/api/workspaces'), () => ({ listWorkspaces }))


const { AppLayout } = await import('./AppLayout')
const { ThemeProvider } = await import('@/theme/ThemeProvider')
const { renderApp } = await import('@/testing/render')

function renderAs(status: 'authenticated' | 'anonymous') {
  return renderApp(
    <ThemeProvider>
      <AppLayout />
    </ThemeProvider>,
    { at: '/', me: status === 'authenticated' ? makeMe({ name: 'Jonathan Jackson' }) : null },
  )
}

describe('AppLayout — WorkspaceSwitcher gating', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('hides "+ Workspace" from an anonymous visitor (public link routes reach this shell)', async () => {
    listWorkspaces.mockResolvedValue([])

    renderAs('anonymous')

    // Let listWorkspaces' promise settle.
    await Promise.resolve()
    await Promise.resolve()

    expect(screen.queryByText('+ Workspace')).toBeNull()
  })

  it('shows "+ Workspace" to an authenticated user', async () => {
    listWorkspaces.mockResolvedValue([])

    renderAs('authenticated')

    expect(await screen.findByText('+ Workspace')).toBeTruthy()
  })

  it('with exactly one workspace, the picker names it and holds CREATE', async () => {
    // A bare "+ Workspace" read as "you are in no workspace" to a one-workspace member.
    listWorkspaces.mockResolvedValue([
      { slug: 'marshellis', display_name: 'Marshellis' },
    ] as WorkspaceOut[])
    renderAs('authenticated')

    const picker = (await screen.findByLabelText('Workspace')) as HTMLSelectElement
    expect(Array.from(picker.options).map((o) => o.text)).toEqual(['Marshellis', '+ New workspace…'])
    expect(picker.value).toBe('marshellis')
    expect(screen.queryByText('+ Workspace')).toBeNull()
  })

  it('with several workspaces, CREATE is the picker\'s last option, not a second control', async () => {
    // The top bar on a phone had no room for both: "+ Workspace" broke onto two
    // lines between the picker and the avatar.
    listWorkspaces.mockResolvedValue([
      { slug: 'dimagi', display_name: 'Dimagi' },
      { slug: 'connect', display_name: 'Connect' },
    ] as WorkspaceOut[])

    renderAs('authenticated')

    const picker = (await screen.findByLabelText('Workspace')) as HTMLSelectElement
    const options = [...picker.options].map((o) => o.text)
    expect(options.at(-1)).toBe('+ New workspace…')
    expect(screen.queryByText('+ Workspace')).toBeNull()
  })

  it('nested workspaces show plain names — tree order, no branch glyph or indent', async () => {
    // A "↳ CommCare" marker would be noisy, and to someone who is only in the
    // division it points at an org they cannot open.
    listWorkspaces.mockResolvedValue([
      { slug: 'commcare', display_name: 'CommCare', parent: 'dimagi' },
      { slug: 'dimagi', display_name: 'Dimagi', parent: null },
    ] as WorkspaceOut[])

    renderAs('authenticated')

    const picker = (await screen.findByLabelText('Workspace')) as HTMLSelectElement
    const options = [...picker.options].map((o) => o.text)
    expect(options).toEqual(['Dimagi', 'CommCare', '+ New workspace…'])
  })
})
