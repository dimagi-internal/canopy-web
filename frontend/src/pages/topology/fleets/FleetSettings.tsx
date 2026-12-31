import { useState, type FormEvent, type JSX, type ReactNode } from 'react'
import { Button, Input } from 'canopy-ui/ui'

import { setFleetRotation, setFleetSize, type RunnerFleetOut } from '@/api/runnerFleets'
import { hoursWords, limitWords } from './fleetWords'

function Row({ label, hint, children }: { label: string; hint: string; children: ReactNode }): JSX.Element {
  return (
    <div className="flex flex-wrap items-center gap-x-6 gap-y-1 border-b border-border py-2.5 last:border-b-0">
      <div className="min-w-0 flex-1 basis-64">
        <div className="text-[13px] text-foreground">{label}</div>
        <div className="text-[12px] text-muted-foreground">{hint}</div>
      </div>
      <div className="text-[13px] text-foreground-secondary">{children}</div>
    </div>
  )
}

const whole = (s: string): number | null => (/^\d+$/.test(s.trim()) ? Number(s) : null)

type Draft = { min: string; max: string; hours: string; minutes: string }

const draftOf = (f: RunnerFleetOut): Draft => ({
  min: String(f.min_members), max: String(f.max_members),
  hours: f.rotate_after_hours ? String(f.rotate_after_hours) : '', minutes: String(f.drain_minutes ?? 30),
})

/** What is wrong with a draft, in the order of the fields; "" when it can be saved. */
function wrong(d: Draft): string {
  const [min, max, hours, minutes] = [d.min, d.max, d.hours, d.minutes].map(whole)
  if (min === null || max === null || min < 1 || max > 50 || min > max) return 'Keep between 1 and 50 machines, the least not above the most.'
  if (d.hours.trim() && (hours === null || hours < 1 || hours > 2160)) return 'Replace after 1 to 2160 hours, or leave it empty.'
  if (minutes === null || minutes > 10_080) return 'Give running work 0 to 10080 minutes.'
  return ''
}

/** How many machines, and when one is replaced: read as sentences, edited together. How many is
 *  its owner's alone; whoever else reads this page is an admin of the fleet, who sets the rest. */
export function FleetSettings({ fleet, onSaved }: { fleet: RunnerFleetOut; onSaved: (f: RunnerFleetOut) => void }): JSX.Element {
  const [draft, setDraft] = useState<Draft | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function save(e: FormEvent) {
    e.preventDefault()
    if (!draft) return
    const problem = wrong(draft)
    if (problem) return setError(problem)
    setBusy(true)
    setError('')
    try {
      const size = { min_members: Number(draft.min), max_members: Number(draft.max) }
      if (size.min_members !== fleet.min_members || size.max_members !== fleet.max_members) {
        onSaved(await setFleetSize(fleet.id, size))
      }
      onSaved(await setFleetRotation(fleet.id, {
        rotate_after_hours: draft.hours.trim() ? Number(draft.hours) : null, drain_minutes: Number(draft.minutes),
      }))
      setDraft(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save')
    } finally {
      setBusy(false)
    }
  }

  const field = (key: keyof Draft, label: string, placeholder?: string) => (
    <Input
      aria-label={label} inputMode="numeric" className="w-20 text-right" placeholder={placeholder}
      value={draft?.[key] ?? ''} onChange={(e) => setDraft((d) => d && { ...d, [key]: e.target.value })}
    />
  )

  return (
    <form onSubmit={(e) => void save(e)} data-testid="fleet-settings">
      <div className="mb-1 flex items-center justify-between gap-3">
        <h3 className="text-[15px] font-semibold text-foreground">Size and replacement</h3>
        {!draft && fleet.status === 'active' && (
          <Button type="button" size="sm" variant="outline" onClick={() => { setError(''); setDraft(draftOf(fleet)) }}>Edit</Button>
        )}
      </div>
      <Row label="Machines running" hint="Canopy starts one when work waits, and removes one when it is not needed.">
        {draft && fleet.can_manage
          ? <span className="flex items-center gap-2">{field('min', 'Fewest machines')} to {field('max', 'Most machines')}</span>
          : `${fleet.min_members} to ${fleet.max_members}`}
      </Row>
      <Row label="Replace a machine after" hint="One at a time. The new machine is ready before any session moves to it.">
        {draft
          ? <span className="flex items-center gap-2">{field('hours', 'Replace after, in hours', 'never')} hours</span>
          : fleet.rotate_after_hours ? hoursWords(fleet.rotate_after_hours) : 'Only when you ask'}
      </Row>
      <Row label="Time for running work to finish" hint="Then it is stopped, and carries on where it moved. 0 is no limit.">
        {draft
          ? <span className="flex items-center gap-2">{field('minutes', 'Time limit, in minutes')} minutes</span>
          : limitWords(fleet.drain_minutes ?? 30)}
      </Row>
      <Row label="When a machine is not needed" hint="A used machine is never stopped and kept.">Delete it and its disk</Row>
      <Row label="If a session cannot move" hint="Nothing is deleted while work is still on it.">Keep the machine and tell you</Row>
      {error && <p role="alert" className="mt-2 text-[13px] text-destructive">{error}</p>}
      {draft && (
        <div className="mt-3 flex gap-2">
          <Button type="submit" size="sm" disabled={busy}>{busy ? 'Saving…' : 'Save'}</Button>
          <Button type="button" size="sm" variant="ghost" onClick={() => setDraft(null)}>Cancel</Button>
        </div>
      )}
    </form>
  )
}
