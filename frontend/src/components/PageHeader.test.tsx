// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { PageHeader, PageHeaderNested } from './PageHeader'
import { ObjectPage } from './objectPage/ObjectPage'

afterEach(cleanup)

describe('PageHeader', () => {
  it('draws the name as the H1, the subtitle under it and the action beside it', () => {
    render(<PageHeader title="Projects" subtitle="Every project in this workspace." actions={<button>New project</button>} />)
    expect(screen.getByRole('heading', { level: 1, name: 'Projects' })).toBeTruthy()
    expect(screen.getByText('Every project in this workspace.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'New project' })).toBeTruthy()
  })

  it('shows a count and a status chip beside the name, and nothing it was not given', () => {
    const { container } = render(<PageHeader title="Host sites" count={3} status={<span>View only</span>} />)
    expect(screen.getByText('3')).toBeTruthy()
    expect(screen.getByText('View only')).toBeTruthy()
    expect(container.querySelector('p')).toBeNull()
  })

  it('is an H2 inside a frame that already drew the H1', () => {
    render(
      <PageHeaderNested>
        <PageHeader title="Members" />
      </PageHeaderNested>,
    )
    expect(screen.queryByRole('heading', { level: 1 })).toBeNull()
    expect(screen.getByRole('heading', { level: 2, name: 'Members' })).toBeTruthy()
  })

  it('is the only way the core screens draw their H1', () => {
    // canopy-web#2991 §5: Home, Agents, an agent's page, Tasks, Projects, Apps, Sessions, Activity
    // and both Settings pages open with PageHeader. A hand-written <h1> or the rail-shell
    // WorkbenchSubHeader (which draws its own H1) brings back a second, differently-sized name.
    const raw = import.meta.glob(
      [
        '../pages/home/HomePage.tsx', '../pages/AgentsPage.tsx', '../pages/agents/*Section.tsx',
        '../pages/work/TasksPage.tsx', '../pages/projects/ProjectsPage.tsx', '../pages/WorkspaceAppsPage.tsx',
        '../pages/ChatListPage.tsx', '../components/chat/ChatSessionsPanel.tsx', '../pages/ActivityPage.tsx',
        '../pages/SettingsPage.tsx', '../pages/SettingsLayout.tsx', '../pages/WorkspaceSettingsPage.tsx',
        '../components/agents/AgentLeftNav.tsx',
      ],
      { query: '?raw', import: 'default', eager: true },
    ) as Record<string, string>
    expect(Object.keys(raw).length).toBeGreaterThan(12)
    const offenders = Object.entries(raw)
      .filter(([, text]) => /<h1[\s>]|<WorkbenchSubHeader/.test(text))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })

  it('leaves an ObjectPage with exactly one H1 however many sections its tab heads', () => {
    render(
      <MemoryRouter>
        <ObjectPage title="Settings" context="dimagi" tabsLabel="Workspace settings" tabs={[{ to: 'members', label: 'Members' }]}>
          <PageHeader title="Members" count={62} />
          <PageHeader title="Pending invites" count={2} />
        </ObjectPage>
      </MemoryRouter>,
    )
    const h1s = screen.getAllByRole('heading', { level: 1 })
    expect(h1s).toHaveLength(1)
    expect(h1s[0].textContent).toBe('Settings · dimagi')
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['Members', 'Pending invites'])
  })
})
