import type { ChatSession, CloseResult } from '@/api/chat'
import { scopedPath } from '../../lib/scopedLinks'

/**
 * Can this session be closed right now, and should we ask first?
 *
 * Pure and tested without a component, mirroring `chatPageLogic.ts::sendBlockReason`
 * — the decision is the part worth testing, not the markup around it.
 *
 * FAILS OPEN, deliberately: `runner_online === null` means UNBOUND (a cloud session,
 * or a web chat that has never sent), and those close server-side and always
 * succeed. Treating unknown as blocked would disable the button on exactly the
 * sessions closing is guaranteed to work for.
 */
export type CloseSubject = Pick<
  ChatSession,
  'status' | 'running' | 'runner_online' | 'runner_status' | 'runner_name'
>

export type CloseIntent =
  | { kind: 'ready'; confirm: boolean }
  | { kind: 'blocked'; why: string }

const REACHABLE_WHEN_NOT_ONLINE = new Set(['paused', 'degraded'])

export function closeIntent(s: CloseSubject): CloseIntent {
  if (s.status !== 'active') return { kind: 'blocked', why: 'Already closed' }
  // Mirrors the server's gate (`Runner.is_reachable` in `close_session`), not
  // `runner_online`: a close FINISHES work, and a paused or degraded daemon keeps
  // its poll loop and drains closes. A box paused at its Claude usage cap must
  // still let its sessions be deleted. Only a box that is gone (stale, offline,
  // retired) blocks.
  if (s.runner_online === false && !REACHABLE_WHEN_NOT_ONLINE.has(s.runner_status ?? '')) {
    const box = s.runner_name ?? 'its runner'
    const why = s.runner_status ?? 'offline'
    return { kind: 'blocked', why: `Can't close — ${box} is ${why}` }
  }
  // Mid-turn is not a block. A session stuck in a loop is precisely when you most
  // want it gone; it just gets one confirmation first.
  return { kind: 'ready', confirm: Boolean(s.running) }
}

/**
 * What to tell the user afterwards, or null for "say nothing".
 *
 * `already_closed` is a success from where the user sits: they wanted it gone and
 * it is gone. It comes back `ok:false` because the API describes what it did, not
 * how the user feels about it — the translation belongs here.
 */
export function closeResultMessage(r: CloseResult, s: CloseSubject): string | null {
  if (r.ok) return null
  if (r.reason === 'already_closed') return null
  if (r.reason === 'unavailable') {
    const box = s.runner_name ?? 'its runner'
    return `Could not close — ${box} is ${s.runner_status ?? 'offline'}`
  }
  return "Could not close this session"
}

/**
 * Where to go once a session is closed: back where you came from.
 *
 * React Router stamps `idx` on every entry it pushes, so `idx > 0` means the
 * previous entry is a page of this app, and going back returns you there (the
 * session list, a board, an agent page). A chat opened straight from a link or
 * a notification has nothing of ours behind it. Going back there would leave
 * the app, so it falls back to the workspace's chat list.
 */
export function closeDestination(historyIdx: unknown, workspace: string): -1 | string {
  return typeof historyIdx === 'number' && historyIdx > 0 ? -1 : scopedPath(workspace, '/sessions')
}

/** How often, and for how long, the page checks whether a close relayed to a
 *  runner has landed. The runner retires the session on its next report
 *  (~10s), so 45s covers a few missed cycles without leaving you stuck on a
 *  page that will never change. */
export const CLOSE_POLL_MS = 2_000
export const CLOSE_WAIT_MS = 45_000

/** How long a relayed close may take before the list says it has not happened.
 *  The runner drains closes on its poll tick and its next report retires the
 *  session, which is normally ~10s. */
export const CLOSE_CONFIRM_TIMEOUT_MS = 45_000

/**
 * Settle the closes the list is waiting on against a fresh listing.
 *
 * A relayed close (`closing: true`) leaves the row listed until the runner has
 * deleted the emdash task and reported. Re-fetching once, right
 * away, would find the row still there and show it exactly as before: a close that
 * worked would look like one that failed, so people would tap ✕ again. A row stays marked
 * "Closing…" until it leaves the listing (`done`), until the runner reports
 * that the close FAILED (`failed` — the row then says why, "Close failed: …",
 * with a Retry), or until the timeout passes, when it is reported as `stuck`
 * instead of silently kept.
 */
export function settleClosing(
  pending: Record<string, number>,
  listed: { id: string; status: string; close_error?: string | null }[],
  now: number,
): { pending: Record<string, number>; done: string[]; stuck: string[]; failed: string[] } {
  const stillActive = new Set(listed.filter((s) => s.status === 'active').map((s) => s.id))
  const failedNow = new Set(listed.filter((s) => s.close_error).map((s) => s.id))
  const next: Record<string, number> = {}
  const done: string[] = []
  const stuck: string[] = []
  const failed: string[] = []
  for (const [id, since] of Object.entries(pending)) {
    if (!stillActive.has(id)) done.push(id)
    else if (failedNow.has(id)) failed.push(id)
    else if (now - since > CLOSE_CONFIRM_TIMEOUT_MS) stuck.push(id)
    else next[id] = since
  }
  return { pending: next, done, stuck, failed }
}

/** The runner's own reason this session's last close failed, or null when no
 *  failed close is outstanding (or it is already closed). */
export function closeFailure(s: Pick<ChatSession, 'status' | 'close_error'>): string | null {
  if (s.status !== 'active') return null
  const why = (s.close_error ?? '').trim()
  return why || null
}
