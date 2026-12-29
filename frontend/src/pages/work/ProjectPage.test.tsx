// @vitest-environment jsdom
//
// A project's one page: an overview and a tab for each thing it holds. A teammate sees it
// without the controls; an editor posts an update, publishes an agent's draft and adds a
// milestone. A specialty is the same page with its skills and who uses them first.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import type * as WorkApi from '@/api/work'
import type * as DynamicViewsApi from '@/api/dynamicViews'
import type * as MeetingsApi from '@/api/meetings'
import type * as CheckinsApi from '@/api/checkins'
import type * as AgentsApi from '@/api/agents'
import type * as BrainApi from '@/api/brain'
import type * as WorkspacesApi from '@/api/workspaces'
import type { ProjectDetail, Task } from '@/api/work'
import { openMenu as openTrigger } from '@/testing/interact'
import { partial, type DeepPartial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  getProjectByAddress: vi.fn<typeof WorkApi.getProjectByAddress>(),
  listTasks: vi.fn<typeof WorkApi.listTasks>(async () => []),
  countTasks: vi.fn<typeof WorkApi.countTasks>(async () => 0),
  getTaskSettings: vi.fn<typeof WorkApi.getTaskSettings>(async () => partial({ workspace: 'dimagi', prefix: 'DIM', status_names: {}, update_cadence_days: 7 })),
  listViews: vi.fn<typeof WorkApi.listViews>(async () => []),
  updateProject: vi.fn<typeof WorkApi.updateProject>(async () => partial({})),
  postUpdate: vi.fn<typeof WorkApi.postUpdate>(async () => partial({})),
  publishUpdate: vi.fn<typeof WorkApi.publishUpdate>(async () => partial({})),
  setUpdateSettings: vi.fn<typeof WorkApi.setUpdateSettings>(async () => partial({})),
  createMilestone: vi.fn<typeof WorkApi.createMilestone>(async () => partial({})),
  updateMilestone: vi.fn<typeof WorkApi.updateMilestone>(async () => partial({})),
  deleteMilestone: vi.fn<typeof WorkApi.deleteMilestone>(async () => undefined),
  getProjectFiles: vi.fn<typeof WorkApi.getProjectFiles>(),
  getProjectFile: vi.fn<typeof WorkApi.getProjectFile>(),
  publishProjectFiles: vi.fn<typeof WorkApi.publishProjectFiles>(async () => partial({})),
  discardProjectFiles: vi.fn<typeof WorkApi.discardProjectFiles>(async () => partial({})),
  setProjectFilesPersonPublishes: vi.fn<typeof WorkApi.setProjectFilesPersonPublishes>(async () => partial({})),
  listProjectMembers: vi.fn<typeof WorkApi.listProjectMembers>(async () => partial({ members: [], may_manage: true })),
  listProjectShares: vi.fn<typeof WorkApi.listProjectShares>(async () => []),
  createTask: vi.fn<typeof WorkApi.createTask>(async (body) => Object.assign(partial<Task>({ key: 'DIM-9' }), body)),
}))
vi.mock(import('@/api/work'), async (orig) => ({ ...(await orig()), ...api }))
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
  useWorkspaceRole: () => 'owner',
}))
vi.mock('@/components/projects/useEngagementView', () => ({ useEngagementView: () => {} }))
vi.mock('@/components/projects/ProposalCard', () => ({
  ProposalCard: ({ proposal }: { proposal?: { name?: string } }) => <div data-testid="proposal-card">{proposal?.name ?? 'task'}</div>,
}))
vi.mock('@/pages/agents/ProjectOverview', () => ({
  ProjectOverview: ({ agent, projectRef }: { agent: string; projectRef: string }) => (
    <section id="team-ideas" data-testid="project-ideas">ideas of {agent}/{projectRef}</section>
  ),
}))
vi.mock('@/pages/agents/ProjectCheckins', () => ({
  CheckinsPanel: () => <div data-testid="checkins-panel" />,
  CheckinTimeline: () => <div data-testid="checkin-timeline" />,
}))

const held = vi.hoisted(() => ({
  listDynamicViews: vi.fn<typeof DynamicViewsApi.listDynamicViews>(async () => []),
  listMeetings: vi.fn<typeof MeetingsApi.listMeetings>(async () => ({ meetings: [], has_more: false })),
  listProjectCheckins: vi.fn<typeof CheckinsApi.listProjectCheckins>(async () => []),
  getProjectTeam: vi.fn<typeof AgentsApi.getProjectTeam>(async () => partial({ ideas: [], waiting: [], links: [] })),
  startSessionWith: vi.fn<(a: { agent: { slug: string }; text: string }) => Promise<unknown>>(async () => ({ id: 's1', workspace: 'dimagi' })),
}))
vi.mock(import('@/api/dynamicViews'), async (orig) => ({ ...(await orig()), listDynamicViews: held.listDynamicViews }))
vi.mock(import('@/api/meetings'), async (orig) => ({ ...(await orig()), listMeetings: held.listMeetings }))
vi.mock(import('@/api/checkins'), async (orig) => ({ ...(await orig()), listProjectCheckins: held.listProjectCheckins }))
vi.mock(import('@/api/agents'), async (orig) => ({ ...(await orig()), getProjectTeam: held.getProjectTeam }))
vi.mock(import('@/api/workspaces'), async (orig) => ({ ...(await orig()), listWorkspaces: vi.fn<typeof WorkspacesApi.listWorkspaces>(async () => []) }))
vi.mock('@/lib/startSession', async (orig) => ({ ...(await orig<object>()), startSessionWith: held.startSessionWith }))

// What Canopy Brain found has its own tests (`ProjectLearning.test.tsx`); these projects have none.
vi.mock(import('@/api/brain'), async (orig) => ({
  ...(await orig()),
  getProjectLearning: vi.fn<typeof BrainApi.getProjectLearning>(async () => partial({ can_manage: false, targets: [] })),
  listProjectFindings: vi.fn<typeof BrainApi.listProjectFindings>(async () => []),
}))

const { routeTable } = await import('@/router')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()

})

function task(over: DeepPartial<Task> = {}) {
  return partial<Task>({
    key: 'DIM-1', url: '/w/dimagi/tasks/DIM-1', agent_slug: 'eva', assignee_email: null, workspace: 'dimagi',
    ext_id: 'T1', project_address: 'dimagi/idm-talk', project_handle: 'idm-talk', project_name: 'IDM talk',
    parent_key: null, kind: 'work', title: 'Draft the slides', status: 'in_progress', category: 'started',
    priority: 0, labels: [], milestone: null, ask_open: false, ask_kind: '', assigned: '', updated_at: new Date().toISOString(),
    ...over,
  })
}

function detail(over: DeepPartial<ProjectDetail> = {}) {
  return partial<ProjectDetail>({
    id: 7, agent_slug: 'eva', steward_slug: 'eva', member_agents: ['eva', 'hal'], workspace: 'dimagi', handle: 'idm-talk',
    address: 'dimagi/idm-talk', url: '/w/dimagi/projects/idm-talk', mcp_kind: '', mcp_path: '',
    ext_id: 'P3', name: 'IDM talk', outcome: 'A talk people remember', status: 'active', priority: 2,
    start_date: '2026-10-01', target_date: '2026-11-15', owner_email: 'jj@dimagi.com', health: 'at_risk',
    update_missing: false, kind: 'project', use_when: '', visibility: 'workspace', done_task_count: 1, drive_folder_url: 'https://drive.example/f', repo_slug: '', links: [],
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
  })
}

const REV = {
  number: 3, status: 'draft', message: 'say when to test', root_sha256: 'r', commit: 'c', author: '',
  author_agent: 'hal', published_by: null, published_at: null, created_at: '2026-11-30T00:00:00Z',
  files: [], changes: [{ path: 'skills/testing/SKILL.md', change: 'modified' }],
}

function files(over: Record<string, unknown> = {}) {
  return {
    project: 'dimagi/idm-talk', live: null, draft: null, skills: [], may_draft: true, may_publish: true,
    policy: ['skills/**'], person_publishes: false, person_publishes_set: null, may_set_person_publishes: true, use: null,
    ...over,
  }
}

const specialty = (over: Record<string, unknown> = {}) =>
  detail({
    name: 'Programmer', kind: 'specialty', use_when: 'writing or reviewing code', outcome: 'Every change is tested.',
    latest_update: null, draft_updates: [], milestones: [], recent_turns: [], ...over,
  })

/** The page at an address, on the app's own project routes. */
const pageRoute = routeTable[0].children?.find((r) => r.path === '/w/:workspace/projects/:handle')
function show(at = '') {
  const router = createMemoryRouter([pageRoute!, { path: '*', element: <div>elsewhere</div> }], {
    initialEntries: [`/w/dimagi/projects/idm-talk${at}`],
  })
  render(<RouterProvider router={router} />)
  return router
}

const tabs = () => within(screen.getByRole('navigation', { name: /^(Project|Specialty)$/ })).getAllByRole('link').map((l) => l.textContent)
const sections = () => Array.from(document.querySelectorAll('[data-testid="project-page"] section[id]')).map((s) => s.id)

async function openMenu(trigger: HTMLElement) {
  await openTrigger(trigger)
  return screen.findByRole('menu')
}

beforeEach(() => {
  api.getProjectFiles.mockResolvedValue(files())
  api.listTasks.mockResolvedValue([task()])
})

describe('a project page: its tabs', () => {
  it('has a tab for each thing it holds, and no other', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    expect(await screen.findByRole('heading', { level: 1, name: 'IDM talk' })).toBeTruthy()
    expect(api.getProjectByAddress).toHaveBeenCalledWith('dimagi', 'idm-talk')
    await waitFor(() => expect(held.listMeetings).toHaveBeenCalled())
    expect(tabs()).toEqual(['Overview', 'Tasks2', 'Settings'])
    expect(screen.getByRole('link', { name: 'Projects' }).getAttribute('href')).toBe('/w/dimagi/projects')
  })

  it('counts what the others hold', async () => {
    held.listDynamicViews.mockResolvedValueOnce(partial([
      { id: 1, workspace: 'dimagi', project: 'idm-talk' },
      { id: 2, workspace: 'dimagi', project: 'another' },
    ]))
    held.listMeetings.mockResolvedValueOnce(partial({ meetings: [{ id: 'm1' }, { id: 'm2' }], has_more: false }))
    held.getProjectTeam.mockResolvedValueOnce(partial({ ideas: [{}, {}, {}], waiting: [], links: [] }))
    api.getProjectByAddress.mockResolvedValue(detail({ services: [{ id: 1, kind: 'skill', name: 'cite', url: '', description: '', instructions: 'x' }] }))
    show()
    await waitFor(() => expect(tabs()).toEqual(['Overview', 'Tasks2', 'Views1', 'Ideas3', 'Meetings2', 'Files and tools', 'Settings']))
  })

  it('gives a reader People instead of Settings, while anyone is on it', async () => {
    api.listProjectMembers.mockResolvedValueOnce({ members: [{ user_id: 1 }], may_manage: false } as never)
    api.getProjectByAddress.mockResolvedValue(detail({ may_edit: false }))
    show()
    await waitFor(() => expect(tabs()).toEqual(['Overview', 'Tasks2', 'People1']))
  })

  it('sends an old link to a section or a filtered list to its tab', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    const router = show('#project-checkins')
    await waitFor(() => expect(router.state.location.pathname).toBe('/w/dimagi/projects/idm-talk/meetings'))
    expect(router.state.location.hash).toBe('#project-checkins')
    await router.navigate('/w/dimagi/projects/idm-talk?category=completed')
    await waitFor(() => expect(router.state.location.pathname).toBe('/w/dimagi/projects/idm-talk/tasks'))
    expect(router.state.location.search).toBe('?category=completed')
  })

  it('says so when there is no such project', async () => {
    const { ApiError } = await import('@/api/problem')
    api.getProjectByAddress.mockRejectedValue(new ApiError(404, 'not found', { detail: 'not found' }))
    show()
    expect(await screen.findByText('No project dimagi/idm-talk.')).toBeTruthy()
  })
})

describe('a project page: overview', () => {
  it('shows only the sections that hold something', async () => {
    api.getProjectByAddress.mockResolvedValue(
      detail({ latest_update: null, draft_updates: [], milestones: [], target_date: null, recent_turns: [] }),
    )
    show()
    await screen.findByText('Draft the slides')
    expect(sections()).toEqual(['project-next'])
  })

  it('shows how it is going, its milestones, what is next and the runs, in that order', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ proposal: { name: 'IDM talk' } }))
    show()
    await screen.findByText('Draft the slides')
    expect(sections()).toEqual([
      'project-proposal', 'project-update', 'project-milestones', 'project-next', 'project-scope', 'project-activity',
    ])
    expect(screen.getByTestId('latest-update').textContent).toContain('Slides are late.')
    expect(screen.getByTestId('update-diff').textContent).toContain('2 tasks done · 1 added · target 2026-11-01 → 2026-11-15')
    expect(screen.getByTestId('project-progress').textContent).toContain('1/3')
  })

  it('shows the next open tasks and links to the rest', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ open_task_count: 41 }))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Draft the slides' }))
    expect(await screen.findByText('detail DIM-1')).toBeTruthy()
    expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk', recurring: 'false', limit: 8 }), 'dimagi')
    expect(screen.getByRole('link', { name: 'All 41 open' }).getAttribute('href')).toBe('/w/dimagi/projects/idm-talk/tasks')
  })

  it('shows the newest draft and folds the older ones', async () => {
    const draft = (id: number, day: string) => ({
      id, health: 'on_track', body: `Draft ${id}`, status: 'draft', author_agent: 'eva', author_email: null, diff: {}, created_at: `2026-11-${day}T00:00:00Z`,
    })
    api.getProjectByAddress.mockResolvedValue(detail({ may_decide: true, draft_updates: [draft(1, '01'), draft(3, '20'), draft(2, '10')] }))
    show()
    expect(await screen.findByTestId('draft-3')).toBeTruthy()
    expect(screen.queryByTestId('draft-2')).toBeNull()
    expect(screen.getByText('3 drafts are waiting to be published')).toBeTruthy()
    expect(screen.getByRole('link', { name: /publish its own/ }).getAttribute('href')).toBe('/w/dimagi/projects/idm-talk/settings#project-publishing')
    fireEvent.click(screen.getByRole('button', { name: 'Show 2 older drafts' }))
    expect(screen.getByTestId('draft-1')).toBeTruthy()
  })

  it("publishes an agent's draft with the health the publisher picks", async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    const draft = await screen.findByTestId('draft-22')
    fireEvent.click(within(draft).getByRole('radio', { name: 'At risk' }))
    fireEvent.click(within(draft).getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(api.publishUpdate).toHaveBeenCalledWith('dimagi', 'idm-talk', 22, { health: 'at_risk' }))
  })

  it('posts an update with its health', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Post an update' }))
    const form = await screen.findByTestId('post-update')
    fireEvent.click(within(form).getByRole('radio', { name: 'Off track' }))
    fireEvent.change(within(form).getByLabelText(/^Update/), { target: { value: 'Speaker dropped out' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Post update' }))
    await waitFor(() =>
      expect(api.postUpdate).toHaveBeenCalledWith('dimagi', 'idm-talk', { health: 'off_track', body: 'Speaker dropped out' }),
    )
    await waitFor(() => expect(api.getProjectByAddress).toHaveBeenCalledTimes(2))
  })

  it('adds a milestone, and each one opens its own tasks', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    const router = show()
    fireEvent.click(await screen.findByRole('button', { name: 'Add a milestone' }))
    const form = await screen.findByTestId('project-milestones-form')
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'Rehearsal' } })
    fireEvent.change(within(form).getByLabelText(/^Target date/), { target: { value: '2026-11-10' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Add milestone' }))
    await waitFor(() =>
      expect(api.createMilestone).toHaveBeenCalledWith('dimagi', 'idm-talk', { name: 'Rehearsal', target_date: '2026-11-10' }),
    )
    await router.navigate(screen.getByRole('link', { name: 'Outline', hidden: true }).getAttribute('href')!)
    expect((await screen.findByTestId('milestone-filter')).textContent).toContain('Outline')
    await waitFor(() =>
      expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk', milestone: 'Outline' }), 'dimagi'),
    )
  })

  it('asks before it deletes a milestone', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    api.getProjectByAddress.mockResolvedValue(detail())
    show()
    const button = await screen.findByRole('button', { name: 'Delete Outline' })
    fireEvent.click(button)
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
    expect(api.deleteMilestone).not.toHaveBeenCalled()
    fireEvent.click(button)
    await waitFor(() => expect(api.deleteMilestone).toHaveBeenCalledWith('dimagi', 'idm-talk', 11))
  })

  it('changes a fact as it is picked, and says when it did not save', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    api.updateProject.mockRejectedValueOnce(new Error('You may not pause it'))
    show()
    fireEvent.change(await screen.findByLabelText('Project status'), { target: { value: 'paused' } })
    await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', { status: 'paused' }))
    expect((await within(screen.getByTestId('project-properties')).findByRole('alert')).textContent).toBe('You may not pause it')
  })

  it('leaves priority and dates out until one is set', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ priority: 0, start_date: null, target_date: null }))
    show()
    const facts = await screen.findByTestId('project-properties')
    expect(within(facts).queryByText('Priority')).toBeNull()
    fireEvent.click(within(facts).getByRole('button', { name: /Add priority/ }))
    expect(within(facts).getByLabelText('Target date')).toBeTruthy()
  })

  it('starts a proposed project only from its decision card', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ status: 'proposed', proposal: { name: 'IDM talk' } }))
    show()
    expect(await screen.findByTestId('proposal-card')).toBeTruthy()
    expect(screen.queryByLabelText('Project status')).toBeNull()
  })

  it('shows a teammate the same page without the controls', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_edit: false }))
    show()
    await screen.findByText('Draft the slides')
    expect(screen.getByTestId('draft-22').textContent).toContain('Eva thinks it is fine.')
    for (const name of ['Publish', 'Post an update', 'Add a milestone', 'Delete Outline'])
      expect(screen.queryByRole('button', { name })).toBeNull()
    expect(screen.queryByLabelText('Project status')).toBeNull()
    expect(screen.queryByRole('link', { name: 'New task' })).toBeNull()
    // The one thing a reader may add is one press, not a menu of one.
    expect(screen.queryByTestId('project-add')).toBeNull()
    expect(screen.getByTestId('project-add-idea')).toBeTruthy()
  })
})

describe('a project page: adding to it', () => {
  it("its main screen is the page's main button, and Add is beside it", async () => {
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

  it('opens the tab, or the dialog, where each thing is added', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    const router = show()
    const menu = await openMenu(await screen.findByTestId('project-add'))
    expect(within(menu).getAllByRole('menuitem').map((m) => m.textContent)).toEqual([
      'Task', 'Update', 'Milestone', 'Idea', 'Meeting', 'Check-in', 'View', 'File or tool', 'Person', 'Workspace or team',
    ])
    fireEvent.click(within(menu).getByRole('menuitem', { name: 'Idea' }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/w/dimagi/projects/idm-talk/ideas'))
    // Its tab is there while it is open, though it holds nothing yet.
    expect(tabs()).toContain('Ideas')
    // The ideas are read through the lead agent's alias for the project.
    expect((await screen.findByTestId('project-ideas')).textContent).toContain('eva/P3')
  })

  it('offers no idea or check-in without a lead agent', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ agent_slug: null, steward_slug: null, ext_id: '' }))
    show()
    const menu = await openMenu(await screen.findByTestId('project-add'))
    expect(within(menu).queryByRole('menuitem', { name: 'Idea' })).toBeNull()
    expect(within(menu).queryByRole('menuitem', { name: 'Check-in' })).toBeNull()
  })
})

describe('a project page: tasks', () => {
  it('is the workspace Tasks list pinned to it, the repeating ones apart', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show('/tasks')
    expect((await screen.findAllByText('Draft the slides')).length).toBeGreaterThan(0)
    const view = screen.getByTestId('tasks-view')
    await waitFor(() =>
      expect(api.listTasks).toHaveBeenCalledWith(expect.objectContaining({ project: 'dimagi/idm-talk', recurring: 'true' }), 'dimagi'),
    )
    // The project is pinned: no project filter and no project column.
    expect(within(view).queryByLabelText('Project')).toBeNull()
    fireEvent.click(within(view).getByTestId('category-completed'))
    await waitFor(() =>
      expect(api.listTasks).toHaveBeenLastCalledWith(
        expect.objectContaining({ project: 'dimagi/idm-talk', category: expect.stringContaining('completed') }),
        'dimagi',
      ),
    )
  })

  it('adds a task to the project with the New task dialog', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show('/tasks?new=1')
    fireEvent.change(await screen.findByLabelText('Title'), { target: { value: 'Rehearse' } })
    fireEvent.submit(screen.getByLabelText('Title').closest('form')!)
    await waitFor(() =>
      expect(api.createTask).toHaveBeenCalledWith(
        expect.objectContaining({ title: 'Rehearse', project: 'dimagi/idm-talk', workspace: 'dimagi' }),
      ),
    )
  })
})

describe('a project page: settings', () => {
  it('saves the words with a button, and only the ones that changed', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show('/settings')
    const form = await screen.findByTestId('project-definition')
    const save = within(form).getByRole('button', { name: 'Save' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    const outcome = within(form).getByLabelText('What done looks like')
    fireEvent.change(outcome, { target: { value: 'A talk people act on' } })
    fireEvent.blur(outcome)
    expect(api.updateProject).not.toHaveBeenCalled()
    fireEvent.click(save)
    await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', { outcome: 'A talk people act on' }))
  })

  it('sets the main screen to a page of the workspace, and says what is wrong with another', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show('/settings')
    const form = await screen.findByTestId('project-definition')
    fireEvent.change(within(form).getByLabelText(/^Main screen/), { target: { value: 'Home' } })
    fireEvent.change(within(form).getByLabelText(/^Its page/), { target: { value: 'https://example.org' } })
    expect(within(form).getByRole('alert').textContent).toContain('starts with /w/dimagi/')
    expect((within(form).getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.change(within(form).getByLabelText(/^Its page/), { target: { value: '/w/dimagi/apps/home/week' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', {
        links: [{ label: 'Home', url: '/w/dimagi/apps/home/week', kind: 'primary', waiting_on: '' }],
      }),
    )
  })

  it('switches who publishes, for whoever may decide it', async () => {
    api.getProjectByAddress.mockResolvedValue(detail({ may_decide: true, lead_agent_may_publish: false }))
    show('/settings')
    fireEvent.click(await screen.findByRole('switch', { name: /publishes its own updates/ }))
    await waitFor(() =>
      expect(api.setUpdateSettings).toHaveBeenCalledWith('dimagi', 'idm-talk', { lead_agent_may_publish: true }),
    )
    fireEvent.click(await screen.findByRole('switch', { name: 'Only a person publishes its files' }))
    await waitFor(() => expect(api.setProjectFilesPersonPublishes).toHaveBeenCalledWith('dimagi', 'idm-talk', true))
  })

  it('shows an editor who may not decide it the state, with no switch', async () => {
    api.getProjectFiles.mockResolvedValue(files({ may_set_person_publishes: false }))
    api.getProjectByAddress.mockResolvedValue(detail({ may_decide: false, lead_agent_may_publish: true }))
    show('/settings')
    expect((await screen.findByTestId('lead-agent-publishes')).textContent).toContain('On')
    expect(screen.queryByRole('switch')).toBeNull()
  })

  it('asks for the "use when" line before it makes a project a specialty', async () => {
    api.getProjectByAddress.mockResolvedValue(detail())
    show('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Make it a specialty…' }))
    const form = await screen.findByTestId('specialty-form')
    const go = within(form).getByRole('button', { name: 'Make it a specialty' }) as HTMLButtonElement
    expect(go.disabled).toBe(true)
    fireEvent.change(within(form).getByLabelText('Use when'), { target: { value: 'writing code' } })
    fireEvent.click(go)
    await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', { kind: 'specialty', use_when: 'writing code' }))
  })

  it('names the agents before it turns a specialty back', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    api.getProjectByAddress.mockResolvedValue(specialty())
    show('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Make it a project…' }))
    await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('dimagi', 'idm-talk', { kind: 'project' }))
    expect(confirm.mock.calls[0][0]).toMatch(/eva and hal will no longer be told/i)
  })
})

describe('a specialty', () => {
  const live = {
    ...REV, number: 2, status: 'published', changes: [],
    files: [{ path: 'README.md', size: 9, sha256: 'a' }, { path: 'skills/review/SKILL.md', size: 9, sha256: 'b' }],
  }
  const skills = [{ name: 'review', description: 'Review a change', files: [] }, { name: 'testing', description: 'Test it', files: [] }]
  const use = { days: 30, opened: 6, loaded: 1, skills: { review: 1 }, agents: [{ slug: 'eva', opened: 0, loaded: 0 }, { slug: 'hal', opened: 6, loaded: 1 }] }

  it('leads with when to use it, its skills and who uses it', async () => {
    api.getProjectByAddress.mockResolvedValue(specialty())
    api.getProjectFiles.mockResolvedValue(files({ live, skills, use }))
    api.getProjectFile.mockImplementation((_w: string, _h: string, path: string) =>
      Promise.resolve(path === 'README.md' ? '# Programmer\n\nStart with the **failing test**.\n' : '---\nname: review\n---\n# Reviewing\n\nRead the\ndiff.\n'))
    show()
    expect((await screen.findByTestId('specialty-when')).textContent).toBe('Use when writing or reviewing code')
    expect(screen.getByTestId('specialty-badge')).toBeTruthy()
    expect((await screen.findByText('failing test')).tagName).toBe('STRONG')
    const list = screen.getByTestId('specialty-skills')
    expect(list.textContent).toContain('reviewLoaded 1×')
    expect(list.textContent).toContain('testingNot loaded')
    // Most active first.
    expect(within(screen.getByTestId('specialty-use')).getAllByTestId(/^use-/).map((r) => r.dataset.testid)).toEqual(['use-hal', 'use-eva'])
    // A skill is read when it is opened, its machine header left out, its wrapped lines one paragraph.
    expect(api.getProjectFile).toHaveBeenCalledTimes(1)
    const review = list.querySelector('details') as HTMLDetailsElement
    review.open = true
    fireEvent(review, new Event('toggle'))
    expect(await screen.findByText('Read the diff.')).toBeTruthy()
    expect(list.textContent).not.toContain('name: review')
    // None of a piece of work's fields or sections.
    for (const label of ['Health', 'Priority', 'Start', 'Target']) expect(screen.queryByText(label)).toBeNull()
    expect(screen.queryByTestId('project-add')).toBeNull()
  })

  it('says so when agents open the guide and load nothing', async () => {
    api.getProjectByAddress.mockResolvedValue(specialty())
    api.getProjectFiles.mockResolvedValue(files({ live: { ...live, files: [] }, use: { ...use, loaded: 0, skills: {}, agents: [{ slug: 'hal', opened: 6, loaded: 0 }] } }))
    show()
    await waitFor(() => expect(screen.getByTestId('specialty-use').textContent).toContain('skip its skills'))
  })

  it('puts a waiting draft first, publishes it, and asks before discarding', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    api.getProjectByAddress.mockResolvedValue(specialty())
    api.getProjectFiles.mockResolvedValue(files({ live, skills, draft: REV }))
    show()
    const draft = await screen.findByTestId('project-files-draft')
    expect(draft.textContent).toContain('drafted a change: say when to test')
    fireEvent.click(within(draft).getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(api.publishProjectFiles).toHaveBeenCalledWith('dimagi', 'idm-talk', 3, 'r'))
    await waitFor(() => expect((within(draft).getByRole('button', { name: 'Discard' }) as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(within(draft).getByRole('button', { name: 'Discard' }))
    await waitFor(() => expect(api.discardProjectFiles).toHaveBeenCalled())
    expect(confirm.mock.calls[0][0]).toContain('Discard draft 3?')
  })

  it('tells someone who may not publish who it waits for', async () => {
    api.getProjectByAddress.mockResolvedValue(specialty({ may_edit: false }))
    api.getProjectFiles.mockResolvedValue(files({ live, draft: REV, may_publish: false }))
    show()
    expect((await screen.findByTestId('project-files-draft')).textContent).toContain('Waiting for its lead agent or one of its people')
  })

  it('sends a suggestion to its lead agent with what to do about it', async () => {
    api.getProjectByAddress.mockResolvedValue(specialty())
    const router = show()
    fireEvent.click(await screen.findByRole('button', { name: 'Suggest a change' }))
    fireEvent.change(await screen.findByLabelText('What should change?'), { target: { value: 'Test on a phone' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send suggestion' }))
    await waitFor(() => expect(held.startSessionWith).toHaveBeenCalled())
    const { agent, text } = held.startSessionWith.mock.calls[0][0]
    expect(agent.slug).toBe('eva')
    expect(text).toContain('Test on a phone')
    expect(text).toContain('put_project_files_draft')
    await waitFor(() => expect(router.state.location.pathname).toBe('/w/dimagi/sessions/s1'))
  })
})
