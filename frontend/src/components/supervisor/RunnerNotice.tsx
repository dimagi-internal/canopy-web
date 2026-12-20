import type { JSX } from 'react'
import { Link } from 'react-router-dom'
import { runnerHref } from '@/lib/scopedLinks'
import type { ParkedGroup } from './feedRules'

/**
 * One notice per runner of YOURS that is paused or offline with sessions waiting on it
 * ("jj-laptop is offline — 3 sessions wait on it"), in the runner's own words. The
 * server says which sessions count (`feed_status` "parked": precedence 1 of
 * apps/canopy_sessions/feed.py, told only to the box's owner), so somebody else's box,
 * a cloud box included, never shows here. A pause is somebody's decision (resume it);
 * offline is a box to go and fix. Shown at the top of the supervisor feed and in the
 * /ide header; the sessions themselves stay `working`, never a card.
 */
export function RunnerNotice({ groups, testId = 'feed-parked' }: { groups: ParkedGroup[]; testId?: string }): JSX.Element {
  return (
    <div
      className="flex flex-col gap-1.5 rounded-lg border border-warning/30 bg-warning/10 p-3 text-[12px] text-foreground-secondary"
      role="status"
      data-testid={testId}
    >
      {groups.map((g) => {
        const name = g.runnerName || 'Your runner'
        const state = g.reason === 'paused' ? 'is paused' : 'is offline'
        const href = g.runner ? runnerHref(g.runner) : '/supervisor?tab=runners'
        return (
          <p key={g.runnerName} data-testid={`${testId}-${g.runnerName || 'unknown'}`}>
            <strong className="text-foreground">{name}</strong> {state} — {g.count} session{g.count === 1 ? '' : 's'}{' '}
            wait{g.count === 1 ? 's' : ''} on it
            {g.note ? (
              <>
                : <em>{g.note}</em>
              </>
            ) : (
              ''
            )}
            .{' '}
            <Link to={href} className="font-medium text-foreground underline underline-offset-2">
              {g.reason === 'paused' ? 'Resume it from the runner →' : 'Open the runner →'}
            </Link>
          </p>
        )
      })}
    </div>
  )
}
