import type { JSX } from 'react'
import type { Alert } from '@/api/alerts'

/** The alerts that are the viewer's to act on now, by the server's one rule
 *  (`alerts.needs_you`); what an agent or someone else has is not counted. */
export function alertsNeedingYou(alerts: readonly Alert[] | undefined): number {
  return alerts?.filter((a) => a.needs_you === 'now').length ?? 0
}

/** The one line the Feed gives problems: a fleet hold, or alerts that need YOU now.
 *  Nothing else: board tasks and other alerts are Home's to list. */
export function FeedAlertLine({ held, count, onRunners, onHome }: {
  held: boolean
  count: number
  onRunners: () => void
  onHome: () => void
}): JSX.Element | null {
  if (!held && count === 0) return null
  return (
    <button
      type="button"
      role="alert"
      onClick={held ? onRunners : onHome}
      data-testid="feed-fleet-alert"
      className="flex min-h-11 items-center rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-left text-[13px] font-medium text-warning hover:bg-warning/15 sm:min-h-0"
    >
      {held
        ? '⏸ Fleet on hold — no runner starts anything. View runners →'
        : `⚠ ${count} alert${count === 1 ? ' needs' : 's need'} you. See on Home →`}
    </button>
  )
}
