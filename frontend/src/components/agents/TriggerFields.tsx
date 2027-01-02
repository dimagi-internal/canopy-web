import { Chip, Field, Input, Segmented } from 'canopy-ui/ui'
import type { JobAccess, TriggerChoices, TriggerKind } from '@/api/triggers'
import { PRESETS, tomorrowNineAm } from './triggerTime'

// The parts of the trigger form that differ by kind. The form, its state and its save are `TriggerEditor`.

const NOTE = 'text-[12px] text-muted-foreground'

/** What starts it. Fixed once the trigger is made. */
export function KindField({ agentName, value, onChange }: {
  agentName: string
  value: TriggerKind
  onChange: (v: TriggerKind) => void
}) {
  const kinds: { value: TriggerKind; label: string; says: string }[] = [
    { value: 'cron', label: 'On a schedule', says: 'At set times, or once.' },
    { value: 'inbound_mail', label: 'Mail from one sender', says: 'An alarm or another system that always writes from the same address.' },
    { value: 'mailbox', label: 'Mail to one address', says: `Anybody who writes to an address of ${agentName}'s, like support@.` },
  ]
  return (
    <fieldset className="mb-4">
      <legend className="mb-1.5 text-[13px] font-medium text-foreground">What starts it</legend>
      <div className="grid gap-2 sm:grid-cols-3">
        {kinds.map((k) => (
          <label key={k.value} className={`flex min-h-11 cursor-pointer items-start gap-2 rounded-md border p-2 text-[13px] text-foreground ${
            value === k.value ? 'border-primary bg-muted' : 'border-border hover:bg-muted'}`}>
            <input type="radio" name="trigger-kind" value={k.value} checked={value === k.value}
              onChange={() => onChange(k.value)} className="mt-0.5 size-4 shrink-0"
              aria-labelledby={`trigger-kind-${k.value}`} aria-describedby={`trigger-kind-says-${k.value}`} />
            <span>
              <span id={`trigger-kind-${k.value}`}>{k.label}</span>
              <span id={`trigger-kind-says-${k.value}`} className={`block ${NOTE}`}>{k.says}</span>
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  )
}

export function MailFields({ sender, setSender, subjectPattern, setSubjectPattern, senderError }: {
  sender: string
  setSender: (v: string) => void
  subjectPattern: string
  setSubjectPattern: (v: string) => void
  senderError?: string
}) {
  return (
    <>
      <Field className="mb-4" label="Sender's address" error={senderError}
        hint="For example: no-reply@sns.amazonaws.com. Mail counts only when it proves it is from this address (DMARC, or DKIM signed by its domain).">
        <Input value={sender} onChange={(e) => setSender(e.target.value)} className="font-mono" />
      </Field>
      <Field className="mb-4" label="Only when the subject matches" optional
        hint={'A regular expression, for example: ^ALARM. Leave it empty for any subject.'}>
        <Input value={subjectPattern} onChange={(e) => setSubjectPattern(e.target.value)} className="font-mono" />
      </Field>
    </>
  )
}

/** Which of the agent's own addresses. A trigger keeps its address: another address is another trigger. */
export function AddressField({ agentName, choices, address, setAddress, fixed, error }: {
  agentName: string
  /** null while they load. */
  choices: TriggerChoices | null
  address: string
  setAddress: (v: string) => void
  fixed: boolean
  error?: string
}) {
  const all = choices?.addresses ?? []
  const addresses = address && !all.includes(address) ? [address, ...all] : all
  const taken = fixed ? [] : (choices?.addresses_in_use ?? [])
  return (
    <>
      <Field className="mb-4" label="Address" error={error} hint={
        <>
          {`Anybody can write here. New mail starts ${agentName} with the instructions below. Mail you send there yourself is treated like anybody else's, not as a request from you.`}
          {!fixed && <span className="mt-1 block">Mail that arrived before you save this is not picked up.</span>}
        </>}>
        <select value={address} disabled={fixed} onChange={(e) => setAddress(e.target.value)} className="w-full">
          <option value="">Choose an address</option>
          {addresses.map((a) => (
            <option key={a} value={a} disabled={taken.includes(a)}>
              {taken.includes(a) ? `${a} (has a trigger already)` : a}
            </option>
          ))}
        </select>
      </Field>
      {!fixed && choices?.addresses.length === 0 && (
        <p className="-mt-2 mb-4 text-[12px] text-warning">
          {`${agentName} has no address that canopy hosts yet. A workspace admin adds one in the workspace's Settings, under Email.`}
        </p>
      )}
    </>
  )
}

export function LimitFields({ limit, setLimit, limitError, gather, setGather, gatherError }: {
  limit: string
  setLimit: (v: string) => void
  limitError?: string
  gather: string
  setGather: (v: string) => void
  gatherError?: string
}) {
  return (
    <div className="mb-4 grid gap-4 sm:grid-cols-2">
      <Field label="Most runs in 24 hours" error={limitError} hint="One run can answer several messages. Mail over the limit waits for the next run, and you get an alert.">
        <Input type="number" min={1} max={100} value={limit} onChange={(e) => setLimit(e.target.value)} />
      </Field>
      <Field label="Wait for more mail (minutes)" error={gatherError} hint="Mail that comes close together goes into one run.">
        <Input type="number" min={0} max={1440} value={gather} onChange={(e) => setGather(e.target.value)} />
      </Field>
    </div>
  )
}

const CLOSING: { value: string; closes: boolean | null; label: string; says: string }[] = [
  { value: 'auto', closes: null, label: 'Canopy decides', says: 'A run that asks a person first stays open until it has been quiet for days.' },
  { value: 'on', closes: true, label: 'When its work is finished', says: 'A run that asks something stays open. You can still read and reopen a closed one.' },
  { value: 'off', closes: false, label: 'Only when a person closes it', says: 'A finished run stays open until somebody closes it.' },
]

/** Whether each run's session closes itself: the same three choices a session's own info shows. */
export function ClosingField({ value, onChange }: { value: boolean | null; onChange: (v: boolean | null) => void }) {
  const current = CLOSING.find((c) => c.closes === value) ?? CLOSING[0]
  return (
    <Field className="mb-4" label="Each run closes itself" hint={current.says}>
      <select value={current.value} className="w-full"
        onChange={(e) => onChange((CLOSING.find((c) => c.value === e.target.value) ?? CLOSING[0]).closes)}>
        {CLOSING.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
      </select>
    </Field>
  )
}

/** What a new run does with the earlier ones that are over. One still going is always taken over, and the hint says so. */
export function PreviousRunsField({ value, onChange }: { value: boolean; onChange: (v: boolean) => void }) {
  return (
    <Field className="mb-4" label="When a new run starts"
      hint={`${value ? 'One that asks something, or that somebody wrote in, stays open. ' : ''}A run that is still going is stopped and closed, and the new one takes over from it.`}>
      <select value={value ? 'close' : 'leave'} className="w-full" onChange={(e) => onChange(e.target.value === 'close')}>
        <option value="leave">Leave earlier finished runs open</option>
        <option value="close">Close earlier finished runs</option>
      </select>
    </Field>
  )
}

/** What a job may do now, in one line. */
function accessSummary(mail: readonly string[], runs: readonly number[], choices: TriggerChoices): string {
  const names = runs.map((id) => choices.schedules.find((s) => s.id === id)?.name).filter((n) => n !== undefined)
  const list = (all: readonly string[]) => all.length > 2 ? `${all.slice(0, 2).join(', ')} and ${all.length - 2} more` : all.join(' and ')
  const parts = [mail.length > 0 && `read ${list(mail)}`, names.length > 0 && `start ${list(names)}`].filter(Boolean).join(', ')
  return parts ? parts.charAt(0).toUpperCase() + parts.slice(1) : 'Nothing'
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
  const row = 'flex min-h-11 items-center gap-2 text-[13px] text-foreground-secondary sm:min-h-6'
  return (
    <details className="mb-4 rounded border border-border">
      <summary className="cursor-pointer px-3 py-2 text-[13px] text-foreground">
        <span className="font-medium">What the job may do on canopy:</span>{' '}
        <span className="text-foreground-secondary">{accessSummary(mail, runs, choices)}</span>
      </summary>
      <div className="border-t border-border px-3 py-2">
        <p className={`mb-3 ${NOTE}`}>
          Only what is ticked, only while the job runs. Whoever can merge to the repo&apos;s main branch decides what the
          job does with it.
        </p>
        {choices.addresses.length > 0 && (
          <fieldset className="mb-3">
            <legend className="mb-1 text-[13px] font-medium text-foreground">Mail it may read</legend>
            <p className={NOTE}>All mail sent to and from the address.</p>
            {choices.addresses.map((a) => (
              <label key={a} className={row}>
                <input type="checkbox" className="size-4 shrink-0" checked={mail.includes(a)}
                  onChange={() => setAccess({ read_mail: flip(mail, a), run_now: runs })} />
                {a}
              </label>
            ))}
          </fieldset>
        )}
        {choices.schedules.length > 0 && (
          <fieldset>
            <legend className="mb-1 text-[13px] font-medium text-foreground">Triggers it may start, even when they are switched off</legend>
            {choices.schedules.map((s) => (
              <label key={s.id} className={row}>
                <input type="checkbox" className="size-4 shrink-0" checked={runs.includes(s.id)}
                  onChange={() => setAccess({ read_mail: mail, run_now: flip(runs, s.id) })} />
                {s.name}
              </label>
            ))}
          </fieldset>
        )}
      </div>
    </details>
  )
}

export function ScheduleFields({
  once, setOnce, cron, setCron, cronError, tz, setTz, tzError, runOnceAt, setRunOnceAt, runOnceError, pausedUntil,
  setPausedUntil, preview, previewError,
}: {
  once: boolean
  setOnce: (v: boolean) => void
  cron: string
  setCron: (v: string) => void
  cronError?: string
  tz: string
  setTz: (v: string) => void
  tzError?: string
  runOnceAt: string
  setRunOnceAt: (v: string) => void
  runOnceError?: string
  pausedUntil: string
  setPausedUntil: (v: string) => void
  preview: string[]
  previewError: string
}) {
  return (
    <fieldset className="mb-4">
      <legend className="mb-1.5 text-[13px] font-medium text-foreground">When</legend>
      <Segmented className="mb-2" label="Repeat" value={once ? 'once' : 'repeats'} onChange={(v) => setOnce(v === 'once')}
        options={[{ value: 'repeats', label: 'Repeats' }, { value: 'once', label: 'Once' }]} />
      {!once && (
        <div className="mb-3 flex flex-wrap gap-1">
          {PRESETS.map((p) => (
            <Chip key={p.cron} pressed={cron === p.cron} onPressedChange={() => setCron(p.cron)}>
              {p.label}
            </Chip>
          ))}
        </div>
      )}
      <div className="mb-3 grid gap-3 sm:grid-cols-2">
        {once ? (
          <Field label="Run once at" error={runOnceError}>
            <Input type="datetime-local" value={runOnceAt} onChange={(e) => setRunOnceAt(e.target.value)} />
          </Field>
        ) : (
          <Field label="Cron expression" error={cronError} hint="Minute, hour, day of the month, month, day of the week.">
            <Input value={cron} onChange={(e) => setCron(e.target.value)} className="font-mono" />
          </Field>
        )}
        <Field label="Timezone" error={tzError} hint="For example: Europe/London">
          <Input value={tz} onChange={(e) => setTz(e.target.value)} />
        </Field>
      </div>

      <div className="mb-3 rounded border border-border bg-muted/40 px-2 py-1.5 text-[12px]">
        <p className="mb-0.5 text-muted-foreground">{once ? 'Runs once' : 'Next runs'}</p>
        {once ? (
          <p className="text-foreground-secondary">
            {runOnceAt ? `${runOnceAt.replace('T', ' ')} ${tz} — then it turns itself off` : '—'}
          </p>
        ) : previewError ? (
          <p role="alert" className="text-destructive">{previewError}</p>
        ) : pausedUntil ? (
          <p className="text-foreground-secondary">
            None before {pausedUntil}. Then it starts again by itself, at its usual times.
          </p>
        ) : preview.length === 0 ? (
          <p className="text-foreground-subtle">—</p>
        ) : (
          <ul className="text-foreground-secondary">
            {preview.map((iso) => (
              <li key={iso}>
                {new Date(iso).toLocaleString(undefined, {
                  weekday: 'short',
                  month: 'short',
                  day: 'numeric',
                  hour: '2-digit',
                  minute: '2-digit',
                  hourCycle: 'h23',
                })}
              </li>
            ))}
          </ul>
        )}
      </div>

      {!once && (
        <Field label="Paused until" optional>
          <Input type="date" min={tomorrowNineAm().slice(0, 10)} value={pausedUntil}
            onChange={(e) => setPausedUntil(e.target.value)} className="w-40" />
        </Field>
      )}
    </fieldset>
  )
}
