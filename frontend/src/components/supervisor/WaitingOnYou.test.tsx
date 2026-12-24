// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import type * as AgentsApi from '@/api/agents'
import type * as WorkApi from '@/api/work'

const listMyTasks = vi.fn<typeof AgentsApi.listMyTasks>()
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listMyTasks: (...a) => listMyTasks(...a),
}))
const updateTask = vi.fn<typeof WorkApi.updateTask>()
vi.mock(import('@/api/work'), async (orig) => ({
  ...(await orig()),
  updateTask: (...a) => updateTask(...a),
}))
vi.mock('@/components/work/useDirectory', () => ({
  useDirectory: () => ({ people: [], agents: [], labels: [], projects: [] }),
}))
vi.mock('@/components/work/TaskDetailView', () => ({
  TaskDetailView: ({ taskKey }: { taskKey: string }) => <div>Detail of {taskKey}</div>,
}))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useActiveWorkspace: () => 'connect',
  useWorkspaceList: () => [{ slug: 'connect', display_name: 'Connect', role: 'owner' }],
}))
vi.mock('@/auth/AuthProvider', () => ({
  useAuth: () => ({ status: 'authenticated', user: { name: 'Jonathan', email: 'jj@dimagi.com' } }),
}))

const { WaitingOnYou, loadWaitingOnYou, waitingOnBoard } = await import('./WaitingOnYou')
const { renderWithRouter } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  listMyTasks.mockReset()
  updateTask.mockReset()
})

function task(over: object = {}) {
  return {
    key: 'CON-4',
    workspace: 'connect',
    agent_slug: 'eva',
    ext_id: 'T4',
    title: 'Send the board deck to Neal',
    next_action: '',
    status: 'suggested',
    priority: 0,
    labels: [],
    owner: '',
    assigned: '',
    ask_kind: 'review',
    ask_body: 'Ok to send?',
    ask_open: true,
    ask_closed_at: null,
    on_approve: [],
    batch_key: '',
    origin: 'api',
    confidence: '',
    score: '',
    review: '',
    rationale: '',
    source_url: '',
    plan: '',
    links: [],
    notes: '',
    position: 0,
    created_at: '2026-10-05T12:00:00Z',
    updated_at: '2026-10-05T12:00:00Z',
    ...over,
  } as never
}

const show = (ui: React.ReactElement) => renderWithRouter(ui, { at: '/supervisor?tab=waiting' })

describe('WaitingOnYou', () => {
  it("counts a task on the board it is on: its agent's, else the one that filed it", () => {
    const tasks = [
      task({ key: 'A', agent_slug: 'eva' }),
      task({ key: 'B', agent_slug: null, created_by_agent_slug: 'eva' }),
      task({ key: 'C', agent_slug: 'ada', created_by_agent_slug: 'eva' }),
      task({ key: 'D', agent_slug: null, created_by_agent_slug: null }),
    ] as unknown as Parameters<typeof waitingOnBoard>[0]
    expect(waitingOnBoard(tasks, 'eva')).toBe(2)
    expect(waitingOnBoard(tasks, 'ada')).toBe(1)
    // The unrouted ask is on no board: the boards sum to less than the list.
    expect(waitingOnBoard(tasks, 'eva') + waitingOnBoard(tasks, 'ada')).toBeLessThan(tasks.length)
  })

  it('re-reads when canopy says a task moved', async () => {
    const { resourceChanged } = await import('@/widget/pageInvalidation')
    const onChanged = vi.fn()
    show(<WaitingOnYou tasks={[]} canEdit={() => false} onChanged={onChanged} />)
    expect(resourceChanged('task://')).toBe(1)
    expect(onChanged).toHaveBeenCalledTimes(1)
  })

  it('tells the agent panel which tasks are on screen, in the order shown', async () => {
    const { currentPageState } = await import('@/widget/pageState')
    const parked = task({ key: 'CON-1', ask_kind: '', ask_open: false })
    const review = task({ key: 'CON-2', ask_kind: 'review', ask_open: true })
    show(<WaitingOnYou tasks={[parked, review]} canEdit={() => false} onChanged={() => {}} />)
    expect(currentPageState()).toMatchObject({
      backing_tool: 'page_reviewWaitingTasks', visible_ids: ['CON-2', 'CON-1'], filters: { waiting: 'me' },
    })
  })

  it('loads your waiting-on-me inbox across every workspace', async () => {
    listMyTasks.mockResolvedValue([])
    await loadWaitingOnYou()
    expect(listMyTasks).toHaveBeenCalledWith({ waiting: 'me' })
  })

  it('renders the waiting tasks as the shared task table, with who has each', () => {
    show(<WaitingOnYou tasks={[task()]} canEdit={() => false} onChanged={() => {}} />)
    expect(screen.getByTestId('task-table')).toBeTruthy()
    const row = document.querySelector('[data-task="CON-4"]')
    expect(row?.textContent).toContain('Send the board deck to Neal')
    expect(row?.textContent).toContain('Eva')
    expect(row?.textContent).toContain('Decide')
  })

  it('opens a task beside the list when its title is clicked', () => {
    show(<WaitingOnYou tasks={[task()]} canEdit={() => false} onChanged={() => {}} />)
    expect(screen.queryByTestId('task-peek')).toBeNull()
    fireEvent.click(screen.getByText('Send the board deck to Neal'))
    expect(screen.getByTestId('task-peek').textContent).toContain('Detail of CON-4')
  })

  it('ranks reviews before questions before parked tasks', () => {
    show(
      <WaitingOnYou
        tasks={[
          task({ key: 'CON-1', ask_kind: '', ask_open: false, status: 'in_progress' }),
          task({ key: 'CON-2', ask_kind: 'question' }),
          task({ key: 'CON-3', ask_kind: 'review' }),
        ]}
        canEdit={() => false}
        onChanged={() => {}}
      />,
    )
    const order = Array.from(document.querySelectorAll('[data-task]')).map((el) => el.getAttribute('data-task'))
    expect(order).toEqual(['CON-3', 'CON-2', 'CON-1'])
  })

  it('says when each task was opened, in its column and on the phone line', () => {
    const recent = new Date(Date.now() - 3 * 86_400_000).toISOString()
    show(
      <WaitingOnYou
        tasks={[task({ key: 'CON-7', created_at: recent }), task({ key: 'CON-8', created_at: '2025-01-15T12:00:00Z' })]}
        canEdit={() => false}
        onChanged={() => {}}
      />,
    )
    expect(screen.getByText('Opened')).toBeTruthy()
    expect(screen.getByTestId('opened-CON-7').textContent).toBe('3d ago')
    // A month on it reads as the date, not an ever-growing age.
    expect(screen.getByTestId('opened-CON-8').textContent).not.toMatch(/ago/)
    expect(screen.getByTestId('opened-CON-8').getAttribute('title')).toMatch(/^Opened /)
    expect(screen.getByTestId('phone-line-CON-7').textContent).toContain('opened 3d ago')
  })

  it('says so when nothing is waiting', () => {
    show(<WaitingOnYou tasks={[]} canEdit={() => false} onChanged={() => {}} />)
    expect(screen.getByTestId('waiting-empty').textContent).toBe('Nothing waiting on you.')
  })
})
