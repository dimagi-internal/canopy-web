import { useState, type JSX } from 'react'

import { Button, Chip } from 'canopy-ui/ui'
import { type BackingStance, type ProjectBackingOut } from '@/api/agents'

import { STANCE_WORDS } from './stance'
import { ApiError } from '@/api/problem'

// SAY WHERE YOU STAND — any member, as themself, on a proposed project or a
// proposed task (the caller wires `save` / `withdraw` to the right routes).
// Backing is a signal, never a gate: it starts nothing (that is the decision's). "Back it" is one
// click; "with changes" and "pass" take one line saying what or why, because a
// bare "no" teaches the agent nothing.

const CHOICES: { stance: BackingStance; label: string }[] = [
  { stance: 'backs', label: 'Back it' },
  { stance: 'backs_with_changes', label: 'Back with changes' },
  { stance: 'passes', label: 'Pass' },
]

export function BackingControl({
  save,
  withdraw,
  mine,
  onChanged,
}: {
  /** Record the reader's stance (replacing their earlier one). */
  save: (stance: BackingStance, line: string) => Promise<unknown>
  /** Withdraw the reader's own backing. */
  withdraw: () => Promise<unknown>
  /** The reader's own backing, if they gave one. */
  mine: ProjectBackingOut | undefined
  onChanged: () => void
}): JSX.Element {
  const [picked, setPicked] = useState<BackingStance | null>(null)
  const [line, setLine] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const run = (work: Promise<unknown>) => {
    setBusy(true)
    setError(null)
    void work
      .then(() => {
        setPicked(null)
        setLine('')
        onChanged()
      })
      .catch((err: unknown) =>
        setError(err instanceof ApiError && err.detail ? err.detail : 'Could not save that'),
      )
      .finally(() => setBusy(false))
  }
  const send = (stance: BackingStance) => run(save(stance, line.trim()))

  return (
    <div className="space-y-2" data-backing-control>
      <div className="flex flex-wrap items-center gap-1.5">
        {mine && !mine.stale && (
          <span className="mr-1 text-[12px] text-muted-foreground">You {STANCE_WORDS[mine.stance]}.</span>
        )}
        {CHOICES.map((c) => (
          <Chip
            key={c.stance}
            disabled={busy}
            pressed={picked === c.stance}
            onPressedChange={() => (c.stance === 'backs' ? send('backs') : setPicked(c.stance))}
          >
            {c.label}
          </Chip>
        ))}
        {mine && (
          <Button
            disabled={busy}
            onClick={() => run(withdraw())}
            variant="link-muted" size="inline" className="text-[12px] px-1"
          >
            Withdraw
          </Button>
        )}
      </div>
      {picked && picked !== 'backs' && (
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            if (line.trim()) send(picked)
          }}
        >
          <input
            aria-label={picked === 'passes' ? 'Why you pass' : 'What you would change'}
            value={line}
            maxLength={280}
            onChange={(e) => setLine(e.target.value)}
            placeholder={picked === 'passes' ? 'Why you pass, in one line' : 'What you would change, in one line'}
            className="flex-1 sm:min-w-64"
          />
          <Button
            type="submit"
            disabled={busy || !line.trim()}
            size="sm"
          >
            Save
          </Button>
        </form>
      )}
      {error && <p className="text-[12px] text-destructive">{error}</p>}
    </div>
  )
}
