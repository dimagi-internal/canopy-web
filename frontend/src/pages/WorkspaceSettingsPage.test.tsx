// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, describe, expect, it } from 'vitest'
import type { WorkspaceOut } from '@/api/workspaces'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'

const role: { current: string; kind: WorkspaceOut['kind'] } = { current: 'owner', kind: 'workspace' }

const { SETTINGS_SECTIONS, WorkspaceSettingsPage } = await import('./WorkspaceSettingsPage')
const { SettingsRedirect } = await import('../router')

afterEach(() => cleanup())

function Where() {
  return <div data-testid="where">{useLocation().pathname + useLocation().search}</div>
}

/** The settings shell with a stand-in for whichever section is active. */
function renderSettings(at: string) {
  renderApp(
    <Routes>
      <Route path="/w/:workspace/settings" element={<WorkspaceSettingsPage />}>
        {SETTINGS_SECTIONS.map((s) => (
          <Route key={s.segment} path={s.segment} element={<div>{s.segment} section</div>} />
        ))}
      </Route>
    </Routes>,
    {
      at,
      workspaces: [makeWorkspace({ slug: 'connect', display_name: 'Connect', role: role.current, kind: role.kind })],
      active: 'connect',
    },
  )
}

describe('WorkspaceSettingsPage', () => {
  it('leaves out what a team does not have, and says who can see it', () => {
    role.kind = 'team'
    renderSettings('/w/connect/settings/members')
    role.kind = 'workspace'
    const tabs = screen.getAllByRole('link').map((a) => a.textContent)
    expect(tabs).toContain('Members')
    for (const gone of ['Teams', 'Access requests', 'Agent roles']) expect(tabs).not.toContain(gone)
    expect(screen.getByText(/Only the people and agents on the Members list can see it/)).toBeTruthy()
  })

  it('offers every section as a tab, under the workspace it belongs to', () => {
    renderSettings('/w/connect/settings/slack')
    for (const section of SETTINGS_SECTIONS) {
      expect(screen.getByRole('link', { name: section.label }).getAttribute('href')).toBe(
        `/w/connect/settings/${section.segment}`,
      )
    }
    expect(screen.getByText('slack section')).toBeTruthy()
  })

  it('shows the Connections tab only to an admin or owner', () => {
    role.current = 'editor'
    renderSettings('/w/connect/settings/members')
    expect(screen.queryByRole('link', { name: 'Connectors' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Members' })).toBeTruthy()
    cleanup()
    role.current = 'admin'
    renderSettings('/w/connect/settings/members')
    expect(screen.getByRole('link', { name: 'Connectors' }).getAttribute('href')).toBe('/w/connect/settings/connections')
    role.current = 'owner'
  })

  it('shows an editor only the tabs they can open, and says which ones they cannot change', () => {
    role.current = 'editor'
    try {
      renderSettings('/w/connect/settings/slack')
      // Only what an editor can use: who is here, and the task statuses they change.
      // An admin's configuration (Slack, email, secrets, rules, roles) is not offered.
      const tabs = screen.getAllByRole('link').filter((a) => a.getAttribute('href')?.startsWith('/w/connect/settings/'))
      expect(tabs.map((a) => a.textContent)).toEqual(['Members', 'Teams', 'Tasks'])
      // An old link to an admin's tab still opens, and says it is view only.
      expect(screen.getByTestId('settings-view-only').textContent).toBe('View only: you’re an Editor')
      cleanup()
      // Tasks is the one an editor changes: no chip.
      renderSettings('/w/connect/settings/tasks')
      expect(screen.queryByTestId('settings-view-only')).toBeNull()
    } finally {
      role.current = 'owner'
    }
  })

  it('gives a viewer the chip on Tasks too, and an owner none anywhere', () => {
    role.current = 'viewer'
    try {
      renderSettings('/w/connect/settings/tasks')
      expect(screen.getByTestId('settings-view-only').textContent).toBe('View only: you’re a Viewer')
    } finally {
      role.current = 'owner'
    }
    cleanup()
    for (const s of SETTINGS_SECTIONS) {
      renderSettings(`/w/connect/settings/${s.segment}`)
      expect(screen.queryByTestId('settings-view-only')).toBeNull()
      cleanup()
    }
  })

  it('is a select on a phone, naming the open tab, when there are more tabs than fit', () => {
    renderSettings('/w/connect/settings/retention')
    const select = screen.getByRole('combobox', { name: 'Workspace settings' }) as HTMLSelectElement
    expect(select.value).toBe('/w/connect/settings/retention')
    expect([...select.options].map((o) => o.textContent)).toEqual(SETTINGS_SECTIONS.map((s) => s.label))
    cleanup()
    // An editor's two tabs fit: no select.
    role.current = 'editor'
    try {
      renderSettings('/w/connect/settings/members')
      expect(screen.queryByRole('combobox', { name: 'Workspace settings' })).toBeNull()
    } finally {
      role.current = 'owner'
    }
  })

  it('points at the personal settings page too — two settings, so say which is which', () => {
    renderSettings('/w/connect/settings/members')
    expect(screen.getByRole('link', { name: 'your settings' }).getAttribute('href')).toBe('/settings')
  })
})

describe('SettingsRedirect', () => {
  // /w/:workspace/slack was handed to a human the day this fold shipped. A
  // dead link is the one outcome this whole change is not allowed to produce.
  it.each([
    ['/w/connect/slack', 'slack', '/w/connect/settings/slack'],
    ['/w/connect/members', 'members', '/w/connect/settings/members'],
    ['/w/connect/inbound', 'inbound', '/w/connect/settings/inbound'],
    ['/w/connect/host-sites', 'host-sites', '/w/connect/settings/host-sites'],
  ])('sends %s to its section', (from, to, expected) => {
    render(
      <MemoryRouter initialEntries={[from]}>
        <Routes>
          <Route path={`/w/:workspace/${to}`} element={<SettingsRedirect to={to} />} />
          <Route path="/w/:workspace/settings/*" element={<Where />} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByTestId('where').textContent).toBe(expected)
  })

  it('carries the query across, since a link can arrive with one', () => {
    render(
      <MemoryRouter initialEntries={['/w/connect/inbound?mailbox=ace']}>
        <Routes>
          <Route path="/w/:workspace/inbound" element={<SettingsRedirect to="inbound" />} />
          <Route path="/w/:workspace/settings/*" element={<Where />} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByTestId('where').textContent).toBe('/w/connect/settings/inbound?mailbox=ace')
  })
})
