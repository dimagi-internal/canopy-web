// @vitest-environment jsdom
//
// A project's one page: its sections in one order for everyone, a teammate sees
// the tasks and the progress without the controls, an editor posts an update,
// publishes an agent's draft, and adds a milestone; a milestone filters the tasks.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const api = vi.hoisted(() => ({
  getProjectByAddress: vi.fn(),
  listTasks: vi.fn<(q?: Record<string, unknown>, ws?: string) => Promise<unknown[]>>(async () => []),
  countTasks: vi.fn(async () => 0),
  getTaskSettings: vi.fn(async () => ({ workspace: 'dimagi', prefix: 'DIM', status_names: {}, update_cadence_days: 7 })),
  listViews: vi.fn(async () => [] as unknown[]),
  updateProject: vi.fn(async () => ({})),
  postUpdate: vi.fn(async () => ({})),
  publishUpdate: vi.fn(async () => ({})),
  setUpdateSettings: vi.fn(async () => ({})),
  createMilestone: vi.fn(async () => ({})),
  updateMilestone: vi.fn(async () => ({})),
  deleteMilestone: vi.fn(async () => undefined),
  createTask: vi.fn(async (body: Record<string, unknown>) => ({ key: 'DIM-9', ...body })),
}))
vi.mock('@/api/work', async (orig) => ({ ...(await orig<typeof import('@/api/work')>()), ...api }))
vi.mock('@/components/work/useDirectory', () => ({
  useDirectory: () => ({
    people: [],
    agents: [],
    labels: [],
    projects: [{ id: 7, name: 'IDM talk', address: 'dimagi/idm-talk' }],
  }),
  invalidateDirectory: () => {},
}))
vi.mock('@/components/work/TaskDetailView', () => ({ TaskDetailView: ({ taskKey }: { taskKey: string }) => <div>detail {taskKey}</div> }))
vi.mock('@/widget/usePageState', () => ({ usePageState: () => {} }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspaceList: () => [{ slug: 'dimagi', role: 'owner' }],
  useActiveWorkspace: () => 'dimagi',
}))
vi.mock('@/components/projects/useEngagementView', () => ({ useEngagementView: () => {} }))
vi.mock('@/components/projects/ProposalCard', () => ({
  ProposalCard: ({ proposal }: { proposal?: { name?: string } }) => <div data-testid="proposal-card">{proposal?.name ?? 'task'}</div>,
}))
vi.mock('@/pages/agents/ProjectOverview', () => ({
  // Its sections go through the page's `wrap`, which hides one with nothing in it.
  ProjectOverview: ({
    agent,
    projectRef,
    wrap,
  }: {
    agent: string
    projectRef: string
    wrap?: (part: string, has: boolean, node: React.ReactNode) => React.ReactNode
  }) => {
    const node = (
      <section id="team-ideas" data-testid="project-overview">
        ideas of {agent}/{projectRef}
      </section>
    )
    return <>{wrap ? wrap('ideas', false, node) : node}</>
  },
}))
vi.mock('@/pages/agents/ProjectCheckins', () => ({
  CheckinsPanel: () => <div data-testid="checkins-panel" />,
  CheckinTimeline: () => <div data-testid="checkin-timeline" />,
}))

const { ProjectPage } = await import('./ProjectPage')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function task(over: Record<string, unknown> = {}) {
  return {
    key: 'DIM-1', url: '/w/dimagi/tasks/DIM-1', agent_slug: 'eva', assignee_email: null, workspace: 'dimagi',
    ext_id: 'T1', project_address: 'dimagi/idm-talk', project_handle: 'idm-talk', project_name: 'IDM talk',
    parent_key: null, kind: 'work', title: 'Draft the slides', status: 'in_progress', category: 'started',
    priority: 0, labels: [], milestone: null, ask_open: false, ask_kind: '', assigned: '', updated_at: new Date().toISOString(),
    ...over,
  }
}

function detail(over: Record<string, unknown> = {}) {
  return {
    id: 7, agent_slug: 'eva', steward_slug: 'eva', member_agents: ['eva', 'hal'], workspace: 'dimagi', handle: 'idm-talk',
    address: 'dimagi/idm-talk', url: '/w/dimagi/projects/idm-talk', mcp_kind: '', mcp_path: '',
    ext_id: 'P3', name: 'IDM talk', outcome: 'A talk people remember', status: 'active', priority: 2,
    start_date: '2026-10-01', target_date: '2026-11-15', owner_email: 'jj@dimagi.com', health: 'at_risk',
    update_missing: false, done_task_count: 1, drive_folder_url: 'https://drive.example/f', repo_slug: '', links: [],
    task_count: 3, open_task_count: 2, waiting_task_count: 0, created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-20T00:00:00Z',
    progress: {
      total: 3, done: 1, started: 1,
      scope_history: [
        { at: '2026-10-06', scope: 2, done: 0 },
        { at: '2026-10-13', scope: 3, done: 1 },
      ],
    },
    milestones: [{ id: 11, name: 'Outline', description: '', target_date: '2026-10-30', rank: 0, done: 1, total: 2 }],
    latest_update: {
      id: 21, health: 'at_risk', body: 'Slides are **late**.', status: 'published', author_email: 'jj@dimagi.com',
      author_agent: null, published_by_email: 'jj@dimagi.com', diff: { tasks_done: 2, tasks_added: 1, target_date: ['2026-11-01', '2026-11-15'] },
      published_at: new Date().toISOString(), created_at: new Date().toISOString(),
    },
    draft_updates: [
      { id: 22, health: 'on_track', body: 'Eva thinks it is fine.', status: 'draft', author_agent: 'eva', author_email: null, diff: {}, created_at: new Date().toISOString() },
    ],
    may_edit: true, tasks: [], participants: [], proposal: null, proposed_tasks: [], recent_turns: [
      { id: 'turn-1', status: 'done', prompt_preview: 'Work on the slides', created_at: new Date().toISOString() },
    ],
    board_readable: true,
    ...over,
  }
}

/** The sections a reader sees: those not in a hidden slot. */
function shownIds(): string[] {
  return Array.from(document.querySelectorAll('[data-testid="project-page"] section[id]'))
    .filter((s) => !s.closest('[data-slot]')?.classList.contains('hidden'))
    .map((s) => s.id)
}

function show() {
  return render(
    <MemoryRouter initialEntries={['/w/dimagi/projects/idm-talk']}>
      <Routes>
        <Route path="/w/:workspace/projects/:handle" element={<ProjectPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('ProjectPage', () => {
  it('shows its sections in one order, the empty ones hidden', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ proposal: { name: 'IDM talk' } }))
    api.listTasks.mockResolvedValue([task()])
    show()
    await screen.findByTestId('project-header')
    expect(api.getProjectByAddress).toHaveBeenCalledWith('dimagi', 'idm-talk')
    const all = Array.from(document.querySelectorAll('[data-testid="project-page"] section[id]'))
    expect(all.map((s) => s.id)).toEqual([
      'project-proposal',
      'project-update',
      'project-milestones',
      'project-scope',
      'project-tasks',
      'project-meetings',
      'project-services',
      'project-shares',
      'team-ideas',
      'project-checkins',
      'project-timeline',
      'project-activity',
    ])
    // What has something in it shows; the rest waits in Add….
    expect(shownIds()).toEqual([
      'project-proposal', 'project-update', 'project-milestones', 'project-scope', 'project-tasks', 'project-activity',
    ])
    // The ideas and check-ins are read through the lead agent's alias for it.
    expect(screen.getByTestId('project-overview').textContent).toContain('eva/P3')
    expect(screen.getByText('← Projects').getAttribute('href')).toBe('/w/dimagi/projects')
  })

  it('a project that is mostly tasks shows them first, and Add… opens an empty section', async () => {
    api.getProjectByAddress.mockResolvedValue(
      detail({ latest_update: null, draft_updates: [], milestones: [], recent_turns: [], progress: { total: 0, done: 0, started: 0, scope_history: [] } }),
    )
    api.listTasks.mockResolvedValue([task()])
    show()
    await screen.findByTestId('project-header')
    expect(shownIds()).toEqual(['project-tasks'])
    fireEvent.click(screen.getByTestId('project-add'))
    const menu = screen.getByRole('menu', { name: 'Add to this project' })
    expect(within(menu).getAllByRole('menuitem').map((m) => m.textContent)).toEqual(
      expect.arrayContaining(['Update', 'Milestone', 'Meeting', 'Check-in', 'Toolbox item', 'Person', 'Share']),
    )
    fireEvent.click(within(menu).getByTestId('add-update'))
    expect(shownIds()).toEqual(['project-tasks', 'project-update'])
    // Opened, it is no longer offered.
    fireEvent.click(screen.getByTestId('project-add'))
    expect(screen.queryByTestId('add-update')).toBeNull()
  })

  it('a reader is offered only an idea', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_edit: false, latest_update: null, draft_updates: [], milestones: [] }))
    show()
    fireEvent.click(await screen.findByTestId('project-add'))
    expect(within(screen.getByRole('menu')).getAllByRole('menuitem').map((m) => m.textContent)).toEqual(['Idea'])
  })

  it("its main screen is the page's main button", async () => {
    api.getProjectByAddress.mockResolvedValue(
      detail({ links: [{ label: 'Home', url: '/w/dimagi/apps/home/week', kind: 'primary', waiting_on: '' }] }),
    )
    show()
    const button = await screen.findByTestId('project-primary')
    expect(button.textContent).toContain('Open Home')
    expect(button.getAttribute('href')).toBe('/w/dimagi/apps/home/week')
    // Not repeated among the plain links.
    expect(within(screen.getByTestId('project-where')).queryByText('Home')).toBeNull()
  })

  it('an editor sets the main screen to a page of the workspace', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    await screen.findByTestId('project-header')
    fireEvent.click(screen.getByRole('button', { name: 'Set' }))
    const form = screen.getByTestId('primary-screen-form')
    fireEvent.change(within(form).getByLabelText('Main screen name'), { target: { value: 'Home' } })
    fireEvent.change(within(form).getByLabelText('Main screen page'), { target: { value: '/w/dimagi/apps/home/week' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', {
        links: [{ label: 'Home', url: '/w/dimagi/apps/home/week', kind: 'primary', waiting_on: '' }],
      }),
    )
  })

  it('asks for the work and the repeating tasks apart', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.listTasks.mockResolvedValue([task()])
    show()
    await screen.findByText('Draft the slides')
    await waitFor(() => {
      expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk', recurring: 'false' }), 'dimagi')
      expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk', recurring: 'true' }), 'dimagi')
    })
  })

  it("lists its tasks with the workspace Tasks list, pinned to the project", async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.listTasks.mockResolvedValue([task()])
    show()
    expect(await screen.findByText('Draft the slides')).toBeTruthy()
    const section = screen.getByTestId('project-page').querySelector('#project-tasks') as HTMLElement
    expect(within(section).getByTestId('tasks-view')).toBeTruthy()
    expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk' }), 'dimagi')
    // The project is pinned: no project filter and no project column.
    expect(within(section).queryByLabelText('Project')).toBeNull()
    // Done work is one status toggle away, as on the Tasks page.
    fireEvent.click(within(section).getByTestId('category-completed'))
    await waitFor(() =>
      expect(api.listTasks).toHaveBeenLastCalledWith(
        expect.objectContaining({ project: 'dimagi/idm-talk', category: expect.stringContaining('completed') }),
        'dimagi',
      ),
    )
  })

  it('opens a task beside the list', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.listTasks.mockResolvedValue([task()])
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Draft the slides' }))
    expect(await screen.findByText('detail DIM-1')).toBeTruthy()
  })

  it("shows who a task waits on and its brief, without opening it", async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.listTasks.mockResolvedValue([
      task({ waiting_on_email: 'wouter@dimagi.com', next_action: 'Wouter signs off the budget' }),
    ])
    show()
    expect((await screen.findByTestId('waiting-DIM-1')).textContent).toMatch(/Waiting on wouter/i)
    expect(screen.getByTestId('brief-DIM-1').textContent).toBe('Wouter signs off the budget')
  })

  it('shows a teammate the tasks and progress, without the controls', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_edit: false }))
    api.listTasks.mockResolvedValue([task()])
    show()
    expect(await screen.findByText('Draft the slides')).toBeTruthy()
    expect(screen.getByTestId('project-progress').textContent).toContain('1 of 3 done')
    expect(screen.getByTestId('scope-chart')).toBeTruthy()
    expect(screen.getByText('IDM talk', { selector: 'h1' })).toBeTruthy()
    expect(screen.getByTestId('latest-update').textContent).toContain('Slides are late.')
    expect(screen.getByTestId('update-diff').textContent).toContain('2 tasks done · 1 added · target 2026-11-01 → 2026-11-15')
    // The draft is there to read, with nothing to press.
    expect(screen.getByTestId('draft-22').textContent).toContain('Eva thinks it is fine.')
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull()
    expect(screen.queryByTestId('post-update')).toBeNull()
    expect(screen.queryByLabelText('Project name')).toBeNull()
    expect(screen.queryByLabelText('Project status')).toBeNull()
    expect(screen.getByTestId('tasks-view')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /New task/ })).toBeNull()
    expect(screen.queryByLabelText('New milestone')).toBeNull()
    expect(screen.queryByLabelText('Delete Outline')).toBeNull()
  })

  it('says when an update is missing', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ update_missing: true, latest_update: null, health: null }))
    show()
    expect((await screen.findByTestId('update-missing')).textContent).toContain('Update missing')
    expect(within(screen.getByTestId('project-properties')).getByText('Update missing')).toBeTruthy()
  })

  it('posts an update with its health', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    const form = await screen.findByTestId('post-update')
    fireEvent.click(within(form).getByLabelText('Off track'))
    fireEvent.change(within(form).getByLabelText('Update'), { target: { value: 'Speaker dropped out' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Post update' }))
    await waitFor(() =>
      expect(api.postUpdate).toHaveBeenCalledWith('dimagi', 'idm-talk', { health: 'off_track', body: 'Speaker dropped out' }),
    )
    await waitFor(() => expect(api.getProjectByAddress).toHaveBeenCalledTimes(2))
  })

  it("publishes an agent's draft with the health the publisher picks", async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    const draft = await screen.findByTestId('draft-22')
    fireEvent.click(within(draft).getByLabelText('At risk'))
    fireEvent.click(within(draft).getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(api.publishUpdate).toHaveBeenCalledWith('dimagi', 'idm-talk', 22, { health: 'at_risk' }))
  })

  it('adds a milestone, and a milestone filters the tasks', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.listTasks.mockResolvedValue([task(), task({ key: 'DIM-2', title: 'Book the room', milestone: 'Outline' })])
    show()
    expect(await screen.findByText('Draft the slides')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('New milestone'), { target: { value: 'Rehearsal' } })
    fireEvent.change(screen.getByLabelText('New milestone target date'), { target: { value: '2026-11-10' } })
    fireEvent.click(within(screen.getByTestId('project-milestones-form')).getByRole('button', { name: 'Add' }))
    await waitFor(() =>
      expect(api.createMilestone).toHaveBeenCalledWith('dimagi', 'idm-talk', { name: 'Rehearsal', target_date: '2026-11-10' }),
    )

    api.listTasks.mockResolvedValue([task({ key: 'DIM-2', title: 'Book the room', milestone: 'Outline' })])
    fireEvent.click(screen.getByRole('button', { name: 'Outline' }))
    expect(screen.getByTestId('milestone-filter').textContent).toContain('Outline')
    await waitFor(() =>
      expect(api.listTasks).toHaveBeenLastCalledWith(
        expect.objectContaining({ project: 'dimagi/idm-talk', milestone: 'Outline' }),
        'dimagi',
      ),
    )
    await waitFor(() => expect(screen.queryByText('Draft the slides')).toBeNull())
    expect(screen.getByText('Book the room')).toBeTruthy()
  })

  it('lets an admin turn on the lead agent publishing its own updates', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_decide: true, lead_agent_may_publish: false }))
    show()
    fireEvent.click(await screen.findByLabelText(/publish its own updates/))
    await waitFor(() =>
      expect(api.setUpdateSettings).toHaveBeenCalledWith('dimagi', 'idm-talk', { lead_agent_may_publish: true }),
    )
  })

  it('tells a teammate the lead agent publishes, with no switch', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_decide: false, lead_agent_may_publish: true }))
    show()
    expect((await screen.findByTestId('lead-agent-publishes')).textContent).toContain('publishes its own updates')
    expect(screen.queryByRole('checkbox', { name: /publish its own updates/ })).toBeNull()
  })

  it('changes a property through the project route', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    fireEvent.change(await screen.findByLabelText('Project status'), { target: { value: 'paused' } })
    await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', { status: 'paused' }))
  })

  it('starts a proposed project only from its decision card', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ status: 'proposed', proposal: { name: 'IDM talk' } }))
    show()
    await screen.findByTestId('project-header')
    expect(screen.queryByLabelText('Project status')).toBeNull()
    expect(screen.getByText('Decide below').getAttribute('href')).toBe('#project-proposal')
    expect(screen.getByTestId('proposal-card')).toBeTruthy()
  })

  it('leaves out ideas and check-ins when it has no lead agent', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ agent_slug: null, steward_slug: null, ext_id: '' }))
    show()
    await screen.findByTestId('project-header')
    expect(screen.queryByTestId('project-overview')).toBeNull()
    expect(screen.queryByTestId('checkins-panel')).toBeNull()
  })

  it('adds a task to the project with the New task dialog', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    await screen.findByTestId('tasks-view')
    fireEvent.click(screen.getByRole('button', { name: /New task/ }))
    fireEvent.change(await screen.findByLabelText('Title'), { target: { value: 'Rehearse' } })
    fireEvent.submit(screen.getByLabelText('Title').closest('form')!)
    await waitFor(() =>
      expect(api.createTask).toHaveBeenCalledWith(
        expect.objectContaining({ title: 'Rehearse', project: 'dimagi/idm-talk', workspace: 'dimagi' }),
      ),
    )
  })

  it('says so when there is no such project', async () => {
    const { ApiError } = await import('@/api/problem')
    api.getProjectByAddress.mockRejectedValue(new ApiError(404, 'not found', { detail: 'not found' }))
    show()
    expect(await screen.findByText('No project dimagi/idm-talk.')).toBeTruthy()
  })
})
