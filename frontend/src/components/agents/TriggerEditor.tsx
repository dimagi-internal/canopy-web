import { useEffect, useState } from 'react'
import { Button, confirmAction, Dialog, DialogContent, DialogTitle, Segmented } from 'canopy-ui/ui'
import type { Schedule } from '@/api/schedules'
import { previewCron } from '@/api/schedules'
import type { JobAccess, Trigger, TriggerChoices, TriggerKind } from '@/api/triggers'
import { createTrigger, deleteTrigger, listTriggerChoices, updateTrigger } from '@/api/triggers'
import { cliLabel, type Cli } from '@/lib/clis'
import { JobAccessFields, MailboxFields, MailFields, ScheduleFields } from './TriggerFields'
import { tomorrowNineAm, wallClock } from './triggerTime'

/** A trigger's own turn mode. "" lets the agent's routing decide. */
const TURN_MODES: { value: '' | 'manual' | 'auto'; label: string }[] = [
  { value: '', label: "As the agent's routing says" },
  { value: 'manual', label: 'Manual — a person approves before it acts' },
  { value: 'auto', label: 'Auto — runs through (agent admins only)' },
]

/**
 * Declare (or amend) one of an agent's triggers. A SCHEDULE (`cron`) fires on a
 * cadence or once; its point is the "Next runs" panel, which answers "does this
 * cron mean what I think it means?" at edit time, from the SERVER's own
 * next_slots() — instead of next Friday, when it silently doesn't fire. An
 * INBOUND-MAIL trigger fires when aligned mail from its sender (and subject)
 * reaches the agent — alarm mail, CI. A MAILBOX trigger fires for anybody's mail to one
 * of the agent's addresses, at most so often a day. Each fires with the authority of whoever
 * set it up, never more. The kind is fixed once made.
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
  const [sender, setSender] = useState(t?.sender_address ?? '')
  const [subjectPattern, setSubjectPattern] = useState(t?.subject_pattern ?? '')
  const [turnMode, setTurnMode] = useState<'' | 'manual' | 'auto'>(
    (t?.turn_mode ?? '') as '' | 'manual' | 'auto',
  )
  const cliChoices = (agentClis ?? []).length > 1 ? (agentClis ?? []) : []
  const [cli, setCli] = useState<'' | Cli>((schedule?.cli ?? '') as '' | Cli)
  const [name, setName] = useState(schedule?.name ?? '')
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
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<string[]>([])
  const [previewError, setPreviewError] = useState('')

  // The calendar opens a schedule without what its job may do: never show that as "nothing".
  const knowsAccess = !schedule || t?.job_access !== undefined
  const wantsChoices = canSetJob && (mailbox || (!mail && jobMode && knowsAccess))
  useEffect(() => {
    if (!wantsChoices) return
    let cancelled = false
    listTriggerChoices(agentSlug)
      .then((c) => { if (!cancelled) setChoices(c) })
      .catch((e: unknown) => { if (!cancelled) setError(e instanceof Error ? e.message : 'Could not load the addresses.') })
    return () => { cancelled = true }
  }, [agentSlug, wantsChoices])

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
        .catch(() => {
          if (cancelled) return
          setPreview([])
          setPreviewError('Not a valid schedule.')
        })
    }, 300)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [agentSlug, cron, tz, once, mail])

  async function onSave() {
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
    // A job sends its name and repo and no prompt; turning a job back into an ordinary
    // schedule clears them. An ordinary schedule sends neither.
    const what = !mail && jobMode
      ? { job: jobName.trim(), job_repo: jobRepo.trim(), ...(access ? { job_access: access } : {}) }
      : { prompt, ...(wasJob ? { job: '', job_repo: '' } : {}) }
    try {
      if (schedule) {
        await updateTrigger(agentSlug, schedule.id, { name, ...what, ...fields, turn_mode: turnMode, ...onCli })
      } else {
        // enabled / routing / grace_minutes / notify are omitted deliberately:
        // the server's schema owns those defaults, and restating them here would
        // fork them. Not exposed as knobs yet — a trigger you can't reason
        // about is worse than one with fewer knobs.
        await createTrigger(agentSlug, { kind, name, ...what, ...fields, turn_mode: turnMode, ...onCli })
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
        className="block w-[calc(100%-2rem)] max-w-lg bg-card p-4 shadow-xl"
      >
        <DialogTitle className="mb-3 text-sm font-medium leading-normal tracking-normal text-foreground">
          {schedule ? 'Edit trigger' : 'New trigger'}
        </DialogTitle>

        {!schedule && (
          <Segmented className="mb-3" label="Kind" value={kind} onChange={(k) => { setKind(k); if (k === 'mailbox') setTurnMode('') }}
            options={[{ value: 'cron', label: 'On a schedule' }, { value: 'inbound_mail', label: 'When mail arrives' },
              ...(canSetJob ? [{ value: 'mailbox' as const, label: 'Mail to an address' }] : [])]} />
        )}

        <label className="mb-1 block text-[11px] text-muted-foreground">Name</label>
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={mailbox ? 'Support mail' : mail ? 'AWS CloudWatch alarms' : 'Weekly manager report'}
          className="mb-3 w-full"
        />

        {!mail && canSetJob && (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">What it does</label>
            <Segmented className="mb-3" label="What it does" value={jobMode ? 'job' : 'agent'} onChange={(v) => setJobMode(v === 'job')}
              options={[{ value: 'agent', label: `Run ${who}` }, { value: 'job', label: 'Run a job (no AI)' }]} />
          </>
        )}

        {!mail && jobMode ? (
          <>
            <label htmlFor="trigger-job-repo" className="mb-1 block text-[11px] text-muted-foreground">Which repo</label>
            <input
              id="trigger-job-repo"
              value={jobRepo}
              onChange={(e) => setJobRepo(e.target.value)}
              placeholder="our-repo or owner/our-repo"
              className="mb-3 w-full font-mono"
            />
            <label htmlFor="trigger-job-name" className="mb-1 block text-[11px] text-muted-foreground">Which job</label>
            <input
              id="trigger-job-name"
              value={jobName}
              onChange={(e) => setJobName(e.target.value)}
              placeholder="sync-leads"
              className="mb-2 w-full font-mono"
            />
            <p className="mb-2 text-[11px] text-muted-foreground">
              {`Runs the job of that name from the repo's .canopy/jobs.yaml on main, on a cloud machine, using ${who}'s connections.`}
            </p>
            <p className="mb-3 text-[11px] text-muted-foreground">
              Jobs can reach the public internet, but not private addresses inside our network.
            </p>
            <p className="mb-3 text-[11px] text-muted-foreground">
              {`A name alone is a repo of ${who}'s own GitHub organisation. For any other, write owner/name.`}
            </p>
            {!knowsAccess && (
              <p className="mb-3 text-[11px] text-muted-foreground">
                What the job may do on canopy is set on the Triggers tab.
              </p>
            )}
            <JobAccessFields choices={choices} access={access ?? t?.job_access ?? { read_mail: [], run_now: [] }} setAccess={setAccess} />
          </>
        ) : (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">
              {mail && !mailbox ? 'Prompt (optional — leads the mail run’s own)' : 'Prompt'}
            </label>
            <input
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder={mail && !mailbox ? '/hal:labs-perf' : '/echo:manager-report'}
              className="mb-3 w-full font-mono"
            />
          </>
        )}

        {cliChoices.length > 0 && (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">Agent CLI</label>
            <select
              value={cli}
              onChange={(e) => setCli(e.target.value as '' | Cli)}
              className="mb-3 w-full"
              data-testid="schedule-cli"
            >
              {cliChoices.map((c, i) => (
                <option key={c} value={i === 0 ? '' : c}>
                  {cliLabel(c)}{i === 0 ? ' (default)' : ''}
                </option>
              ))}
            </select>
          </>
        )}

        {mailbox ? (
          <MailboxFields agentName={who} addresses={choices?.addresses ?? null} address={address} setAddress={setAddress} fixed={Boolean(schedule)}
                         limit={limit} setLimit={setLimit} gather={gather} setGather={setGather} />
        ) : mail ? (
          <MailFields sender={sender} setSender={setSender} subjectPattern={subjectPattern}
                      setSubjectPattern={setSubjectPattern} />
        ) : (
          <ScheduleFields once={once} setOnce={setOnce} cron={cron} setCron={setCron} tz={tz} setTz={setTz}
                          runOnceAt={runOnceAt} setRunOnceAt={setRunOnceAt} pausedUntil={pausedUntil}
                          setPausedUntil={setPausedUntil} preview={preview} previewError={previewError} />
        )}

        <label className="mb-1 block text-[11px] text-muted-foreground">Turn mode</label>
        <select
          value={turnMode}
          onChange={(e) => setTurnMode(e.target.value as '' | 'manual' | 'auto')}
          aria-label="Turn mode"
          className="mb-3 w-full"
        >
          {TURN_MODES.filter((m) => !mailbox || m.value !== 'auto').map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>

        {error && <p className="mb-3 text-[11px] text-destructive">{error}</p>}

        <div className="flex items-center justify-between">
          <div>
            {schedule && (
              <Button
                onClick={() => void onDelete()}
                variant="link-danger" size="inline" className="text-[12px]"
              >
                Delete
              </Button>
            )}
          </div>
          <div className="flex gap-2">
            <Button
              onClick={onClose}
              variant="outline" size="xs"
            >
              Cancel
            </Button>
            <Button
              disabled={
                saving ||
                !name.trim() ||
                (mailbox
                  ? !address || !prompt.trim() || !(Number(limit) >= 1) || gather === ''
                  : mail
                  ? !sender.trim()
                  : (jobMode ? !jobName.trim() || !jobRepo.trim() : !prompt.trim()) || (once && !runOnceAt))
              }
              onClick={() => void onSave()}
              size="xs"
            >
              {saving ? 'Saving…' : 'Save'}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
