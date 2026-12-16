import type { JSX } from 'react'
import { relativeAge } from '@/lib/relativeAge'

// WHAT A RUNNER IS BEHIND ON — its runner code and its canopy CLI against what
// shipped, how far and since when (`harness.runner_behind.signal`). One reading
// for the runners table and the runner page. Runner code is measured in days
// between the two commits; the canopy CLI in releases. "Since" is the heartbeat
// that first showed it, not when the release shipped.

export type BehindPart = {
  name: string
  have: string
  want: string
  since?: string | null
  days?: number | null
  releases?: number | null
  how_far?: string
}

/** The short cell text: "9 days behind", "79 releases behind", or "behind". */
export function behindShort(parts: readonly BehindPart[]): string {
  const far = parts.map((p) => p.how_far).filter(Boolean)
  return far.length ? `${far.join(', ')} behind` : 'behind'
}

/** One part as a sentence: "runner code a1b2c3 → d4e5f6, 9 days behind, since 3 days ago". */
export function behindLine(p: BehindPart, now: Date = new Date()): string {
  const far = p.how_far ? `, ${p.how_far} behind` : ''
  const since = p.since ? `, seen behind since ${relativeAge(p.since, now, { words: true, seconds: false })}` : ''
  return `${p.name} ${p.have} → ${p.want}${far}${since}`
}

/** The runner page's notice. Nothing when the box is current or unknown. */
export function RunnerBehindNotice({ parts, kind, now }: {
  parts: readonly BehindPart[] | null | undefined
  kind?: string | null
  now?: Date
}): JSX.Element | null {
  if (!parts || parts.length === 0) return null
  const cloud = kind === 'cloud'
  return (
    <div className="mb-4 rounded-lg border border-warning/50 bg-warning/5 p-3" data-testid="runner-behind">
      <p className="text-[13px] font-medium text-foreground">Behind what shipped</p>
      {parts.map((p) => (
        <p key={p.name} className="mt-1 text-[12px] text-foreground-secondary" data-testid={`runner-behind-${p.name}`}>
          {behindLine(p, now)}
        </p>
      ))}
      <p className="mt-1 text-[11px] text-muted-foreground">
        Runner code updates itself within about 30 minutes of a deploy, after any run in progress. A Refresh
        updates the canopy CLI. Still behind on canopy after {cloud ? 'a day' : 'a week'} while online, it raises an alert.
      </p>
    </div>
  )
}
