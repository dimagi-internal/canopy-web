import type { JSX } from 'react'
import { Link } from 'react-router-dom'
import { fmtDateTime } from '@/lib/format'
import { runnerHref } from '@/lib/scopedLinks'
import { isCapPause, type ParkedGroup } from './feedRules'

/**
 * One notice per runner of YOURS that is paused or offline with sessions waiting on it
 * ("jj-laptop is offline — 3 sessions wait on it"), in the runner's own words. The
 * server says which sessions count (`feed_status` "parked": precedence 1 of
 * apps/canopy_sessions/feed.py, told only to the box's owner), so somebody else's box,
 * a cloud box included, never shows here. A pause is somebody's decision (resume it);
 * offline is a box to go and fix. Shown at the top of the supervisor feed and in the
 * /ide header; the sessions themselves stay `working`, never a card.
 *
 * Offline also says whose move it is, because "Open the runner" alone left a person
 * on a page with nothing to press: a machine of a cloud fleet is canopy's to bring
 * back (its sessions move to another member after `fleets.failover_after`, or the
 * machine is replaced), so nothing is asked of you unless it stays down; a laptop
 * needs somebody to wake it.
 *
 * A pause with an end (`unpause_at`) is the box's own, not a person's: a Claude usage
 * cap, say. "Resume it" was the wrong advice there (it would hit the cap again), so it
 * says when the pause lifts and that nothing is asked of you.
 *
 * A laptop parked at its own usage cap moves off it what the pause holds up
 * (`apps/canopy_sessions/cap_pause.py`), so its line names only what could NOT move,
 * each with the reason (`ParkedGroup.stayed`), and counts the rest as moving now.
 */
export function pausedAdvice(runner: ParkedGroup['runner']): string {
  if (!runner?.unpause_at) return ''
  return `It resumes by itself at ${fmtDateTime(runner.unpause_at)} and these sessions carry on. Nothing for you to do.`
}

export function offlineAdvice(runner: ParkedGroup['runner']): string {
  if (runner?.fleet_name) {
    return `It is a cloud machine of ${runner.fleet_name}: canopy moves these sessions to another of its machines within a few minutes, or replaces it. Nothing for you to do unless it is still offline in 15 minutes; then tell the fleet's owner.`
  }
  if (runner?.kind && runner.kind !== 'cloud') {
    return 'It is a laptop: wake it, or start its runner, and these sessions carry on.'
  }
  return ''
}

/** The line for a laptop parked at its usage cap: what stayed and why, what is moving now. */
export function capPauseLine(g: ParkedGroup): string {
  const stayed = g.stayed.reduce((n, x) => n + x.count, 0)
  const moving = Math.max(0, g.count - stayed)
  const plural = (n: number) => `${n} session${n === 1 ? '' : 's'}`
  const parts: string[] = []
  if (stayed) {
    const why = g.stayed.map((x) => (g.stayed.length > 1 ? `${x.why} (${x.count})` : x.why)).join('; ')
    parts.push(`${plural(stayed)} could not move off it: ${why}.`)
  }
  if (moving) parts.push(`${plural(moving)} ${moving === 1 ? 'is' : 'are'} moving to another runner now.`)
  const when = g.runner?.unpause_at ? ` at ${fmtDateTime(g.runner.unpause_at)}` : ''
  parts.push(`It resumes by itself${when}${stayed ? ', and what stayed carries on there' : ''}. Nothing for you to do.`)
  return parts.join(' ')
}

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
        if (g.reason === 'paused' && isCapPause(g.runner)) {
          return (
            <p key={g.runnerName} data-testid={`${testId}-${g.runnerName || 'unknown'}`}>
              <strong className="text-foreground">{name}</strong> hit its Claude usage cap. {capPauseLine(g)}{' '}
              <Link to={href} className="font-medium text-foreground underline underline-offset-2">
                See the runner →
              </Link>
            </p>
          )
        }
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
            {g.reason === 'offline' && offlineAdvice(g.runner) ? <>{offlineAdvice(g.runner)} </> : null}
            {g.reason === 'paused' && pausedAdvice(g.runner) ? <>{pausedAdvice(g.runner)} </> : null}
            <Link to={href} className="font-medium text-foreground underline underline-offset-2">
              {g.reason === 'paused'
                ? pausedAdvice(g.runner) ? 'See the runner →' : 'Resume it from the runner →'
                : g.runner?.fleet_name ? 'See the machine →' : 'Open the runner →'}
            </Link>
          </p>
        )
      })}
    </div>
  )
}
