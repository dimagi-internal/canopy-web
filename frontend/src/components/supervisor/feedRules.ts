import type { ChatSession } from '@/api/chat'
import { collapsedWhere, hostId } from '@/pages/ide/ideTree'

/**
 * The supervisor feed: sessions that are the person's move, NEWEST first — the
 * session that just finished its turn is the one the person usually came to
 * answer, so it is at the top. Blocked-on-a-dialog gets no separate jump; the
 * card's "needs an answer" badge marks it.
 *
 * WHICH sessions is not decided here. The server stamps each row with whose move
 * it is (`attention`) and whether that puts it on the caller's feed (`feed_status`,
 * apps/canopy_sessions/feed.py), and the same verdict decides who is pushed about a
 * session and what /ide shows — so the feed, /ide and the phone cannot disagree.
 * This only sorts and counts:
 *   - `waiting` is on the feed: its move is `yours` (it handed back, or something
 *     only the person can clear blocks it, or their work stopped partway and only a
 *     message continues it). A fault they cannot fix — a stall, a message nobody
 *     picked up, an unattended run that failed — is the fleet's (`delayed`), never here;
 *   - `parked` waits on the viewer's OWN paused/offline runner: no card, COUNTED by
 *     runner (`parkedByRunner`) into one notice, since the one thing to do is fix
 *     that box (somebody else's box, a cloud one included, is not told to the viewer);
 *   - `not_yours` (someone else's runner or conversation) is not yours to answer,
 *     so it is neither shown nor counted: its owner has it on their own feed.
 * How a session started (auto or manual) is not a hold: it is the card's mode chip.
 */
export function feedSessions(sessions: readonly ChatSession[]): {
  feed: ChatSession[]
  parked: number
} {
  const shown = sessions.filter((s) => s.feed_status === 'waiting')
  const feed = [...shown].sort(
    (a, b) => Date.parse(b.last_activity_at) - Date.parse(a.last_activity_at),
  )
  return {
    feed,
    parked: sessions.filter((s) => s.feed_status === 'parked').length,
  }
}

/**
 * The feed's cards: one per conversation, not one per session. A `managed` child
 * (an agent dispatched it and drives it to done, `SessionOut.ownership`) is folded
 * under the card at the top of its chain by the /ide tree's own rule (`collapsedWhere`):
 * it has no card of its own while its parent is one the viewer has and would show
 * (`shown`, the feed's filters). The parent's card then shows even when the parent itself
 * is not waiting, because it is where the child is found and opened. A managed
 * child whose parent the viewer cannot read, or has filtered out, keeps its own
 * card, so a waiting session never disappears.
 *
 * `all`: every session the viewer has (where parents are looked up); `feed`: the
 * ones on the feed. `hosting`: card id → the waiting children folded into it;
 * `collapsed`: every session without a card of its own (`childLinks` takes it).
 * Newest first, by the latest activity of the card or anything folded into it.
 */
export function feedCards(
  all: readonly ChatSession[],
  feed: readonly ChatSession[],
  shown: (s: ChatSession) => boolean,
): { cards: ChatSession[]; hosting: Map<string, ChatSession[]>; collapsed: Set<string> } {
  const byId = new Map(all.map((s) => [s.id, s] as const))
  const collapsed = collapsedWhere(all, shown)
  const cards = new Map<string, ChatSession>()
  const hosting = new Map<string, ChatSession[]>()
  const latest = new Map<string, number>()
  const at = (s: ChatSession) => Date.parse(s.last_activity_at) || 0
  for (const s of feed) {
    const host = byId.get(hostId(byId, collapsed, s.id)) ?? s
    cards.set(host.id, host)
    if (host !== s) hosting.set(host.id, [...(hosting.get(host.id) ?? []), s])
    latest.set(host.id, Math.max(latest.get(host.id) ?? at(host), at(s)))
  }
  const order = (c: ChatSession) => latest.get(c.id) ?? 0
  return { cards: [...cards.values()].sort((a, b) => order(b) - order(a)), hosting, collapsed }
}

// The feed is per PERSON, across every workspace they are in — so it has to stay
// usable as the fleet grows. Past this many cards they open as a short preview.
/** Cards open as a short preview above this many. */
export const COMPACT_ABOVE = 5


/** The runner fields the parked banner reads — structural, so a test can pass a literal. */
export type ParkedRunnerInfo = {
  id: string
  name: string
  /** Where its page lives (`runnerHref`). */
  workspace?: string | null
  status_note?: string | null
  ready_note?: string | null
  paused_note?: string | null
  /** Set when it is a machine of a cloud fleet: canopy moves its sessions or replaces it. */
  fleet_name?: string | null
  /** `cloud`, or a laptop's engine (`emdash`, …): who has to act when it is offline. */
  kind?: string | null
  /** When a pause lifts by itself (`Runner.unpause_at`): a usage-cap pause, say. Null for a person's pause. */
  unpause_at?: string | null
}

/** One runner the feed is holding sessions back for. */
export type ParkedGroup = {
  /** The runner's name as the session reports it ('' when it reported none). */
  runnerName: string
  /** Its fleet row, when the viewer's fleet list has it — that is what links to it. */
  runner: ParkedRunnerInfo | null
  /** A pause is somebody's decision; offline/degraded is a box to fix. */
  reason: 'paused' | 'offline'
  count: number
  /** Of those, blocked on a dialog — they need the person. */
  waiting: number
  /**
   * Of those, the rest: a turn for the session is queued or in flight and the
   * box cannot take it. The server parks a session only on one of these two
   * pieces of evidence (`apps/canopy_sessions/feed.py`), so a parked row that is
   * not `waiting_on_you` is exactly this.
   */
  queued: number
  /** Why the runner cannot take turns, in its own words ('' when it said nothing). */
  note: string
  /**
   * A laptop parked at its Claude usage cap moves off it what the pause holds up
   * (`apps/canopy_sessions/cap_pause.py`); these are the reasons the rest stayed, each
   * with how many sessions it holds (`SessionOut.held_why`). Empty otherwise.
   */
  stayed: { why: string; count: number }[]
}

/** The prefix a laptop's own usage-cap pause note starts with (`runners.LAPTOP_CAP_PAUSE_PREFIX`). */
export const CAP_PAUSE_PREFIX = 'Claude usage cap'

/** A laptop that paused itself at its Claude usage cap: not a cloud box, a pause that lifts by itself, the cap's note. */
export function isCapPause(runner: ParkedRunnerInfo | null | undefined): boolean {
  return !!runner && runner.kind !== 'cloud' && !!runner.unpause_at
    && (runner.paused_note ?? '').startsWith(CAP_PAUSE_PREFIX)
}

/** Why a parked session on a capped laptop did not move: the server's reason, or the dialog it waits on. */
function stayedWhy(s: { held_why?: string | null; waiting_on_you?: boolean | null }, runnerName: string): string {
  if (s.held_why) return s.held_why
  return s.waiting_on_you ? `it is waiting for an answer in a dialog on ${runnerName || 'the laptop'}` : ''
}

/**
 * The parked sessions (on the viewer's own boxes) grouped by runner, busiest first.
 *
 * "Parked" is never "idle on a paused box": the server only parks a session it
 * has evidence is held up (a dialog, or a queued turn). Idle emdash tasks
 * on a deliberately paused laptop are not counted as "4 sessions are
 * waiting" — the banner says what is actually waiting.
 *
 * A bare count ("+ 7 more waiting on a paused or offline runner") reads fine
 * when one box of many is down, and wrong when the box that is down is the
 * viewer's own laptop: if emdash is relaunched without CDP, every one of a
 * person's sessions drops off the feed and the only clue is that link. Naming the runner and its own note — `paused_note` for a
 * pause, else `status_note`, else `ready_note` (where "emdash CDP unreachable"
 * lands) — says what to go and fix.
 */
export function parkedByRunner(
  sessions: readonly (Pick<ChatSession, 'feed_status' | 'runner_name' | 'runner_status' | 'waiting_on_you'>
    & { held_why?: string | null })[],
  runners: readonly ParkedRunnerInfo[] | null | undefined,
): ParkedGroup[] {
  const fleet = new Map((runners ?? []).map((r) => [r.name, r] as const))
  const by = new Map<string, ParkedGroup>()
  for (const s of sessions) {
    if (s.feed_status !== 'parked') continue
    const name = s.runner_name ?? ''
    const hit = by.get(name)
    if (hit) {
      hit.count += 1
      if (s.waiting_on_you) hit.waiting += 1
      else hit.queued += 1
      addStayed(hit, s)
      continue
    }
    const reason: ParkedGroup['reason'] = s.runner_status === 'paused' ? 'paused' : 'offline'
    const runner = fleet.get(name) ?? null
    const note = runner
      ? (reason === 'paused' ? runner.paused_note : '') || runner.status_note || runner.ready_note || ''
      : ''
    const group: ParkedGroup = {
      runnerName: name, runner, reason, count: 1,
      waiting: s.waiting_on_you ? 1 : 0, queued: s.waiting_on_you ? 0 : 1, note: note.trim(), stayed: [],
    }
    addStayed(group, s)
    by.set(name, group)
  }
  return [...by.values()].sort((a, b) => b.count - a.count)
}

function addStayed(group: ParkedGroup, s: { held_why?: string | null; waiting_on_you?: boolean | null }): void {
  if (group.reason !== 'paused' || !isCapPause(group.runner)) return
  const why = stayedWhy(s, group.runnerName)
  if (!why) return
  const hit = group.stayed.find((x) => x.why === why)
  if (hit) hit.count += 1
  else group.stayed.push({ why, count: 1 })
}
