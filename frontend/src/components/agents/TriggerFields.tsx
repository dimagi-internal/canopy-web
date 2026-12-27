import { Segmented, Chip } from 'canopy-ui/ui'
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
