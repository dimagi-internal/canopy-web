// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as TriggersApi from '@/api/triggers'
import type * as SchedulesApi from '@/api/schedules'
import { ApiError } from '@/api/problem'
import { partial } from '@/testing/partial'

let ownRules: TriggersApi.TriggerChoices['own_rules'] = { cron: 'manual', inbound_mail: 'manual', mailbox: 'manual' }
const createTrigger = vi.fn<typeof TriggersApi.createTrigger>(() => Promise.resolve(partial({})))
const updateTrigger = vi.fn<typeof TriggersApi.updateTrigger>(() => Promise.resolve(partial({})))
const listTriggerChoices = vi.fn<typeof TriggersApi.listTriggerChoices>(() => Promise.resolve({
    addresses: ['desk@example.com', 'help@example.com'], addresses_in_use: ['desk@example.com'],
    schedules: [{ id: 7, name: 'Tickets' }], own_rules: ownRules }))
vi.mock(import('@/api/triggers'), () => ({
  createTrigger,
  updateTrigger,
  deleteTrigger: vi.fn<typeof TriggersApi.deleteTrigger>(),
  listTriggerChoices,
}))
const previewCron = vi.fn<typeof SchedulesApi.previewCron>(() => Promise.resolve([]))
vi.mock(import('@/api/schedules'), () => ({ previewCron }))

const { TriggerEditor } = await import('./TriggerEditor')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  ownRules = { cron: 'manual', inbound_mail: 'manual', mailbox: 'manual' }
})

const type = (label: string | RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const pick = (name: string | RegExp) => fireEvent.click(screen.getByRole('radio', { name }))
/** The dialog has taken the focus, as it has before anyone can press Save. */
const opened = () => waitFor(() => expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true))
const lastBody = () => createTrigger.mock.lastCall?.[1] as Record<string, unknown>

describe('TriggerEditor agent CLI', () => {
  it('is not offered for an agent set up for one CLI, and is not sent', async () => {
    render(<TriggerEditor agentSlug="ace" agentClis={['claude-code']} trigger={null}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByTestId('schedule-cli')).toBeNull()
    type('Name', 'Post')
    type(/^What should .* do/, '/ace:turn')
    fireEvent.click(screen.getByText(/^Save|^Create/))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(createTrigger.mock.calls[0][1]).not.toHaveProperty('cli')
  })

  it('saves the CLI picked', async () => {
    render(<TriggerEditor agentSlug="ace" agentClis={['claude-code', 'codex']} trigger={null}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    type('Name', 'Post')
    type(/^What should .* do/, '/ace:turn')
    fireEvent.change(screen.getByTestId('schedule-cli'), { target: { value: 'codex' } })
    fireEvent.click(screen.getByText(/^Save|^Create/))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(createTrigger.mock.calls[0][1]).toMatchObject({ name: 'Post', cli: 'codex' })
  })
})

describe('TriggerEditor: each run closes itself', () => {
  it('is saved when picked, and left out when it was not touched', async () => {
    render(<TriggerEditor agentSlug="lex" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    type('Name', 'Daily update')
    type(/^What should .* do/, 'Write the update')
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalledTimes(1))
    expect(lastBody()).not.toHaveProperty('close_when_finished')
    fireEvent.change(screen.getByLabelText('Each run closes itself'), { target: { value: 'on' } })
    await waitFor(() => expect(screen.getByText<HTMLButtonElement>('Save').disabled).toBe(false))
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalledTimes(2))
    expect(lastBody()).toMatchObject({ close_when_finished: true })
  })

  it('closes the earlier runs only when that is picked', async () => {
    render(<TriggerEditor agentSlug="lex" trigger={partial({ id: 3, kind: 'cron', name: 'Daily', prompt: 'Go', cron: '0 9 * * *',
      timezone: 'UTC', turn_mode: '', close_previous: false })} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.change(screen.getByLabelText('When a new run starts'), { target: { value: 'close' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalled())
    expect(updateTrigger.mock.lastCall?.[2]).toMatchObject({ close_previous: true })
    expect(updateTrigger.mock.lastCall?.[2]).not.toHaveProperty('close_when_finished')
  })

  it('goes back to canopy deciding', async () => {
    render(<TriggerEditor agentSlug="lex" trigger={partial({ id: 3, kind: 'cron', name: 'Daily', prompt: 'Go', cron: '0 9 * * *',
      timezone: 'UTC', turn_mode: '', close_when_finished: true })} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByLabelText<HTMLSelectElement>('Each run closes itself').value).toBe('on')
    fireEvent.change(screen.getByLabelText('Each run closes itself'), { target: { value: 'auto' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalled())
    expect(updateTrigger.mock.lastCall?.[2]).toMatchObject({ close_when_finished: null })
  })

  it('is not offered for mail or a job, which have no session of their own', () => {
    render(<TriggerEditor agentSlug="lex" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    pick('Mail from one sender')
    expect(screen.queryByLabelText('Each run closes itself')).toBeNull()
    pick('On a schedule')
    fireEvent.click(screen.getByText('Run a job (no AI)'))
    expect(screen.queryByLabelText('Each run closes itself')).toBeNull()
  })
})

describe('TriggerEditor inbound mail', () => {
  it('sends the sender binding, no cron, and the turn mode', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    pick('Mail from one sender')
    expect(screen.queryByLabelText('Cron expression')).toBeNull()
    type('Name', 'Alarms')
    type("Sender's address", 'no-reply@sns.amazonaws.com')
    pick('Ask a person first (manual)')
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(lastBody()).toMatchObject({ kind: 'inbound_mail', name: 'Alarms',
                                       sender_address: 'no-reply@sns.amazonaws.com', turn_mode: 'manual' })
    expect(lastBody()).not.toHaveProperty('cron')
  })

  it('asks what the rules do for that sender, as one may name them', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    pick('Mail from one sender')
    expect(await screen.findByText(/^Right now, for mail from one sender: asks first\./)).toBeTruthy()
    ownRules = { cron: 'manual', inbound_mail: 'auto', mailbox: 'manual' }
    type("Sender's address", 'Alarm@example.org')
    expect(await screen.findByText(/^Right now, for mail from one sender: acts on its own, without asking\./)).toBeTruthy()
    expect(listTriggerChoices).toHaveBeenLastCalledWith('hal', 'alarm@example.org')
  })
})

describe('TriggerEditor mail to an address', () => {
  const open = async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    pick('Mail to one address')
    await screen.findByRole('option', { name: 'help@example.com' })
  }

  it('is offered to an agent admin only, and says so', () => {
    render(<TriggerEditor agentSlug="hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole('radio', { name: 'Mail to one address' })).toBeNull()
    expect(screen.getByText(/Only an admin of hal can set up one that mail starts/)).toBeTruthy()
  })

  it('asks a person first unless told otherwise, names itself after the address, and never offers auto', async () => {
    await open()
    expect(screen.getByRole<HTMLInputElement>('radio', { name: 'Ask a person first (manual)' }).checked).toBe(true)
    expect(screen.queryByRole('radio', { name: /\(auto\)/ })).toBeNull()
    type('What should Hal do with new mail?', 'Open a ticket.\nDraft an answer.')
    type('Address', 'help@example.com')
    type('Most runs in 24 hours', '3')
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    expect(lastBody()).toMatchObject({
      kind: 'mailbox', mailbox_address: 'help@example.com', prompt: 'Open a ticket.\nDraft an answer.', daily_limit: 3,
      mail_quiet_minutes: 10, turn_mode: 'manual', name: 'Mail to help@example.com' })
    expect(lastBody()).not.toHaveProperty('cron')
    expect(lastBody()).not.toHaveProperty('sender_address')
  })

  it("warns in words when the agent's own rules answer strangers unasked", async () => {
    ownRules = { cron: 'manual', inbound_mail: 'manual', mailbox: 'auto' }
    await open()
    expect(screen.getByText(/^Right now, for mail from anybody: acts on its own, without asking\./)).toBeTruthy()
    expect(screen.queryByText(/^Warning/)).toBeNull()
    pick("Follow Hal's own rules")
    expect(screen.getByText(/^Warning: anybody can write .* nobody checking first/)).toBeTruthy()
  })

  it('never inherits a looser choice made for another kind', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    pick('Act on its own (auto)')
    pick('Mail to one address')
    expect(screen.getByRole<HTMLInputElement>('radio', { name: 'Ask a person first (manual)' }).checked).toBe(true)
    await screen.findByRole('option', { name: 'help@example.com' })
  })

  it('leaves a saved one as it was set', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob onClose={vi.fn()} onSaved={vi.fn()}
      trigger={partial<TriggersApi.Trigger>({ id: 3, kind: 'mailbox', name: 'Support', prompt: 'x', turn_mode: '',
        own_rules_mode: 'auto', mailbox_address: 'help@example.com', daily_limit: 5, mail_quiet_minutes: 10 })} />)
    expect(screen.getByText(/^Warning/)).toBeTruthy()
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalled())
    expect(updateTrigger.mock.calls[0][2].turn_mode).toBe('')
  })

  it('does not offer an address that has a trigger already', async () => {
    await open()
    expect(screen.getByRole<HTMLOptionElement>('option', { name: 'desk@example.com (has a trigger already)' }).disabled).toBe(true)
  })

  it('says beside each field what is missing, and goes to the first', async () => {
    await open()
    type('Most runs in 24 hours', '0')
    await opened()
    fireEvent.click(screen.getByText('Save'))
    expect(await screen.findByText('Choose the address whose mail starts it.')).toBeTruthy()
    expect(screen.getByText('Say what Hal should do.')).toBeTruthy()
    expect(screen.getByText('Give a whole number from 1 to 100.')).toBeTruthy()
    expect(screen.getByText('Give it a name, so you can find it in the list.')).toBeTruthy()
    expect(document.activeElement).toBe(screen.getByLabelText('Address'))
    expect(createTrigger).not.toHaveBeenCalled()
    type('Address', 'help@example.com')
    expect(screen.queryByText('Choose the address whose mail starts it.')).toBeNull()
  })
})

describe('TriggerEditor what a job may do', () => {
  const job = partial<TriggersApi.Trigger>({
    id: 1, kind: 'cron', name: 'Check', prompt: '', job: 'check', job_repo: 'acme/hal', cron: '0 9 * * *',
    timezone: 'UTC', job_access: { read_mail: ['help@example.com'], run_now: [] } })

  it('shows what is given, and sends only a change', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={job} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(await screen.findByText('Read help@example.com')).toBeTruthy()
    const mail = screen.getByRole<HTMLInputElement>('checkbox', { name: 'help@example.com', hidden: true })
    expect(mail.checked).toBe(true)
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledTimes(1))
    expect(updateTrigger.mock.calls[0][2]).not.toHaveProperty('job_access')
    fireEvent.click(screen.getByRole('checkbox', { name: 'Tickets', hidden: true }))
    expect(screen.getByText('Read help@example.com, start Tickets')).toBeTruthy()
    fireEvent.click(mail)
    fireEvent.click(await screen.findByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalledTimes(2))
    expect(updateTrigger.mock.calls[1][2].job_access).toEqual({ read_mail: [], run_now: [7] })
  })

  it('keeps the mode of a schedule opened without it, and says where it is set', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob onClose={vi.fn()} onSaved={vi.fn()}
      trigger={partial<TriggersApi.Trigger>({ id: 2, name: 'Daily', prompt: '/hal:turn', cron: '0 9 * * *', timezone: 'UTC' })} />)
    expect(screen.getByText('Whether it asks a person first is set on the Triggers tab.')).toBeTruthy()
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(updateTrigger).toHaveBeenCalled())
    expect(updateTrigger.mock.calls[0][2]).not.toHaveProperty('turn_mode')
  })

  it('blames the schedule only when the server says it is not valid', async () => {
    previewCron.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    render(<TriggerEditor agentSlug="hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(await screen.findByText('Could not work out the next runs just now. You can still save.')).toBeTruthy()
    previewCron.mockRejectedValueOnce(new ApiError(422, 'bad cron'))
    fireEvent.change(screen.getByLabelText('Cron expression'), { target: { value: 'nope' } })
    expect(await screen.findByText('Not a valid schedule.')).toBeTruthy()
  })

  it('does not show a schedule opened without its access as having none', () => {
    const fromTheCalendar = { ...job, job_access: undefined }
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={partial<TriggersApi.Trigger>(fromTheCalendar)}
                           onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByText('What the job may do on canopy is set on the Triggers tab.')).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it('ticks nothing on a new job', async () => {
    render(<TriggerEditor agentSlug="hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    for (const box of await screen.findAllByRole<HTMLInputElement>('checkbox', { hidden: true })) expect(box.checked).toBe(false)
    expect(screen.getByText('Nothing')).toBeTruthy()
  })
})

describe('TriggerEditor plain job', () => {
  const fill = () => {
    type('Name', 'Nightly sync')
  }

  it('offers the job choice to an agent admin, beside Run {agent}', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByRole('radio', { name: 'Run Hal' })).toBeTruthy()
    expect(screen.getByRole('radio', { name: 'Run a job (no AI)' })).toBeTruthy()
  })

  it('does not offer it to anyone else, and the ordinary form is the same', () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole('radio', { name: 'Run a job (no AI)' })).toBeNull()
    expect(screen.getByLabelText('What should Hal do?')).toBeTruthy()
  })

  it('asks which repo and which job, says what it does, and sends job and job_repo with no prompt', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    expect(screen.queryByLabelText('What should Hal do?')).toBeNull()
    expect(screen.getByText(
      /^Runs the job of that name from the repo's .* using Hal's connections\. .*not private addresses inside our network\.$/,
    )).toBeTruthy()
    expect(screen.getByText(/a repo of Hal's own GitHub organisation\. For any other, write owner\/name\./)).toBeTruthy()
    fill()
    fireEvent.change(screen.getByLabelText('Which repo'), { target: { value: 'hal-jobs' } })
    fireEvent.change(screen.getByLabelText('Which job'), { target: { value: 'sync-leads' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(createTrigger).toHaveBeenCalled())
    const body = createTrigger.mock.calls[0][1] as Record<string, unknown>
    expect(body).toMatchObject({ kind: 'cron', name: 'Nightly sync', job: 'sync-leads', job_repo: 'hal-jobs' })
    expect(body).not.toHaveProperty('prompt')
    expect(body).not.toHaveProperty('turn_mode')
  })

  it('is not saved until both are named, and says which is missing', async () => {
    render(<TriggerEditor agentSlug="hal" agentName="Hal" canSetJob trigger={null} onClose={vi.fn()} onSaved={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Run a job (no AI)' }))
    fill()
    fireEvent.change(screen.getByLabelText('Which repo'), { target: { value: 'hal-jobs' } })
    await opened()
    fireEvent.click(screen.getByText('Save'))
    expect(await screen.findByText('Name the job.')).toBeTruthy()
    expect(document.activeElement).toBe(screen.getByLabelText('Which job'))
    expect(createTrigger).not.toHaveBeenCalled()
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
