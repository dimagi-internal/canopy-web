// @vitest-environment jsdom
//
// An agent's Projects tab is the workspace's Projects table narrowed to the
// projects it leads or works on; "New project" is the Projects page's dialog
// with the agent as its lead.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'
import type * as WorkApi from '@/api/work'
import { partial, type DeepPartial } from '@/testing/partial'
import type { Project } from '@/api/work'

const { agentProjects, workProjects, createWorkspaceProject, ctx } = vi.hoisted(() => ({
  agentProjects: vi.fn<typeof AgentsApi.listProjects>(async () => []),
  workProjects: vi.fn<typeof WorkApi.listProjects>(async () => []),
  createWorkspaceProject: vi.fn<typeof WorkApi.createWorkspaceProject>(async () => partial({ url: '/w/connect/projects/launch' })),
  ctx: { canEdit: true, waiting: 0, refreshWaiting: () => {} },
}))

vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listProjects: agentProjects,
}))
vi.mock(import('@/api/work'), async (orig) => ({
  ...(await orig()),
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

function project(over: DeepPartial<Project> = {}) {
  return partial<Project>({
    id: 1, agent_slug: 'eva', member_agents: ['eva'], workspace: 'connect', handle: 'enterprise', ext_id: 'P1',
    address: 'connect/enterprise', url: '/w/connect/projects/enterprise', name: 'Connect Enterprise',
    outcome: 'A clear explanation', status: 'active', owner_email: 'jonathan@dimagi.com', health: 'on_track',
    update_missing: false, task_count: 4, done_task_count: 1, open_task_count: 3, waiting_task_count: 1,
    created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-05T00:00:00Z', ...over,
  })
}

function show() {
  return renderWithRouter(<AgentProjectsSection />, { at: '/w/connect/agents/eva/projects', path: '/w/:workspace/agents/:slug/projects' })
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

    fireEvent.click(screen.getByRole('radio', { name: 'All' }))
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
