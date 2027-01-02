// @vitest-environment jsdom
//
// A project's Learning tab: its people decide what Canopy Brain found (one tap makes it a task), post the update it
// drafted, turn it on where it is off, and sort the conversations it was not sure about.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import type * as BrainApi from '@/api/brain'
import type { BrainOutput, ProjectLearning } from '@/api/brain'
import type * as LearningApi from '@/api/learning'
import type * as WorkApi from '@/api/work'
import type { ProjectDetail } from '@/api/work'
import { partial, type DeepPartial } from '@/testing/partial'

const brain = vi.hoisted(() => ({
  getProjectLearning: vi.fn<typeof BrainApi.getProjectLearning>(),
  listProjectFindings: vi.fn<typeof BrainApi.listProjectFindings>(async () => []),
  addOutputTask: vi.fn<typeof BrainApi.addOutputTask>(),
  setOutputHome: vi.fn<typeof BrainApi.setOutputHome>(),
  recordOutputOpened: vi.fn<typeof BrainApi.recordOutputOpened>(async () => undefined),
  setOutputStatus: vi.fn<typeof BrainApi.setOutputStatus>(),
  mergeOutputs: vi.fn<typeof BrainApi.mergeOutputs>(),
  keepOutputsApart: vi.fn<typeof BrainApi.keepOutputsApart>(),
  addTarget: vi.fn<typeof BrainApi.addTarget>(async () => partial({})),
  listUnsureSessions: vi.fn<typeof BrainApi.listUnsureSessions>(async () => []),
}))
const declare = vi.hoisted(() => vi.fn<typeof LearningApi.declareMySessionProject>(async () => partial({})))
const work = vi.hoisted(() => ({ postUpdate: vi.fn<typeof WorkApi.postUpdate>(async () => partial({})) }))
vi.mock(import('@/api/brain'), async (orig) => ({ ...(await orig()), ...brain }))
vi.mock(import('@/api/learning'), async (orig) => ({ ...(await orig()), declareMySessionProject: declare }))
vi.mock(import('@/api/work'), async (orig) => ({ ...(await orig()), ...work }))
vi.mock(import('@/components/people/ActorChip'), async (orig) => ({ ...(await orig()), useAgentName: () => (s: string) => s }))

const { LearnedSection, ProjectLearningTab, ReadsNothing } = await import('./ProjectLearning')
const { useProjectLearning } = await import('./useProjectLearning')
const { Outlet } = await import('react-router-dom')

const DETAIL = partial<ProjectDetail>({
  id: 7, workspace: 'dimagi', handle: 'talk', address: 'dimagi/talk', name: 'Talk', kind: 'project', visibility: 'workspace', may_edit: true,
})
const reload = vi.fn()

/** The page around the tab, as far as the tab uses it. */
function Page({ detail }: { detail: ProjectDetail }) {
  const learning = useProjectLearning(detail, 'dimagi', 'talk')
  return <Outlet context={partial({ detail, workspace: 'dimagi', handle: 'talk', lead: 'eva', learning, reload } as object)} />
}
function show(at = '/w/dimagi/projects/talk/learning', detail = DETAIL) {
  const router = createMemoryRouter([
    { path: '/w/:workspace/projects/:handle', element: <Page detail={detail} />, children: [
      { index: true, element: <><ReadsNothing /><LearnedSection /></> }, { path: 'learning', element: <ProjectLearningTab /> }] },
  ], { initialEntries: [at] })
  render(<RouterProvider router={router} />)
}

function found(over: DeepPartial<BrainOutput>): BrainOutput {
  return partial<BrainOutput>({
    id: 1, workspace: 'dimagi', kind: 'task', needs: 'do', title: 'Send the outline', status: 'open', body: { next_steps: ['Write it', 'Send it'], done_when: 'They have it' },
    subject_type: 'project', subject: '7', learner: 'project-learning', created_at: '2026-12-20T00:00:00Z', rank: 1, may_set_status: true, may_add_task: true,
    evidence: [], task: null, ...over,
  } as DeepPartial<BrainOutput>)
}
const reader = { id: 5, learner: 'project-learning', project: 'talk', agent: 'eva', enabled: true, can_manage: true, due: 0, why_not: '', last_run: null }
function setup(over: DeepPartial<ProjectLearning> = {}): ProjectLearning {
  return partial<ProjectLearning>({
    workspace: 'dimagi', project: 'talk', learning_reads: true, can_manage: true, people_only: false, names: [], targets: [reader],
    learners: [{ slug: 'project-link-judge', enabled: true, operators: ['eva'] }, { slug: 'project-learning', enabled: true, operators: ['hal', 'eva'] }],
    sessions: { core: 3, adjacent: 0, candidate: 0, eligible: 2, blocked: [] }, ...over,
  } as DeepPartial<ProjectLearning>)
}

beforeEach(() => brain.getProjectLearning.mockResolvedValue(setup()))
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  brain.listProjectFindings.mockResolvedValue([])
})

describe('a project’s Learning tab', () => {
  it('puts a finding on the task list in one tap', async () => {
    const one = found({})
    brain.listProjectFindings.mockResolvedValue([found({ id: 2, title: 'Smaller', rank: 0 }), one])
    const task = { key: 'DIM-4', url: '/w/dimagi/tasks/DIM-4', status: 'todo', category: 'unstarted' }
    brain.addOutputTask.mockResolvedValue({ ...one, status: 'accepted', may_add_task: false, task })
    show()
    const add = await screen.findByRole('button', { name: 'Add to tasks: Send the outline' })
    const titles = screen.getAllByRole('button', { name: /^Add to tasks/ }).map((b) => b.getAttribute('aria-label'))
    expect(titles).toEqual(['Add to tasks: Send the outline', 'Add to tasks: Smaller'])
    fireEvent.click(add)
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Add to tasks: Send the outline' })).toBeNull())
    expect(brain.addOutputTask).toHaveBeenCalledWith('dimagi', 1)
    expect(reload).toHaveBeenCalled()
    fireEvent.click(screen.getByRole('tab', { name: /Taken up/ }))
    expect((await screen.findByRole('link', { name: 'DIM-4' })).getAttribute('href')).toBe('/w/dimagi/tasks/DIM-4')
  })

  it('keeps what has to change somewhere else out of what to decide, and brings it back when somebody says so', async () => {
    const list = { object: 'product:shop', workspace: 'dimagi', name: 'Shop', url: '/w/dimagi/products/shop' }
    const fix_in = { type: 'area', object: 'area:shop/reports', name: 'Shop: Reports', url: '', said: false, list }
    const one = found({ fix_in })
    brain.listProjectFindings.mockResolvedValue([one, found({ id: 2, title: 'Ours', fix_in: { ...fix_in, list: { ...list, object: 'project:7' } } })])
    show()
    await screen.findByRole('button', { name: 'Add to tasks: Ours' })
    expect(screen.queryByText('Send the outline')).toBeNull()
    fireEvent.click(screen.getByRole('tab', { name: /Handled elsewhere/ }))
    expect((await screen.findByRole('link', { name: 'Shop' })).getAttribute('href')).toBe('/w/dimagi/products/shop/learning?finding=1')
    expect(screen.queryByRole('button', { name: /^Add to tasks/ })).toBeNull()
    brain.setOutputHome.mockResolvedValue({ ...one, fix_in: null })
    fireEvent.click(screen.getByRole('button', { name: 'Decide it here: Send the outline' }))
    await waitFor(() => expect(screen.queryByText('Send the outline')).toBeNull())
    expect(brain.setOutputHome).toHaveBeenCalledWith('dimagi', 1, '')
    fireEvent.click(screen.getByRole('tab', { name: /To decide/ }))
    expect(await screen.findByRole('button', { name: 'Add to tasks: Send the outline' })).toBeTruthy()
  })

  describe('a finding that looks like another learner’s', () => {
    const twin = (may_merge: boolean) => found({ looks_like: [{ id: 9, learner: 'team-learning', title: 'Outline never went out', may_merge }] })
    const open = async (one: BrainOutput) => {
      brain.listProjectFindings.mockResolvedValue([one])
      show()
      fireEvent.click(await screen.findByRole('button', { name: /Send the outline/, expanded: false }))
      return screen.findByRole('region', { name: 'Same problem found again' })
    }

    it('is merged into this one when somebody says so', async () => {
      const one = twin(true)
      brain.mergeOutputs.mockResolvedValue({ ...one, looks_like: [], body: { merged_from: [{ id: 9, title: 'Outline never went out' }] } })
      const offer = await open(one)
      expect(offer.textContent).toContain('Outline never went out')
      brain.listProjectFindings.mockResolvedValue([{ ...one, looks_like: [] }])
      fireEvent.click(within(offer).getByRole('button', { name: 'Merge into this one: Outline never went out' }))
      await waitFor(() => expect(screen.queryByRole('region', { name: 'Same problem found again' })).toBeNull())
      expect(brain.mergeOutputs).toHaveBeenCalledWith('dimagi', 1, 9)
    })

    it('is said to be different, and the offer goes', async () => {
      const one = twin(true)
      brain.keepOutputsApart.mockResolvedValue({ ...one, looks_like: [] })
      const offer = await open(one)
      fireEvent.click(within(offer).getByRole('button', { name: 'Not the same: Outline never went out' }))
      await waitFor(() => expect(screen.queryByRole('region', { name: 'Same problem found again' })).toBeNull())
      expect(brain.keepOutputsApart).toHaveBeenCalledWith('dimagi', 1, 9)
    })

    it('is only shown to somebody who may not decide', async () => {
      expect(within(await open(twin(false))).queryByRole('button')).toBeNull()
    })
  })

  it('says what canopy merged into a finding, and takes it out again when somebody says it is another problem', async () => {
    const one = found({ took_in: [{ id: 9, learner: 'team-learning', title: 'Outline never went out', by_itself: true, may_split: true }] })
    brain.listProjectFindings.mockResolvedValue([one])
    brain.keepOutputsApart.mockResolvedValue({ ...one, took_in: [] })
    show()
    fireEvent.click(await screen.findByRole('button', { name: /Send the outline/, expanded: false }))
    const merged = await screen.findByRole('region', { name: 'Same problem found again' })
    expect(merged.textContent).toContain('Merged by canopy as the same problem: Outline never went out')
    brain.listProjectFindings.mockResolvedValue([{ ...one, took_in: [] }])
    fireEvent.click(within(merged).getByRole('button', { name: 'Not the same: Outline never went out' }))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Same problem found again' })).toBeNull())
    expect(brain.keepOutputsApart).toHaveBeenCalledWith('dimagi', 1, 9)
  })

  it('asks only about what learning is sure enough of, and keeps the rest apart', async () => {
    brain.listProjectFindings.mockResolvedValue([found({}), found({ id: 2, title: 'Seen once, long ago', needs: 'wait' })])
    show()
    expect(await screen.findByText('Send the outline')).toBeTruthy()
    expect(screen.queryByText('Seen once, long ago')).toBeNull()
    fireEvent.click(screen.getByRole('tab', { name: /Not sure yet/ }))
    expect(await screen.findByText('Seen once, long ago')).toBeTruthy()
  })

  it('says what else a finding is about, and lists on a specialty what names it without offering to read it', async () => {
    brain.listProjectFindings.mockResolvedValue([found({ concerns: [
      { type: 'project', object: 'project:4', name: 'Roads', url: '/w/dimagi/projects/roads' }, { type: 'agent', object: 'agent:hal', name: 'hal', url: '' }] })])
    show(undefined, { ...DETAIL, kind: 'specialty' })
    fireEvent.click(await screen.findByRole('button', { name: /Send the outline/, expanded: false }))
    expect((await screen.findByRole('link', { name: 'Roads' })).getAttribute('href')).toBe('/w/dimagi/projects/roads')
    expect(screen.getByText('hal', { exact: false })).toBeTruthy()
    expect(brain.getProjectLearning).not.toHaveBeenCalledWith('dimagi', 'talk')
    expect(screen.queryByTestId('learning-off')).toBeNull()
  })

  it('offers to settle a finding once its task has ended, and not before', async () => {
    const task = { key: 'DIM-4', url: '/w/dimagi/tasks/DIM-4', status: 'done', category: 'completed' }
    const ended = found({ status: 'accepted', may_add_task: false, task })
    const going = found({ id: 2, title: 'Still going', status: 'accepted', may_add_task: false, task: { ...task, category: 'started' } })
    brain.listProjectFindings.mockResolvedValue([ended, going])
    brain.setOutputStatus.mockResolvedValue({ ...ended, status: 'done' })
    show('/w/dimagi/projects/talk/learning?group=taken')
    fireEvent.click(await screen.findByRole('button', { name: 'Mark done: Send the outline' }))
    await waitFor(() => expect(brain.setOutputStatus).toHaveBeenCalledWith('dimagi', 1, 'done', 'Its task DIM-4 ended'))
    expect(screen.queryByRole('button', { name: 'Mark done: Still going' })).toBeNull()
  })

  it('posts the update it drafted, and settles the draft', async () => {
    const draft = found({ id: 3, kind: 'update_draft', needs: 'read', title: 'Week 3', body: { summary: 'We wrote it.' }, may_add_task: false })
    brain.listProjectFindings.mockResolvedValue([draft])
    brain.setOutputStatus.mockResolvedValue({ ...draft, status: 'done' })
    show('/w/dimagi/projects/talk/learning?group=updates')
    fireEvent.click(await screen.findByRole('button', { name: 'Post: Week 3' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByDisplayValue('We wrote it.')).toBeTruthy()
    expect(work.postUpdate).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: /^Post/ }))
    await waitFor(() => expect(brain.setOutputStatus).toHaveBeenCalledWith('dimagi', 3, 'done', 'Posted as an update'))
  })

  it('turns on with one button: the sorter, then the reader, by the project’s lead', async () => {
    brain.getProjectLearning.mockResolvedValue(setup({ targets: [] }))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Turn on' }))
    await waitFor(() => expect(brain.addTarget).toHaveBeenCalledTimes(2))
    expect(brain.addTarget.mock.calls.map(([, t]) => [t.learner, t.project, t.operator])).toEqual([
      ['project-link-judge', 'talk', 'eva'], ['project-learning', 'talk', 'eva'],
    ])
  })

  it('says who can turn it on when the reader of the page cannot', async () => {
    brain.getProjectLearning.mockResolvedValue(setup({ targets: [], can_manage: false }))
    show()
    expect(await screen.findByText('The project’s lead and admins can turn it on.')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Turn on' })).toBeNull()
  })

  it('asks a person only about the conversations they were in', async () => {
    brain.getProjectLearning.mockResolvedValue(setup({ sessions: { core: 3, adjacent: 0, candidate: 2, eligible: 2, blocked: [] } }))
    brain.listUnsureSessions.mockResolvedValue([
      partial({ session_id: 'a', title: 'Mine', workspace: 'dimagi', yours: true }),
      partial({ session_id: 'b', title: 'Theirs', workspace: 'dimagi', yours: false }),
    ])
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Sort yours' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Not about it: Mine' }))
    expect(screen.queryByText('Theirs')).toBeNull()
    await waitFor(() => expect(declare).toHaveBeenCalledWith('a', 'talk', 'rejected'))
    expect(screen.queryByText('Mine')).toBeNull()
  })
})

describe('the overview', () => {
  it('shows the best three nobody decided on, never an update', async () => {
    brain.listProjectFindings.mockResolvedValue([
      ...[1, 2, 3, 4].map((n) => found({ id: n, title: `Step ${n}`, rank: n })), found({ id: 9, title: 'Draft', needs: 'read', kind: 'update_draft', rank: 99 }),
      found({ id: 10, title: 'Unsure', needs: 'wait', rank: 98 }),
    ])
    show('/w/dimagi/projects/talk')
    const all = await screen.findByRole('link', { name: 'All 4' })
    expect(all.getAttribute('href')).toBe('/w/dimagi/projects/talk/learning')
    expect(screen.getAllByRole('listitem').map((l) => l.textContent)).toEqual(['Next stepStep 4', 'Next stepStep 3', 'Next stepStep 2'])
  })
})

describe('a project whose learning is on and reads nothing', () => {
  const DAY = 24 * 3600 * 1000
  const since = (days: number) => ({ ...reader, created_at: new Date(Date.now() - days * DAY).toISOString() })
  const none = { core: 1, adjacent: 0, candidate: 0, eligible: 0, blocked: [{ reason: 'no_consent', sessions: 1, explanation: 'not everyone in it agreed' }] }
  const overview = async (over: DeepPartial<ProjectLearning>) => {
    brain.getProjectLearning.mockResolvedValue(setup(over))
    brain.listProjectFindings.mockResolvedValue([found({})])
    show('/w/dimagi/projects/talk')
    await screen.findByText('Send the outline')
    await waitFor(() => expect(brain.getProjectLearning).toHaveBeenCalled())
    return screen.queryByTestId('reads-nothing')
  }

  it('says so on the overview after a week, with why and the way to change it', async () => {
    await overview({ targets: [since(8)], sessions: none })
    const said = await screen.findByTestId('reads-nothing')
    expect(said.textContent).toContain('1 conversation not read: not everyone in it agreed.')
    expect(within(said).getByRole('link').getAttribute('href')).toBe('/w/dimagi/projects/talk/learning')
  })

  it('says when no conversation is known to be about it, or only maybe', async () => {
    await overview({ targets: [since(8)], sessions: { ...none, core: 0, blocked: [] } })
    expect((await screen.findByTestId('reads-nothing')).textContent).toContain('no conversation is known to be about this project')
    cleanup()
    await overview({ targets: [since(8)], sessions: { ...none, core: 0, candidate: 2, blocked: [] } })
    expect((await screen.findByTestId('reads-nothing')).textContent).toContain('2 conversations might be about this project')
  })

  it('gives what stops a run first, also when there is something to read', async () => {
    await overview({ targets: [{ ...since(8), why_not: 'talk is not an active workspace project' }], sessions: { ...none, eligible: 2 } })
    const said = (await screen.findByTestId('reads-nothing')).textContent
    expect(said).toContain('cannot run: talk is not an active workspace project.')
    expect(said).not.toContain('agreed')
  })

  it.each([
    ['when it read something this week', { targets: [{ ...since(28), last_run: { id: 1, state: 'done', created_at: since(2).created_at } }], sessions: none }],
    ['when its next run has something to read', { targets: [{ ...since(8), due: 1 }], sessions: none }],
    ['in its first week', { targets: [since(6)], sessions: none }],
    ['when it may read one', { targets: [since(8)], sessions: { ...none, eligible: 1 } }],
    ['when it is paused', { targets: [{ ...since(8), enabled: false }], sessions: none }],
    ['to somebody who cannot change it', { can_manage: false, targets: [since(8)], sessions: { ...none, blocked: [] } }],
    ['when it is off', { targets: [], sessions: none }],
  ])('says nothing %s', async (_when, over) => {
    expect(await overview(over)).toBeNull()
  })

  it('says at once, when it is turned on, that there is nothing to read yet', async () => {
    brain.getProjectLearning.mockResolvedValue(setup({ targets: [], sessions: none }))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Turn on' }))
    expect((await screen.findByRole('status')).textContent).toContain('There is nothing it may read yet: 1 conversation not read')
  })
})
