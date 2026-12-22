import { useEffect, useState } from 'react'
import { Dialog, DialogContent, DialogTitle } from 'canopy-ui/ui'
import type { Schedule } from '@/api/schedules'
import { previewCron } from '@/api/schedules'
import type { Trigger, TriggerKind } from '@/api/triggers'
import { createTrigger, deleteTrigger, updateTrigger } from '@/api/triggers'
import { cliLabel, type Cli } from '@/lib/clis'
import { MailFields, ScheduleFields } from './TriggerFields'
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
 * reaches the agent — alarm mail, CI. Either fires with the authority of whoever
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
  const [kind, setKind] = useState<TriggerKind>(t?.kind === 'inbound_mail' ? 'inbound_mail' : 'cron')
  const mail = kind === 'inbound_mail'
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
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<string[]>([])
  const [previewError, setPreviewError] = useState('')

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
    const fields = mail
      ? { sender_address: sender.trim(), subject_pattern: subjectPattern }
      : { ...(once ? { run_once_at: runOnceAt } : { cron }), timezone: tz }
    const onCli = cliChoices.length > 0 ? { cli } : {}
    // A job sends its name and repo and no prompt; turning a job back into an ordinary
    // schedule clears them. An ordinary schedule sends neither.
    const what = !mail && jobMode
      ? { job: jobName.trim(), job_repo: jobRepo.trim() }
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
    // Destructive + no undo, and it sits one row away from Cancel/Save.
    // window.confirm is the repo's idiom for this (NarrativeLanding and
    // RunPackage gate deletes the same way).
    if (
      !window.confirm(
        `Delete the trigger "${schedule.name}"?\n\nIt will stop starting runs. This cannot be undone.`,
      )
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
            <button
              type="button"
              onClick={onClose}
              className="rounded border border-input px-3 py-1 text-[11px] text-foreground-secondary hover:bg-muted"
            >
              Close
            </button>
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
          <div className="mb-3 flex gap-1" role="group" aria-label="Kind">
            {[
              { label: 'On a schedule', value: 'cron' as const },
              { label: 'When mail arrives', value: 'inbound_mail' as const },
            ].map((k) => (
              <button
                key={k.value}
                type="button"
                aria-pressed={kind === k.value}
                onClick={() => setKind(k.value)}
                className={`rounded border px-2 py-0.5 text-[11px] ${
                  kind === k.value
                    ? 'border-primary text-primary'
                    : 'border-input text-foreground-secondary hover:bg-muted'
                }`}
              >
                {k.label}
              </button>
            ))}
          </div>
        )}

        <label className="mb-1 block text-[11px] text-muted-foreground">Name</label>
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={mail ? 'AWS CloudWatch alarms' : 'Weekly manager report'}
          className="mb-3 w-full rounded border border-input bg-background px-2 py-1 text-[13px] text-foreground"
        />

        {!mail && canSetJob && (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">What it does</label>
            <div className="mb-3 flex gap-1" role="group" aria-label="What it does">
              {[
                { label: `Run ${who}`, job: false },
                { label: 'Run a job (no AI)', job: true },
              ].map((c) => (
                <button
                  key={c.label}
                  type="button"
                  aria-pressed={jobMode === c.job}
                  onClick={() => setJobMode(c.job)}
                  className={`rounded border px-2 py-0.5 text-[11px] ${
                    jobMode === c.job
                      ? 'border-primary text-primary'
                      : 'border-input text-foreground-secondary hover:bg-muted'
                  }`}
                >
                  {c.label}
                </button>
              ))}
            </div>
          </>
        )}

        {!mail && jobMode ? (
          <>
            <label htmlFor="trigger-job-repo" className="mb-1 block text-[11px] text-muted-foreground">Which repo</label>
            <input
              id="trigger-job-repo"
              value={jobRepo}
              onChange={(e) => setJobRepo(e.target.value)}
              placeholder="canopy-salesforce"
              className="mb-3 w-full rounded border border-input bg-background px-2 py-1 font-mono text-[13px] text-foreground"
            />
            <label htmlFor="trigger-job-name" className="mb-1 block text-[11px] text-muted-foreground">Which job</label>
            <input
              id="trigger-job-name"
              value={jobName}
              onChange={(e) => setJobName(e.target.value)}
              placeholder="sync-leads"
              className="mb-2 w-full rounded border border-input bg-background px-2 py-1 font-mono text-[13px] text-foreground"
            />
            <p className="mb-2 text-[11px] text-muted-foreground">
              {`Runs the job of that name from the repo's .canopy/jobs.yaml on main, on a cloud machine, using ${who}'s connections.`}
            </p>
            <p className="mb-3 text-[11px] text-muted-foreground">
              Jobs can reach the public internet, but not private addresses inside our network.
            </p>
          </>
        ) : (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">
              {mail ? 'Prompt (optional — leads the mail run’s own)' : 'Prompt'}
            </label>
            <input
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder={mail ? '/hal:labs-perf' : '/echo:manager-report'}
              className="mb-3 w-full rounded border border-input bg-background px-2 py-1 font-mono text-[13px] text-foreground"
            />
          </>
        )}

        {cliChoices.length > 0 && (
          <>
            <label className="mb-1 block text-[11px] text-muted-foreground">Agent CLI</label>
            <select
              value={cli}
              onChange={(e) => setCli(e.target.value as '' | Cli)}
              className="mb-3 w-full rounded border border-input bg-background px-2 py-1 text-[13px] text-foreground"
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

        {mail ? (
          <MailFields sender={sender} setSender={setSender} subjectPattern={subjectPattern}
                      setSubjectPattern={setSubjectPattern} />
        ) : (
          <ScheduleFields once={once} setOnce={setOnce} cron={cron} setCron={setCron} tz={tz} setTz={setTz}
                          runOnceAt={runOnceAt} setRunOnceAt={setRunOnceAt} preview={preview}
                          previewError={previewError} />
        )}

        <label className="mb-1 block text-[11px] text-muted-foreground">Turn mode</label>
        <select
          value={turnMode}
          onChange={(e) => setTurnMode(e.target.value as '' | 'manual' | 'auto')}
          aria-label="Turn mode"
          className="mb-3 w-full rounded border border-input bg-background px-2 py-1 text-[13px] text-foreground"
        >
          {TURN_MODES.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>

        {error && <p className="mb-3 text-[11px] text-destructive">{error}</p>}

        <div className="flex items-center justify-between">
          <div>
            {schedule && (
              <button
                type="button"
                onClick={() => void onDelete()}
                className="text-[11px] text-destructive hover:underline"
              >
                Delete
              </button>
            )}
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded border border-input px-3 py-1 text-[11px] text-foreground-secondary hover:bg-muted"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={
                saving ||
                !name.trim() ||
                (mail
                  ? !sender.trim()
                  : (jobMode ? !jobName.trim() || !jobRepo.trim() : !prompt.trim()) || (once && !runOnceAt))
              }
              onClick={() => void onSave()}
              className="rounded bg-primary px-3 py-1 text-[11px] text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
            >
              {saving ? 'Saving…' : 'Save'}
            </button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
