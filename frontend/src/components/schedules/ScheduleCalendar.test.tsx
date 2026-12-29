// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as SchedulesApi from '@/api/schedules'
import type * as TriggersApi from '@/api/triggers'
import type * as AgentsApi from '@/api/agents'
import type { AgentDetailOut } from '@/api/agents'
import { partial } from '@/testing/partial'

const ONLY_ADMIN = 'Only an admin of hal can change a job.'
const when = new Date()
const job = {
  id: 1, agent_slug: 'hal', name: 'Nightly', prompt: '', job: 'sync', job_repo: 'hal-jobs',
  cron: '0 9 * * *', timezone: 'UTC', enabled: true, next_runs: [], last_status: '', notify: [],
  routing: 'cloud_only', grace_minutes: 125, always_run: false, cli: '', run_once_at: null,
}
vi.mock(import('@/api/schedules'), () => ({
  getScheduleWeek: vi.fn<typeof SchedulesApi.getScheduleWeek>(async () => partial([
    { schedule: job, workspace_slug: 'connect', fires: [when.toISOString()] },
  ])),
  previewCron: vi.fn<typeof SchedulesApi.previewCron>(async () => []),
}))
vi.mock(import('@/api/triggers'), () => ({
  listTriggers: vi.fn<typeof TriggersApi.listTriggers>(async () => partial([{ ...job, kind: 'cron', turn_mode: 'manual', job_access: { read_mail: ['help@example.com'], run_now: [] } }])),
  listTriggerChoices: vi.fn<typeof TriggersApi.listTriggerChoices>(async () => partial({
    addresses: ['help@example.com'], addresses_in_use: [], schedules: [], own_rules: { cron: 'manual', inbound_mail: 'manual', mailbox: 'manual' } })),
  createTrigger: vi.fn<typeof TriggersApi.createTrigger>(), updateTrigger: vi.fn<typeof TriggersApi.updateTrigger>(), deleteTrigger: vi.fn<typeof TriggersApi.deleteTrigger>(),
}))
let agent = async () => partial<AgentDetailOut>({ is_admin: true })
vi.mock(import('@/api/agents'), () => ({ getAgent: vi.fn<typeof AgentsApi.getAgent>(() => agent()) }))

const { ScheduleCalendar } = await import('./ScheduleCalendar')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  agent = async () => partial<AgentDetailOut>({ is_admin: true })
})

async function open() {
  render(<ScheduleCalendar showWorkspaceFilter={false} />)
  fireEvent.click(await screen.findByText('Nightly'))
}

describe('ScheduleCalendar and a job', () => {
  it('lets an admin of the agent edit a job, as the Triggers tab does', async () => {
    await open()
    expect(await screen.findByLabelText(/which job/i)).toBeTruthy()
    expect(screen.queryByText(ONLY_ADMIN)).toBeNull()
  })

  it('opens the whole trigger, so what the week does not list is shown and kept', async () => {
    await open()
    expect(await screen.findByText('Read help@example.com')).toBeTruthy()
  })

  it('shows anyone else the job read-only', async () => {
    agent = async () => partial<AgentDetailOut>({ is_admin: false })
    await open()
    expect(await screen.findByText(ONLY_ADMIN)).toBeTruthy()
  })

  it('shows it read-only when it cannot tell', async () => {
    agent = async () => { throw new Error('offline') }
    await open()
    expect(await screen.findByText(ONLY_ADMIN)).toBeTruthy()
  })
})
