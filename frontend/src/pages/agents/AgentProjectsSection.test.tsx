// @vitest-environment jsdom
//
// An agent's Projects tab is the workspace's Projects table narrowed to the
// projects it leads or works on; "New project" is the Projects page's dialog
// with the agent as its lead.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const { agentProjects, workProjects, createWorkspaceProject, ctx } = vi.hoisted(() => ({
  agentProjects: vi.fn(async () => [] as unknown[]),
  workProjects: vi.fn(async () => [] as unknown[]),
  createWorkspaceProject: vi.fn(async () => ({ url: '/w/connect/projects/launch' })),
  ctx: { canEdit: true, waiting: 0, refreshWaiting: () => {} },
}))

vi.mock('@/api/agents', async (orig) => ({
  ...(await orig<typeof import('@/api/agents')>()),
  listProjects: agentProjects,
}))
vi.mock('@/api/work', async (orig) => ({
  ...(await orig<typeof import('@/api/work')>()),
  listProjects: workProjects,
  createWorkspaceProject,
}))
vi.mock('@/components/work/useDirectory', () => ({
  useDirectory: () => ({ people: [], agents: [{ slug: 'eva', name: 'Eva' }], labels: [], projects: [] }),
  invalidateDirectory: () => {},
}))
vi.mock('react-router-dom', async (orig) => ({
  ...(await orig<typeof import('react-router-dom')>()),
  useOutletContext: () => ({ agent: { slug: 'eva', name: 'Eva', workspace: 'connect' }, ...ctx }),
}))

const { AgentProjectsSection } = await import('./AgentProjectsSection')

function project(over: Record<string, unknown> = {}) {
  return {
    id: 1, agent_slug: 'eva', member_agents: ['eva'], workspace: 'connect', handle: 'enterprise', ext_id: 'P1',
    address: 'connect/enterprise', url: '/w/connect/projects/enterprise', name: 'Connect Enterprise',
    outcome: 'A clear explanation', status: 'active', owner_email: 'jonathan@dimagi.com', health: 'on_track',
    update_missing: false, task_count: 4, done_task_count: 1, open_task_count: 3, waiting_task_count: 1,
    created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-05T00:00:00Z', ...over,
  }
}

function show() {
  return render(
    <MemoryRouter initialEntries={['/w/connect/agents/eva/projects']}>
      <Routes>
        <Route path="/w/:workspace/agents/:slug/projects" element={<AgentProjectsSection />} />
      </Routes>
    </MemoryRouter>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  agentProjects.mockResolvedValue([])
  workProjects.mockResolvedValue([])
  ctx.canEdit = true
})

describe('AgentProjectsSection', () => {
  it('lists the projects it leads and the ones it works on, open first', async () => {
    agentProjects.mockResolvedValue([project(), project({ id: 2, name: 'Old launch', status: 'done' })])
    workProjects.mockResolvedValue([
      project(),
      project({ id: 3, agent_slug: 'hal', member_agents: ['hal', 'eva'], name: 'Hal leads, Eva helps', url: '/w/connect/projects/hal-eva' }),
      project({ id: 4, agent_slug: 'hal', member_agents: ['hal'], name: 'Not Eva' }),
    ])
    show()
    const link = await screen.findByRole('link', { name: 'Connect Enterprise' })
    expect(link.getAttribute('href')).toBe('/w/connect/projects/enterprise')
    expect(screen.getAllByRole('link', { name: 'Connect Enterprise' })).toHaveLength(1)
    expect(screen.getByText('Hal leads, Eva helps')).toBeTruthy()
    expect(screen.queryByText('Not Eva')).toBeNull()
    expect(screen.queryByText('Old launch')).toBeNull()
    expect(workProjects).toHaveBeenCalledWith('', 'connect')

    fireEvent.click(screen.getByRole('button', { name: 'All' }))
    expect(screen.getByText('Old launch')).toBeTruthy()
  })

  it('says when the agent has no projects', async () => {
    show()
    expect(await screen.findByText(/Eva has no projects yet/)).toBeTruthy()
  })

  it('makes a project with New project, the agent as its lead', async () => {
    show()
    await screen.findByText(/Eva has no projects yet/)
    // One in the header, one in the empty state: the same button.
    fireEvent.click(screen.getAllByRole('button', { name: 'New project' })[0])
    const dialog = await screen.findByTestId('new-project-dialog')
    expect((within(dialog).getByLabelText('Lead agent') as HTMLSelectElement).value).toBe('eva')
    fireEvent.change(within(dialog).getByLabelText('Name'), { target: { value: 'Launch' } })
    fireEvent.change(within(dialog).getByLabelText('Outcome'), { target: { value: 'It is live' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create project' }))
    await waitFor(() => expect(createWorkspaceProject).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'Launch', outcome: 'It is live', workspace: 'connect', steward: 'eva' }),
    ))
  })

  it('offers no New project to someone who cannot edit the agent', async () => {
    ctx.canEdit = false
    show()
    await screen.findByText(/Eva has no projects yet/)
    expect(screen.queryByRole('button', { name: 'New project' })).toBeNull()
  })
})
