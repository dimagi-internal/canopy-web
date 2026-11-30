import { Loader2 } from 'lucide-react'
import type { JSX } from 'react'

import { sessionDisplay, type SessionDisplayInput } from './sessionDisplay'

// The right-hand cell of a session row, the same on /ide and Home: a spinning icon
// while it runs (with how many subagents it has working), else how long ago it last
// did something; and "+N" when messages are queued behind it. The words for all of
// it are `sessionDisplay(...).detail`, on hover.

export function SessionActivity({
  session,
  age,
  pending = false,
  testId,
}: {
  session: SessionDisplayInput
  /** How long ago it last did something ("34m"), shown when it is not running. */
  age: string
  /** A delete or transfer in flight: the row shows "…" instead. */
  pending?: boolean
  testId?: string
}): JSX.Element {
  const d = sessionDisplay(session)
  return (
    <span
      className="inline-flex items-center justify-end gap-1 text-[11px] tabular-nums"
      title={d.detail}
      data-testid={testId}
      data-tone={d.tone}
    >
      {pending ? (
        <span className="text-muted-foreground">…</span>
      ) : d.tone === 'running' ? (
        <span className="inline-flex items-center gap-0.5 text-success">
          <Loader2 className="h-3 w-3 animate-spin" aria-label="running" />
          {d.subagents > 0 && <span aria-label={`${d.subagents} subagents`}>{d.subagents}</span>}
        </span>
      ) : (
        <span className="text-muted-foreground">{age}</span>
      )}
      {d.queued > 0 && (
        <span className="text-muted-foreground" aria-label={`${d.queued} queued`}>
          +{d.queued}
        </span>
      )}
    </span>
  )
}
