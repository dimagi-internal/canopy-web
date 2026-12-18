// @vitest-environment jsdom
// The review a failed plain job raises has no Start now; it offers Run now.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen } from '@testing-library/react'

const detail = (over: Record<string, unknown>) => ({
  id: 1, key: 'HAL-9', url: '', workspace: 'connect', ext_id: '', kind: 'work',
  title: 'Scheduled job failed: nightly', next_action: '', status: 'suggested', category: 'triage',
  priority: 0, labels: [], owner: '', assigned: '', agent_slug: 'hal', ask_kind: 'review', ask_open: true,
  ask_body: 'The job failed.', job_schedule_id: null, human_why: [], actions: [], events: [], relations: [],
  subtasks: [], parent: null, turn: null, blocked: false, may_edit: true, status_names: {}, notes: '', plan: '',
  rationale: '', links: [], created_at: '2026-11-04T09:00:00Z', updated_at: '2026-11-04T09:00:00Z', ...over,
})

const getTask = vi.fn<(key: string) => Promise<unknown>>()
vi.mock('@/api/work', async (orig) => ({
  ...(await orig<typeof import('@/api/work')>()),
  getTask: (k: string) => getTask(k),
  listMilestones: vi.fn(async () => []),
}))
vi.mock('@/api/triggers', () => ({ runTriggerNow: vi.fn() }))
vi.mock('@/api/agents', async (orig) => ({
  ...(await orig<typeof import('@/api/agents')>()),
  getAgent: vi.fn(async () => ({ is_admin: true })),
}))
vi.mock('./useDirectory', () => ({
  useDirectory: () => ({ people: [], agents: [], labels: [], projects: [] }),
  invalidateDirectory: () => {},
}))
vi.mock('@/widget/useResource', () => ({ TASK_RESOURCE: 'tasks', useResource: () => {} }))

const { TaskDetailView } = await import('./TaskDetailView')
const { renderWithRouter } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('TaskDetailView decision', () => {
  it("offers Run now and no Start now on a failed job's review", async () => {
    getTask.mockResolvedValue(detail({ job_schedule_id: 7 }))
    renderWithRouter(<TaskDetailView taskKey="HAL-9" />)
    expect(await screen.findByText('Run now')).toBeTruthy()
    expect(screen.queryByText('Start now')).toBeNull()
  })

  it('keeps Start now on an ordinary review', async () => {
    getTask.mockResolvedValue(detail({ job_schedule_id: null }))
    renderWithRouter(<TaskDetailView taskKey="HAL-9" />)
    expect(await screen.findByText('Start now')).toBeTruthy()
    expect(screen.queryByText('Run now')).toBeNull()
  })
})

describe('TaskDetailView grounding', () => {
  it('links the source the agent recorded, beside its why', async () => {
    getTask.mockResolvedValue(detail({ ask_kind: '', ask_open: false, rationale: 'Strong near-miss.',
      source_url: 'https://example.com/zegcawis' }))
    renderWithRouter(<TaskDetailView taskKey="HAL-9" />)
    expect(await screen.findByText('Strong near-miss.')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Source' }).getAttribute('href')).toBe('https://example.com/zegcawis')
  })

  it('shows no source link when none was recorded', async () => {
    getTask.mockResolvedValue(detail({ ask_kind: '', ask_open: false, rationale: 'Strong near-miss.', source_url: '' }))
    renderWithRouter(<TaskDetailView taskKey="HAL-9" />)
    expect(await screen.findByText('Strong near-miss.')).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Source' })).toBeNull()
  })
})
