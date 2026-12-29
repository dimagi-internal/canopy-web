import { Segmented, Chip } from 'canopy-ui/ui'
import type { JobAccess, TriggerChoices } from '@/api/triggers'
import { PRESETS, tomorrowNineAm } from './triggerTime'

// The two halves of the trigger form that differ by kind: a schedule's When and its next-runs preview, and a mail trigger's sender and subject. The form, its state and its save are `TriggerEditor`.

export function MailFields({ sender, setSender, subjectPattern, setSubjectPattern }: {
  sender: string
  setSender: (v: string) => void
  subjectPattern: string
  setSubjectPattern: (v: string) => void
}) {
  return (
    <>
        <label className="mb-1 block text-[11px] text-muted-foreground">From (sender address)</label>
        <input
          value={sender}
          onChange={(e) => setSender(e.target.value)}
          placeholder="no-reply@sns.amazonaws.com"
          className="mb-3 w-full font-mono"
        />
        <label className="mb-1 block text-[11px] text-muted-foreground">
          Subject matches (a regular expression; blank = any)
        </label>
        <input
          value={subjectPattern}
          onChange={(e) => setSubjectPattern(e.target.value)}
          placeholder='^(ALARM|OK): "labs-'
          className="mb-2 w-full font-mono"
        />
        <p className="mb-3 text-[11px] text-muted-foreground">
          Fires only for mail that proves it is from this address (DMARC, or DKIM signed by its
          domain). Only an admin of the agent can set this up, and it acts with your authority.
        </p>
    </>
  )
}

/** Mail to one of the agent's own addresses, from anybody. */
export function MailboxFields({ agentName, addresses, address, setAddress, fixed, limit, setLimit, gather, setGather }: {
  agentName: string
  /** The addresses it can be; null while they load. */
  addresses: readonly string[] | null
  address: string
  setAddress: (v: string) => void
  /** A trigger keeps its address: another address is another trigger. */
  fixed: boolean
  limit: string
  setLimit: (v: string) => void
  gather: string
  setGather: (v: string) => void
}) {
  const choices = addresses && address && !addresses.includes(address) ? [address, ...addresses] : (addresses ?? [])
  return (
    <>
      <label htmlFor="trigger-mailbox" className="mb-1 block text-[11px] text-muted-foreground">Mail to</label>
      <select id="trigger-mailbox" value={address} disabled={fixed} onChange={(e) => setAddress(e.target.value)} className="mb-3 w-full">
        <option value="">Choose an address</option>
        {choices.map((a) => <option key={a} value={a}>{a}</option>)}
      </select>
      {addresses?.length === 0 && (
        <p className="mb-3 text-[11px] text-warning">{`${agentName} has no address that canopy hosts yet.`}</p>
      )}
      <div className="mb-2 flex gap-3">
        <label className="flex-1 text-[11px] text-muted-foreground">
          At most this many runs in 24 hours
          <input type="number" min={1} max={100} value={limit} onChange={(e) => setLimit(e.target.value)}
            className="mt-1 w-full" />
        </label>
        <label className="flex-1 text-[11px] text-muted-foreground">
          Minutes to wait for more mail first
          <input type="number" min={0} max={1440} value={gather} onChange={(e) => setGather(e.target.value)}
            className="mt-1 w-full" />
        </label>
      </div>
      <p className="mb-2 text-[11px] text-muted-foreground">
        {`Anybody can write to this address, and all new mail there starts a run with the prompt above, instead of a run of the sender's own. The sender gets no rights. ${agentName} acts with your authority and reads what strangers wrote, so keep it on Manual unless you accept that it answers them by itself.`}
      </p>
      <p className="mb-3 text-[11px] text-muted-foreground">
        Mail over the limit is kept and goes to the next run, and an alert says so. Spam, bounces and automatic replies
        start nothing. Only an admin of the agent can set this up.
      </p>
    </>
  )
}

/** What a plain job may do on canopy while it runs. Nothing is ticked unless an admin ticks it. */
export function JobAccessFields({ choices, access, setAccess }: {
  choices: TriggerChoices | null
  access: JobAccess
  setAccess: (v: JobAccess) => void
}) {
  const mail = access.read_mail ?? []
  const runs = access.run_now ?? []
  const flip = <T,>(list: readonly T[], one: T): T[] => list.includes(one) ? list.filter((x) => x !== one) : [...list, one]
  if (!choices || (!choices.addresses.length && !choices.schedules.length)) return null
  return (
    <fieldset className="mb-3 rounded border border-border px-2 py-1.5">
      <legend className="px-1 text-[11px] text-muted-foreground">What the job may do on canopy</legend>
      {choices.addresses.map((a) => (
        <label key={a} className="flex items-center gap-2 text-[12px] text-foreground-secondary">
          <input type="checkbox" checked={mail.includes(a)}
            onChange={() => setAccess({ read_mail: flip(mail, a), run_now: runs })} />
          {`Read all mail sent to and from ${a}`}
        </label>
      ))}
      {choices.schedules.map((s) => (
        <label key={s.id} className="flex items-center gap-2 text-[12px] text-foreground-secondary">
          <input type="checkbox" checked={runs.includes(s.id)}
            onChange={() => setAccess({ read_mail: mail, run_now: flip(runs, s.id) })} />
          {`Start “${s.name}”, even when it is switched off`}
        </label>
      ))}
      <p className="mt-1 text-[11px] text-muted-foreground">
        Only what is ticked, only while the job runs. Whoever can merge to the repo&apos;s main branch decides what the
        job does with it.
      </p>
    </fieldset>
  )
}

export function ScheduleFields({
  once, setOnce, cron, setCron, tz, setTz, runOnceAt, setRunOnceAt, pausedUntil, setPausedUntil, preview,
  previewError,
}: {
  once: boolean
  setOnce: (v: boolean) => void
  cron: string
  setCron: (v: string) => void
  tz: string
  setTz: (v: string) => void
  runOnceAt: string
  setRunOnceAt: (v: string) => void
  pausedUntil: string
  setPausedUntil: (v: string) => void
  preview: string[]
  previewError: string
}) {
  return (
    <>
        <label className="mb-1 block text-[11px] text-muted-foreground">When</label>
        <Segmented className="mb-2" label="Repeat" value={once ? 'once' : 'repeats'} onChange={(v) => setOnce(v === 'once')}
          options={[{ value: 'repeats', label: 'Repeats' }, { value: 'once', label: 'Once' }]} />
        {!once && (
          <div className="mb-2 flex flex-wrap gap-1">
            {PRESETS.map((p) => (
              <Chip key={p.cron} pressed={cron === p.cron} onPressedChange={() => setCron(p.cron)}>
                {p.label}
              </Chip>
            ))}
          </div>
        )}
        <div className="mb-3 flex gap-2">
          {once ? (
            <input
              type="datetime-local"
              value={runOnceAt}
              onChange={(e) => setRunOnceAt(e.target.value)}
              aria-label="Run once at"
              className="w-52"
            />
          ) : (
            <input
              value={cron}
              onChange={(e) => setCron(e.target.value)}
              aria-label="Cron expression"
              className="w-40 font-mono"
            />
          )}
          <input
            value={tz}
            onChange={(e) => setTz(e.target.value)}
            aria-label="Timezone"
            className="flex-1"
          />
        </div>

        {!once && (
          <>
            <label htmlFor="trigger-paused-until" className="mb-1 block text-[11px] text-muted-foreground">
              Paused until (optional)
            </label>
            <input
              id="trigger-paused-until"
              type="date"
              min={tomorrowNineAm().slice(0, 10)}
              value={pausedUntil}
              onChange={(e) => setPausedUntil(e.target.value)}
              className="mb-3 w-40"
            />
          </>
        )}

        <div className="mb-3 rounded border border-border bg-muted/40 px-2 py-1.5">
          <p className="mb-0.5 text-[11px] text-muted-foreground">{once ? 'Runs once' : 'Next runs'}</p>
          {once ? (
            <p className="text-[11px] text-foreground-secondary">
              {runOnceAt ? `${runOnceAt.replace('T', ' ')} ${tz} — then it turns itself off` : '—'}
            </p>
          ) : previewError ? (
            <p className="text-[11px] text-destructive">{previewError}</p>
          ) : pausedUntil ? (
            <p className="text-[11px] text-foreground-secondary">
              None before {pausedUntil}. Then it starts again by itself, at its usual times.
            </p>
          ) : preview.length === 0 ? (
            <p className="text-[11px] text-foreground-subtle">—</p>
          ) : (
            <ul className="text-[11px] text-foreground-secondary">
              {preview.map((iso) => (
                <li key={iso}>
                  {new Date(iso).toLocaleString(undefined, {
                    weekday: 'short',
                    month: 'short',
                    day: 'numeric',
                    hour: '2-digit',
                    minute: '2-digit',
                  })}
                </li>
              ))}
            </ul>
          )}
        </div>
    </>
  )
}
