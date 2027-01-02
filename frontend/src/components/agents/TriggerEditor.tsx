import { useEffect, useRef, useState } from 'react'
import { Button, confirmAction, Dialog, DialogContent, DialogTitle, Field, Input, Segmented, Textarea } from 'canopy-ui/ui'
import type { Schedule } from '@/api/schedules'
import { ApiError } from '@/api/problem'
import { previewCron } from '@/api/schedules'
import type { JobAccess, Trigger, TriggerChoices, TriggerKind } from '@/api/triggers'
import { createTrigger, deleteTrigger, listTriggerChoices, updateTrigger } from '@/api/triggers'
import { cliLabel, type Cli } from '@/lib/clis'
import { AddressField, ClosingField, JobAccessFields, KindField, LimitFields, MailFields, PreviousRunsField, ScheduleFields } from './TriggerFields'
import { TriggerModeField, type OwnRules, type TurnMode } from './TriggerModeField'
import { tomorrowNineAm, wallClock } from './triggerTime'

/** A whole number from `min` to `max`, or what to say about it. */
function numberError(value: string, min: number, max: number): string | undefined {
  const n = Number(value)
  return value.trim() && Number.isInteger(n) && n >= min && n <= max ? undefined : `Give a whole number from ${min} to ${max}.`
}

/**
 * Declare (or amend) one of an agent's triggers. A SCHEDULE (`cron`) fires on a
 * cadence or once; its point is the "Next runs" panel, which answers "does this
 * cron mean what I think it means?" at edit time, from the SERVER's own
 * next_slots() — instead of next Friday, when it silently doesn't fire. An
 * INBOUND-MAIL trigger fires when aligned mail from its sender (and subject)
 * reaches the agent — alarm mail, CI. A MAILBOX trigger fires for anybody's mail to one
 * of the agent's addresses, at most so often a day, and asks a person first unless told otherwise.
 * Each fires with the authority of whoever set it up, never more. The kind is fixed once made.
 *
 * Save can always be pressed: what is missing is then said beside each field.
 */
export function TriggerEditor({
  agentSlug,
  agentName,
  agentClis,
  canSetJob = false,
  trigger,
  onClose,
  onSaved,
}: {
  agentSlug: string
  // The agent's display name, for the sentences that name it; the slug when absent.
  agentName?: string
  // The CLIs the agent is set up for, its default first. A choice is offered only
  // when there are several; without them the trigger's own CLI is left as it is.
  agentClis?: readonly string[]
  // Whether the person is an admin of the agent. Setting a plain job needs that (the
  // server refuses anyone else in a sentence); without it the job choice is not offered
  // and a job schedule opens read-only.
  canSetJob?: boolean
  // A trigger, or a schedule as the calendar lists it (always kind cron).
  trigger: Trigger | Schedule | null
  onClose: () => void
  onSaved: () => void
}) {
  const schedule = trigger
  const t = trigger as Partial<Trigger> | null
  const [kind, setKind] = useState<TriggerKind>((t?.kind ?? 'cron') as TriggerKind)
  const mailbox = kind === 'mailbox'
  const mail = kind !== 'cron'
  const [address, setAddress] = useState(t?.mailbox_address ?? '')
  const [limit, setLimit] = useState(String(t?.daily_limit ?? 5))
  const [gather, setGather] = useState(String(t?.mail_quiet_minutes ?? 10))
  // What the job may do on canopy. Sent only when changed: null is "as it was".
  const [access, setAccess] = useState<JobAccess | null>(null)
  const [choices, setChoices] = useState<TriggerChoices | null>(null)
  const [choicesFailed, setChoicesFailed] = useState(false)
  const [sender, setSender] = useState(t?.sender_address ?? '')
  const [subjectPattern, setSubjectPattern] = useState(t?.subject_pattern ?? '')
  // null: not picked yet, so the kind's own default. Anybody can write to an address, so there it is
  // to ask first; for the others it is the agent's own rules.
  const [pickedMode, setPickedMode] = useState<TurnMode | null>((t?.turn_mode ?? null) as TurnMode | null)
  const turnMode: TurnMode = pickedMode ?? (mailbox ? 'manual' : '')
  // A schedule opened without its mode (the calendar could not load the whole trigger) must not be saved as if it had none.
  const knowsMode = !trigger || t?.turn_mode !== undefined
  const cliChoices = (agentClis ?? []).length > 1 ? (agentClis ?? []) : []
  const [cli, setCli] = useState<'' | Cli>((schedule?.cli ?? '') as '' | Cli)
  const [closes, setCloses] = useState<boolean | null>(schedule?.close_when_finished ?? null)
  const [closesPrevious, setClosesPrevious] = useState(schedule?.close_previous ?? false)
  // null: not typed yet, so what the address suggests.
  const [typedName, setName] = useState<string | null>(schedule?.name ?? null)
  const name = typedName ?? (mailbox && address ? `Mail to ${address}` : '')
  const [prompt, setPrompt] = useState(schedule?.prompt ?? '')
  // A plain job instead of a prompt: a command in a repo's .canopy/jobs.yaml, no model.
  const wasJob = Boolean(schedule?.job)
  const [jobMode, setJobMode] = useState(wasJob)
  const [jobName, setJobName] = useState(schedule?.job ?? '')
  const [jobRepo, setJobRepo] = useState(schedule?.job_repo ?? '')
  const who = agentName || agentSlug
  const [cron, setCron] = useState(schedule?.cron ?? '0 9 * * 5')
  const [tz, setTz] = useState(schedule?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [once, setOnce] = useState(Boolean(schedule?.run_once_at))
  const [runOnceAt, setRunOnceAt] = useState(
    schedule?.run_once_at ? wallClock(schedule.run_once_at, schedule.timezone) : tomorrowNineAm(),
  )
  // The day a repeating schedule starts again. Sent only when changed: the pause may end at a time of day.
  const wasPausedUntil = schedule?.paused_until ? wallClock(schedule.paused_until, schedule.timezone).slice(0, 10) : ''
  const [pausedUntil, setPausedUntil] = useState(wasPausedUntil)
  const [error, setError] = useState('')
  // Save was pressed with something missing: from then on each field says what is wrong with it.
  const [checked, setChecked] = useState(0)
  const form = useRef<HTMLFormElement>(null)
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<string[]>([])
  const [previewError, setPreviewError] = useState('')

  // The calendar opens a schedule without what its job may do: never show that as "nothing".
  const knowsAccess = !schedule || t?.job_access !== undefined
  // What "follow the agent's own rules" does now, for this kind: a saved trigger's is about whoever set it up. A rule
  // may name the sender, so another address asks again.
  const boundTo = kind === 'inbound_mail' ? sender.trim().toLowerCase() : ''
  const sameBinding = Boolean(trigger) && boundTo === (kind === 'inbound_mail' ? t?.sender_address ?? '' : '')
  const ownRules: OwnRules = sameBinding ? (t?.own_rules_mode || null) : choicesFailed ? null : choices?.own_rules[kind]
  const showsAccess = canSetJob && !mail && jobMode && knowsAccess
  const wantsChoices = !sameBinding || mailbox || showsAccess
  useEffect(() => {
    if (!wantsChoices) return
    let cancelled = false
    // The address is being typed: ask once it rests.
    const timer = setTimeout(() => {
      listTriggerChoices(agentSlug, boundTo)
        .then((c) => { if (!cancelled) { setChoices(c); setChoicesFailed(false) } })
        .catch((e: unknown) => {
          if (cancelled) return
          setChoicesFailed(true)
          setError(e instanceof Error ? e.message : 'Could not load the addresses.')
        })
    }, boundTo ? 300 : 0)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [agentSlug, wantsChoices, boundTo])

  // Ask the SERVER when this cron would actually run — debounced, because the
  // user is mid-type. Never re-implement cron here: a client parser that says
  // "Fridays" while the server fires Thursdays is the exact failure the preview
  // exists to catch.
  useEffect(() => {
    // A one-off has exactly one run — the time typed — and mail has no cron at all.
    if (once || mail) return
    let cancelled = false
    const timer = setTimeout(() => {
      previewCron(agentSlug, cron, tz)
        .then((runs) => {
          if (cancelled) return
          setPreview(runs)
          setPreviewError('')
        })
        .catch((e: unknown) => {
          if (cancelled) return
          setPreview([])
          setPreviewError(
            e instanceof ApiError && e.status === 422
              ? 'Not a valid schedule.'
              : 'Could not work out the next runs just now. You can still save.',
          )
        })
    }, 300)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [agentSlug, cron, tz, once, mail])

  const runsJob = !mail && jobMode
  const wrong = {
    address: mailbox && !address ? 'Choose the address whose mail starts it.' : undefined,
    prompt: !runsJob && kind !== 'inbound_mail' && !prompt.trim() ? `Say what ${who} should do.` : undefined,
    jobRepo: runsJob && !jobRepo.trim() ? 'Name the repo the job is in.' : undefined,
    jobName: runsJob && !jobName.trim() ? 'Name the job.' : undefined,
    sender: kind === 'inbound_mail' && !sender.trim() ? 'Give the address the mail comes from.' : undefined,
    limit: mailbox ? numberError(limit, 1, 100) : undefined,
    gather: mailbox ? numberError(gather, 0, 1440) : undefined,
    cron: !mail && !once && !cron.trim() ? 'Pick one of the times above, or write a cron expression.' : undefined,
    runOnce: !mail && once && !runOnceAt ? 'Pick the day and time.' : undefined,
    tz: !mail && !tz.trim() ? 'Give a timezone.' : undefined,
    name: !name.trim() ? 'Give it a name, so you can find it in the list.' : undefined,
  }
  const missing = Object.values(wrong).some(Boolean)
  const says: Partial<typeof wrong> = checked ? wrong : {}
  useEffect(() => {
    if (checked) form.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus()
  }, [checked])

  async function onSave() {
    if (saving) return
    if (missing) {
      setError('')
      setChecked((n) => n + 1)
      return
    }
    setSaving(true)
    setError('')
    // A one-off sends run_once_at (wall clock, read in `tz` server-side) and no
    // cron; the server derives the cron and disables it after it fires.
    const fields = mailbox
      ? { mailbox_address: address, daily_limit: Number(limit), mail_quiet_minutes: Number(gather) }
      : mail
      ? { sender_address: sender.trim(), subject_pattern: subjectPattern }
      : {
          ...(once ? { run_once_at: runOnceAt } : { cron }),
          ...(!once && pausedUntil !== wasPausedUntil ? { paused_until: pausedUntil || null } : {}),
          timezone: tz,
        }
    const onCli = cliChoices.length > 0 ? { cli } : {}
    // A job runs no agent, so nothing it could ask first.
    const mode = runsJob || !knowsMode ? {} : { turn_mode: turnMode }
    // Only a schedule that runs the agent has sessions of its own to close.
    const closing = runsJob || mail ? {} : {
      ...(closes === (schedule?.close_when_finished ?? null) ? {} : { close_when_finished: closes }),
      ...(closesPrevious === (schedule?.close_previous ?? false) ? {} : { close_previous: closesPrevious }),
    }
    // A job sends its name and repo and no prompt; turning a job back into an ordinary
    // schedule clears them. An ordinary schedule sends neither.
    const what = runsJob
      ? { job: jobName.trim(), job_repo: jobRepo.trim(), ...(access ? { job_access: access } : {}) }
      : { prompt, ...(wasJob ? { job: '', job_repo: '' } : {}) }
    try {
      if (schedule) {
        await updateTrigger(agentSlug, schedule.id, { name, ...what, ...fields, ...mode, ...closing, ...onCli })
      } else {
        // enabled / routing / grace_minutes / notify are omitted deliberately:
        // the server's schema owns those defaults, and restating them here would
        // fork them. Not exposed as knobs yet — a trigger you can't reason
        // about is worse than one with fewer knobs.
        await createTrigger(agentSlug, { kind, name, ...what, ...fields, ...mode, ...closing, ...onCli })
      }
      onSaved()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the trigger.')
    } finally {
      setSaving(false)
    }
  }

  async function onDelete() {
    if (!schedule) return
    // No undo, and it sits one row away from Cancel and Save.
    if (
      !(await confirmAction({ title: `Delete the trigger "${schedule.name}"?`, body: 'It will stop starting runs. This cannot be undone.', action: 'Delete', destructive: true }))
    )
      return
    setSaving(true)
    try {
      await deleteTrigger(agentSlug, schedule.id)
      onSaved()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not delete the trigger.')
      setSaving(false)
    }
  }

  // Someone who is not an admin of the agent may look at a job, not change it.
  if (wasJob && !canSetJob) {
    return (
      <Dialog open onOpenChange={(o: boolean) => { if (!o) onClose() }}>
        <DialogContent aria-modal="true" className="block w-[calc(100%-2rem)] max-w-lg bg-card p-4 shadow-xl">
          <DialogTitle className="mb-3 text-sm font-medium leading-normal tracking-normal text-foreground">
            {name}
          </DialogTitle>
          <dl className="mb-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[13px]">
            <dt className="text-[11px] text-muted-foreground">Repo</dt>
            <dd className="font-mono text-foreground">{jobRepo}</dd>
            <dt className="text-[11px] text-muted-foreground">Job</dt>
            <dd className="font-mono text-foreground">{jobName}</dd>
          </dl>
          <p className="mb-3 text-[12px] text-muted-foreground">Only an admin of {agentSlug} can change a job.</p>
          <div className="flex justify-end">
            <Button
              onClick={onClose}
              variant="outline" size="xs"
            >
              Close
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    )
  }

  // The shared Dialog owns Escape, the scrim click and the focus trap, so a modal you can't
  // dismiss from the keyboard cannot happen here.
  return (
    <Dialog open onOpenChange={(o: boolean) => { if (!o) onClose() }}>
      {/* shadow-xl carries the separation: the card and the page are only a hair apart in light theme. */}
      <DialogContent
        aria-modal="true"
        className="block w-[calc(100%-2rem)] max-w-2xl bg-card p-4 shadow-xl"
      >
        <DialogTitle className="mb-3 pr-8 text-base font-medium leading-normal tracking-normal text-foreground">
          {schedule ? 'Edit trigger' : 'New trigger'}
        </DialogTitle>

        <form ref={form} noValidate onSubmit={(e) => { e.preventDefault(); void onSave() }}>
          {!schedule && (canSetJob ? (
            <KindField agentName={who} value={kind} onChange={(k) => {
              setKind(k)
              setChecked(0)
              // Asking first carries over; anything looser is picked again, so mail from anybody never inherits it.
              setPickedMode((m) => (m === 'manual' ? m : null))
            }} />
          ) : (
            <p className="mb-4 text-[12px] text-muted-foreground">
              {`This starts ${who} on a schedule. Only an admin of ${who} can set up one that mail starts.`}
            </p>
          ))}

          {mailbox && (
            <AddressField agentName={who} choices={choices} address={address} setAddress={setAddress}
              fixed={Boolean(schedule)} error={says.address} />
          )}
          {kind === 'inbound_mail' && (
            <MailFields sender={sender} setSender={setSender} subjectPattern={subjectPattern}
              setSubjectPattern={setSubjectPattern} senderError={says.sender} />
          )}

          {!mail && canSetJob && (
            <div className="mb-4">
              <p className="mb-1.5 text-[13px] font-medium text-foreground">What it does</p>
              <Segmented label="What it does" value={jobMode ? 'job' : 'agent'} onChange={(v) => { setJobMode(v === 'job'); setChecked(0) }}
                options={[{ value: 'agent', label: `Run ${who}` }, { value: 'job', label: 'Run a job (no AI)' }]} />
            </div>
          )}

          {runsJob ? (
            <>
              <p className="mb-3 text-[12px] text-muted-foreground">
                {`Runs the job of that name from the repo's .canopy/jobs.yaml on main, on a cloud machine, using ${who}'s connections. It can reach the public internet, but not private addresses inside our network.`}
              </p>
              <Field className="mb-4" label="Which repo" error={says.jobRepo}
                hint={`For example: our-repo, a repo of ${who}'s own GitHub organisation. For any other, write owner/name.`}>
                <Input value={jobRepo} onChange={(e) => setJobRepo(e.target.value)} className="font-mono" />
              </Field>
              <Field className="mb-4" label="Which job" error={says.jobName} hint="For example: sync-leads">
                <Input value={jobName} onChange={(e) => setJobName(e.target.value)} className="font-mono" />
              </Field>
              {knowsAccess ? (
                <JobAccessFields choices={choices} access={access ?? t?.job_access ?? { read_mail: [], run_now: [] }} setAccess={setAccess} />
              ) : (
                <p className="mb-4 text-[12px] text-muted-foreground">
                  What the job may do on canopy is set on the Triggers tab.
                </p>
              )}
            </>
          ) : (
            <>
              <Field className="mb-4" optional={kind === 'inbound_mail'} error={says.prompt}
                label={mail ? `What should ${who} do with new mail?` : `What should ${who} do?`}
                hint={mailbox ? 'For example: Read the new mail, open a ticket and draft an answer.'
                  : mail ? `For example: Find out what broke and say how to fix it. Left empty, ${who} handles the mail as it usually does.`
                    : 'For example: Write the weekly report and send it to the team. A command of its own works too.'}>
                <Textarea value={prompt} onChange={(e) => setPrompt(e.target.value)} rows={3} className="max-h-60" />
              </Field>
              {knowsMode ? (
                <TriggerModeField agentName={who} value={turnMode} onChange={setPickedMode} ownRules={ownRules}
                  starts={kind} offerAuto={!mailbox && (canSetJob || turnMode === 'auto')} />
              ) : (
                <p className="mb-4 text-[12px] text-muted-foreground">
                  Whether it asks a person first is set on the Triggers tab.
                </p>
              )}
            </>
          )}

          {mailbox && (
            <LimitFields limit={limit} setLimit={setLimit} limitError={says.limit}
              gather={gather} setGather={setGather} gatherError={says.gather} />
          )}
          {!mail && (
            <ScheduleFields once={once} setOnce={setOnce} cron={cron} setCron={setCron} cronError={says.cron}
              tz={tz} setTz={setTz} tzError={says.tz} runOnceAt={runOnceAt} setRunOnceAt={setRunOnceAt}
              runOnceError={says.runOnce} pausedUntil={pausedUntil} setPausedUntil={setPausedUntil}
              preview={preview} previewError={previewError} />
          )}

          {!mail && !runsJob && <ClosingField value={closes} onChange={setCloses} />}
          {!mail && !runsJob && <PreviousRunsField value={closesPrevious} onChange={setClosesPrevious} />}

          {cliChoices.length > 0 && !runsJob && (
            <Field className="mb-4" label="Agent CLI">
              <select value={cli} onChange={(e) => setCli(e.target.value as '' | Cli)} className="w-full" data-testid="schedule-cli">
                {cliChoices.map((c, i) => (
                  <option key={c} value={i === 0 ? '' : c}>
                    {cliLabel(c)}{i === 0 ? ' (default)' : ''}
                  </option>
                ))}
              </select>
            </Field>
          )}

          <Field className="mb-4" label="Name" error={says.name}
            hint={mailbox ? undefined : `For example: ${mail ? 'AWS alarms' : 'Weekly report'}`}>
            <Input value={name} onChange={(e) => setName(e.target.value)} />
          </Field>

          {error && <p role="alert" className="mb-3 text-[12px] text-destructive">{error}</p>}
          {checked > 0 && missing && (
            <p className="mb-3 text-[12px] text-destructive">Not saved yet: fix what is marked in red above.</p>
          )}

          <div className="flex items-center justify-between">
            <div>
              {schedule && (
                <Button
                  onClick={() => void onDelete()}
                  variant="link-danger" size="inline" className="min-h-11 text-[13px] sm:min-h-6"
                >
                  Delete
                </Button>
              )}
            </div>
            <div className="flex gap-2">
              <Button onClick={onClose} variant="outline" size="sm">
                Cancel
              </Button>
              <Button type="submit" disabled={saving} size="sm">
                {saving ? 'Saving…' : 'Save'}
              </Button>
            </div>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  )
}
