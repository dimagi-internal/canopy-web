// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type * as TriggersApi from '@/api/triggers'
import type * as SchedulesApi from '@/api/schedules'
import { partial } from '@/testing/partial'

const listTriggers = vi.fn<typeof TriggersApi.listTriggers>(async () => [])
const updateTrigger = vi.fn<typeof TriggersApi.updateTrigger>(async () => partial({}))
vi.mock(import('@/api/triggers'), () => ({
  listTriggers: (...a) => listTriggers(...a),
  runTriggerNow: vi.fn<typeof TriggersApi.runTriggerNow>(),
  updateTrigger,
  createTrigger: vi.fn<typeof TriggersApi.createTrigger>(),
  deleteTrigger: vi.fn<typeof TriggersApi.deleteTrigger>(),
  listTriggerChoices: vi.fn<typeof TriggersApi.listTriggerChoices>(async () => (partial({ addresses: [], addresses_in_use: [], schedules: [], own_rules: { cron: 'manual', inbound_mail: 'manual', mailbox: 'manual' } }))),
}))
vi.mock(import('@/api/schedules'), () => ({ previewCron: vi.fn<typeof SchedulesApi.previewCron>(async () => []) }))

let isAdmin = true
vi.mock('react-router-dom', async (orig) => ({
  ...(await orig<typeof import('react-router-dom')>()),
  useOutletContext: () => ({
    agent: { slug: 'hal', name: 'Hal', clis: [], is_admin: isAdmin },
    canEdit: true,
  }),
}))

const { TriggersSection } = await import('./TriggersSection')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  isAdmin = true
})

function row(over: Record<string, unknown> = {}) {
  return {
    id: 1, kind: 'cron', name: 'Nightly sync', prompt: '', job: '', job_repo: '', cron: '0 9 * * *',
    timezone: 'UTC', enabled: true, next_runs: [], last_status: '', run_once_at: null, last_slot: null,
    created_by_email: 'jj@dimagi.com', created_via_agent: null, stopped: null, cli: '', sender_address: '', subject_pattern: '',
    turn_mode: '', ...over,
  }
}

describe('TriggersSection who set it up', () => {
  it('says that a schedule posts to the chat it was set up in', async () => {
    listTriggers.mockResolvedValueOnce(partial([row({ report_to_chat: true }), row({ id: 2, name: 'Quiet' })]))
    render(<TriggersSection />)
    expect(await screen.findAllByText('Posts each result to the chat it was set up in')).toHaveLength(1)
  })

  it('names the person, and the agent that set it up for them', async () => {
    listTriggers.mockResolvedValueOnce(partial([
      row({ id: 1, name: 'Mine' }), row({ id: 2, name: 'Asked for', created_via_agent: 'ada' }),
    ]))
    render(<TriggersSection />)
    expect(await screen.findByText('set up by jj@dimagi.com')).toBeTruthy()
    expect(screen.getByText('set up by ada for jj@dimagi.com')).toBeTruthy()
  })
})

describe('TriggersSection mail to an address', () => {
  const mailbox = (over: Record<string, unknown> = {}) => row({
    kind: 'mailbox', mailbox_address: 'help@example.com', daily_limit: 5, turns_today: 2, mail_waiting: 0,
    limit_until: null, next_turn_at: null, turn_mode: 'manual', next_mode: 'manual', ...over })
  const show = async (...rows: Record<string, unknown>[]) => {
    listTriggers.mockResolvedValueOnce(partial(rows))
    render(<TriggersSection />)
    await screen.findAllByText('Any mail to help@example.com')
  }

  it('says the runs used, and when it next starts, in words', async () => {
    await show(mailbox({ mail_waiting: 1 }))
    expect(screen.getByText('2 of 5 runs used in the last 24 hours · 1 message waiting')).toBeTruthy()
    expect(screen.getByText('when mail arrives')).toBeTruthy()
    expect(screen.getByText('Asks first (manual)')).toBeTruthy()
  })

  it('says a limit that is reached as a warning, with the next run', async () => {
    const at = new Date()
    at.setHours(14, 20, 0, 0)
    const time = at.toLocaleString(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    await show(mailbox({ turns_today: 5, mail_waiting: 3, limit_until: at.toISOString(), next_turn_at: at.toISOString(), last_status: 'done' }),
      mailbox({ id: 2, turns_today: 5, limit_until: at.toISOString() }))
    const line = screen.getByText(`Limit reached. 3 messages waiting, next run about ${time}`)
    expect(line.className).toContain('text-warning')
    expect(screen.getByText(`Limit reached: 5 of 5 runs used in the last 24 hours. New mail waits until about ${time}`)).toBeTruthy()
  })

  it("warns in words of one that answers strangers' mail unasked, and only of that", async () => {
    await show(mailbox({ turn_mode: '', next_mode: 'auto' }), row({ id: 2, name: 'Weekly', next_mode: 'auto' }))
    expect(screen.getByText("Warning: answers anybody's mail without asking first, by Hal's own rules")).toBeTruthy()
    expect(screen.getByText('Acts on its own (auto)').className).not.toContain('warning')
  })
})

describe('TriggersSection on a phone', () => {
  it('shows each trigger as a card, with its buttons', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    try {
      listTriggers.mockResolvedValueOnce(partial([row({ name: 'Weekly', prompt: '/hal:turn', last_status: 'done' })]))
      render(<TriggersSection />)
      const card = within((await screen.findByRole('heading', { name: 'Weekly' })).closest('li')!)
      expect(screen.queryByRole('table')).toBeNull()
      for (const name of ['Run now: Weekly', 'Pause: Weekly', 'Edit: Weekly']) expect(card.getByRole('button', { name })).toBeTruthy()
      expect(card.getByText('Done')).toBeTruthy()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})

describe('TriggersSection plain jobs', () => {
  it('says what a job may do', async () => {
    listTriggers.mockResolvedValueOnce(partial([
      row({ job: 'check', job_repo: 'acme/hal', job_may: ['Read all mail sent to and from help@example.com'] })]))
    render(<TriggersSection />)
    expect(await screen.findByText('May: Read all mail sent to and from help@example.com')).toBeTruthy()
  })

  it("shows why a job's slot was missed", async () => {
    const why = 'No cloud machine that can run jobs took it in time.'
    listTriggers.mockResolvedValueOnce(partial([
      row({ job: 'sync-leads', job_repo: 'hal-jobs', last_status: 'missed', missed_reason: why }),
    ]))
    render(<TriggersSection />)
    expect(await screen.findByText(why)).toBeTruthy()
  })

  it('says a job is waiting for a machine that can run jobs when it is queued', async () => {
    listTriggers.mockResolvedValueOnce(partial([row({ job: 'sync-leads', job_repo: 'hal-jobs', last_status: 'queued' })]))
    render(<TriggersSection />)
    expect(await screen.findByText('Waiting for a cloud machine that can run jobs.')).toBeTruthy()
  })

  it('does not say it for a job that has run, or for an ordinary schedule that is queued', async () => {
    listTriggers.mockResolvedValueOnce(partial([
      row({ id: 1, job: 'sync-leads', job_repo: 'hal-jobs', last_status: 'done' }),
      row({ id: 2, name: 'Weekly', prompt: '/hal:turn', last_status: 'queued' }),
    ]))
    render(<TriggersSection />)
    await screen.findByText('Weekly')
    expect(screen.queryByText('Waiting for a cloud machine that can run jobs.')).toBeNull()
    expect(screen.queryByText(/^Job: /)).toBe(screen.queryByText('Job: sync-leads from hal-jobs'))
  })

  it('opens a job read-only for someone who is not an admin', async () => {
    isAdmin = false
    listTriggers.mockResolvedValueOnce(partial([row({ job: 'sync-leads', job_repo: 'hal-jobs' })]))
    render(<TriggersSection />)
    fireEvent.click(await screen.findByText('Edit'))
    expect(await screen.findByText('Only an admin of hal can change a job.')).toBeTruthy()
  })

  it('leaves an ordinary schedule as it was', async () => {
    isAdmin = false
    listTriggers.mockResolvedValueOnce(partial([row({ name: 'Weekly', prompt: '/hal:turn' })]))
    render(<TriggersSection />)
    fireEvent.click(await screen.findByText('Edit'))
    await waitFor(() => expect(screen.getByLabelText('What should Hal do?')).toBeTruthy())
    expect(screen.queryByText('Only an admin of hal can change a job.')).toBeNull()
    expect(screen.queryByText('Run a job (no AI)')).toBeNull()
  })

  it('hides Run now on a job row from someone who is not an admin, and keeps it on an ordinary one', async () => {
    isAdmin = false
    listTriggers.mockResolvedValueOnce(partial([
      row({ id: 1, job: 'sync-leads', job_repo: 'hal-jobs' }),
      row({ id: 2, name: 'Weekly', prompt: '/hal:turn' }),
    ]))
    render(<TriggersSection />)
    await screen.findByText('Weekly')
    expect(screen.getAllByText('Run now')).toHaveLength(1)
  })
})

describe('TriggersSection paused until a date', () => {
  it('says until when, and Resume ends the pause', async () => {
    listTriggers.mockResolvedValueOnce(partial([
      row({ paused_until: '2031-01-05T07:00:00Z', timezone: 'America/Denver', next_runs: ['2031-01-05T16:00:00Z'] }),
    ]))
    render(<TriggersSection />)
    expect(await screen.findByText(/^paused until .*5/)).toBeTruthy()
    fireEvent.click(screen.getByText('Resume'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledWith('hal', 1, { enabled: true, paused_until: null }))
  })

  it('still pauses a running one with no date', async () => {
    listTriggers.mockResolvedValueOnce(partial([row({ paused_until: null })]))
    render(<TriggersSection />)
    fireEvent.click(await screen.findByText('Pause'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledWith('hal', 1, { enabled: false }))
  })
})
