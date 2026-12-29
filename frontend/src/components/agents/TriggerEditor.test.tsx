// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as TriggersApi from '@/api/triggers'
import type * as SchedulesApi from '@/api/schedules'
import { partial } from '@/testing/partial'

const createTrigger = vi.fn<typeof TriggersApi.createTrigger>(() => Promise.resolve(partial({})))
const updateTrigger = vi.fn<typeof TriggersApi.updateTrigger>(() => Promise.resolve(partial({})))
vi.mock(import('@/api/triggers'), () => ({
  createTrigger,
  updateTrigger,
  deleteTrigger: vi.fn<typeof TriggersApi.deleteTrigger>(),
  listTriggerChoices: vi.fn<typeof TriggersApi.listTriggerChoices>(() => Promise.resolve({
    addresses: ['help@example.com'], schedules: [{ id: 7, name: 'Tickets' }] })),
}))
vi.mock(import('@/api/schedules'), () => ({
  previewCron: vi.fn<typeof SchedulesApi.previewCron>(() => Promise.resolve([])),
}))

const { TriggerEditor } = await import('./TriggerEditor')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('TriggerEditor agent CLI', () => {
  it('is not offered for an agent set up for one CLI, and is not sent', async () => {
    render(<TriggerEditor agentSlug="ace" agentClis={['claude-code']} trigger={null}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByTestId('schedule-cli')).toBeNull()
    fireEvent.change(screen.getByPlaceholderText('Weekly manager report'), { target: { value: 'Post' } })
    fireEvent.change(screen.getByPlaceholderText('/echo:manager-report'), { target: { value: '/ace:turn' } })
    fireEvent.click(screen.getByText(/^Save|^Create/))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(createTrigger.mock.calls[0][1]).not.toHaveProperty('cli')
  })

  it('saves the CLI picked', async () => {
    render(<TriggerEditor agentSlug="ace" agentClis={['claude-code', 'codex']} trigger={null}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.change(screen.getByPlaceholderText('Weekly manager report'), { target: { value: 'Post' } })
    fireEvent.change(screen.getByPlaceholderText('/echo:manager-report'), { target: { value: '/ace:turn' } })
    fireEvent.change(screen.getByTestId('schedule-cli'), { target: { value: 'codex' } })
    fireEvent.click(screen.getByText(/^Save|^Create/))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(createTrigger.mock.calls[0][1]).toMatchObject({ name: 'Post', cli: 'codex' })
  })
})

describe('TriggerEditor inbound mail', () => {
  it('sends the sender binding, no cron, and the turn mode', async () => {
    render(<TriggerEditor agentSlug="hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByText('When mail arrives'))
    expect(screen.queryByLabelText('Cron expression')).toBeNull()
    fireEvent.change(screen.getByPlaceholderText('AWS CloudWatch alarms'), { target: { value: 'Alarms' } })
    fireEvent.change(screen.getByPlaceholderText('no-reply@sns.amazonaws.com'),
                     { target: { value: 'no-reply@sns.amazonaws.com' } })
    fireEvent.change(screen.getByLabelText('Turn mode'), { target: { value: 'manual' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    const body = createTrigger.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({ kind: 'inbound_mail', name: 'Alarms',
                                 sender_address: 'no-reply@sns.amazonaws.com', turn_mode: 'manual' })
    expect(body).not.toHaveProperty('cron')
  })
})

describe('TriggerEditor mail to an address', () => {
  it('is offered to an agent admin only', () => {
    render(<TriggerEditor agentSlug="hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole('radio', { name: 'Mail to an address' })).toBeNull()
  })

  it('sends the address, the prompt, the limit and the wait, and never offers auto', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Mail to an address' }))
    await screen.findByRole('option', { name: 'help@example.com' })
    expect(screen.queryByRole('option', { name: /^Auto/ })).toBeNull()
    fireEvent.change(screen.getByPlaceholderText('Support mail'), { target: { value: 'Support' } })
    fireEvent.change(screen.getByPlaceholderText('/echo:manager-report'), { target: { value: '/hal:tickets' } })
    expect(screen.getByText('Save').closest('button')?.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Mail to'), { target: { value: 'help@example.com' } })
    fireEvent.change(screen.getByLabelText('At most this many runs in 24 hours'), { target: { value: '3' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    const body = createTrigger.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({ kind: 'mailbox', mailbox_address: 'help@example.com', prompt: '/hal:tickets',
                                 daily_limit: 3, mail_quiet_minutes: 10, turn_mode: '' })
    expect(body).not.toHaveProperty('cron')
    expect(body).not.toHaveProperty('sender_address')
  })
})

describe('TriggerEditor what a job may do', () => {
  const job = partial<TriggersApi.Trigger>({
    id: 1, kind: 'cron', name: 'Check', prompt: '', job: 'check', job_repo: 'acme/hal', cron: '0 9 * * *',
    timezone: 'UTC', job_access: { read_mail: ['help@example.com'], run_now: [] } })

  it('shows what is given, and sends only a change', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={job} onClose={vi.fn()} onSaved={vi.fn()} />)
    const mail = await screen.findByRole<HTMLInputElement>('checkbox', { name: 'Read all mail sent to and from help@example.com' })
    expect(mail.checked).toBe(true)
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledTimes(1))
    expect(updateTrigger.mock.calls[0][2]).not.toHaveProperty('job_access')
    fireEvent.click(screen.getByRole('checkbox', { name: 'Start “Tickets”, even when it is switched off' }))
    fireEvent.click(mail)
    fireEvent.click(await screen.findByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledTimes(2))
    expect(updateTrigger.mock.calls[1][2].job_access).toEqual({ read_mail: [], run_now: [7] })
  })

  it('does not show a schedule opened without its access as having none', () => {
    const { job_access: _, ...fromTheCalendar } = job
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={partial<TriggersApi.Trigger>(fromTheCalendar)}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByText('What the job may do on canopy is set on the Triggers tab.')).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it('ticks nothing on a new job', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    for (const box of await screen.findAllByRole<HTMLInputElement>('checkbox')) expect(box.checked).toBe(false)
  })
})

describe('TriggerEditor plain job', () => {
  const fill = () => {
    fireEvent.change(screen.getByPlaceholderText('Weekly manager report'), { target: { value: 'Nightly sync' } })
  }

  it('offers the job choice to an agent admin, beside Run {agent}', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByRole('radio', { name: 'Run Hal' })).toBeTruthy()
    expect(screen.getByRole('radio', { name: 'Run a job (no AI)' })).toBeTruthy()
  })

  it('does not offer it to anyone else, and the ordinary form is the same', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole('radio', { name: 'Run a job (no AI)' })).toBeNull()
    expect(screen.getByPlaceholderText('/echo:manager-report')).toBeTruthy()
  })

  it('asks which repo and which job, says what it does, and sends job and job_repo with no prompt', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    expect(screen.queryByPlaceholderText('/echo:manager-report')).toBeNull()
    expect(screen.getByText(
      "Runs the job of that name from the repo's .canopy/jobs.yaml on main, on a cloud machine, using Hal's connections.",
    )).toBeTruthy()
    expect(screen.getByText(
      'Jobs can reach the public internet, but not private addresses inside our network.',
    )).toBeTruthy()
    expect(screen.getByText("A name alone is a repo of Hal's own GitHub organisation. For any other, write owner/name.")).toBeTruthy()
    fill()
    fireEvent.change(screen.getByLabelText('Which repo'), { target: { value: 'hal-jobs' } })
    fireEvent.change(screen.getByLabelText('Which job'), { target: { value: 'sync-leads' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    const body = createTrigger.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({ kind: 'cron', name: 'Nightly sync', job: 'sync-leads', job_repo: 'hal-jobs' })
    expect(body).not.toHaveProperty('prompt')
  })

  it('cannot be saved until both are named', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    fill()
    fireEvent.change(screen.getByLabelText('Which repo'), { target: { value: 'hal-jobs' } })
    expect((screen.getByText('Save') as HTMLButtonElement).disabled).toBe(true)
  })

  it("shows the server's sentence for a bad name", async () => {
    createTrigger.mockRejectedValueOnce(
      new Error("a job's name is lower-case letters, digits, '-' and '_' (up to 64), starting with a letter or digit"),
    )
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    fill()
    fireEvent.change(screen.getByLabelText('Which repo'), { target: { value: 'hal-jobs' } })
    fireEvent.change(screen.getByLabelText('Which job'), { target: { value: 'Bad Name' } })
    fireEvent.click(screen.getByText('Save'))
    expect(await screen.findByText(/a job's name is lower-case letters/)).toBeTruthy()
  })

  const existing = {
    id: 7, kind: 'cron', name: 'Nightly sync', prompt: '', job: 'sync-leads', job_repo: 'hal-jobs',
    cron: '0 9 * * *', timezone: 'UTC', cli: '', run_once_at: null,
  } as never

  it('is read-only for someone who is not an admin, with the sentence', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" trigger={existing} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByText('Only an admin of hal can change a job.')).toBeTruthy()
    expect(screen.getByText('sync-leads')).toBeTruthy()
    expect(screen.getByText('hal-jobs')).toBeTruthy()
    expect(screen.queryByText('Save')).toBeNull()
    expect(screen.queryByLabelText('Which job')).toBeNull()
  })

  it('opens an existing job for an admin with its repo and job filled in', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={existing} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect((screen.getByLabelText('Which repo') as HTMLInputElement).value).toBe('hal-jobs')
    expect((screen.getByLabelText('Which job') as HTMLInputElement).value).toBe('sync-leads')
  })
})

describe('TriggerEditor paused until', () => {
  const open = (over: Record<string, unknown> = {}) =>
    render(<TriggerEditor agentSlug="hal" onClose={vi.fn()} onSaved={vi.fn()} trigger={{
      id: 7, kind: 'cron', name: 'Daily', prompt: '/hal:turn', cron: '0 9 * * *', timezone: 'America/Denver',
      cli: '', run_once_at: null, paused_until: null, ...over,
    } as never} />)
  const saved = async () => {
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalled())
    return updateTrigger.mock.calls[0][2]
  }

  it('saves the day picked, and says nothing starts before it', async () => {
    open()
    fireEvent.change(screen.getByLabelText('Paused until (optional)'), { target: { value: '2031-01-05' } })
    expect(screen.getByText(/None before 2031-01-05/)).toBeTruthy()
    expect(await saved()).toMatchObject({ cron: '0 9 * * *', paused_until: '2031-01-05' })
  })

  it('shows the day in the schedule\'s timezone, and leaves an unchanged one out', async () => {
    open({ paused_until: '2031-01-05T07:00:00Z' })
    expect((screen.getByLabelText('Paused until (optional)') as HTMLInputElement).value).toBe('2031-01-05')
    expect(await saved()).not.toHaveProperty('paused_until')
  })

  it('ends the pause when the day is cleared', async () => {
    open({ paused_until: '2031-01-05T07:00:00Z' })
    fireEvent.change(screen.getByLabelText('Paused until (optional)'), { target: { value: '' } })
    expect(await saved()).toMatchObject({ paused_until: null })
  })
})
