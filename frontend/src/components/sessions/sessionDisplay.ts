import { parkedReason, type SessionRunnerLiveness } from '@/components/chat/runnerEligibility'
import type { DotTone } from './StateDot'
import { scopedPath } from '@/lib/scopedLinks'

// The one place a session's status and runner are put into words. Every list
// of sessions (the session panel, /ide, the supervisor feed) reads this, so a session
// never reads "your move" on one page and "idle" on another.
//
// The status is the SERVER's verdict when the row carries one (`attention`, stamped on a
// `?reply=true` list read by apps/canopy_sessions/feed.py): whose move it is —
// working, yours (asks / finished / unknown), stuck (and why), done. A row read without
// it (a detail payload, an older caller) falls back to the runner-and-dialog reading
// below, which cannot tell "your move" from "done".

/** The fields `sessionDisplay` reads. Structural, so a test can pass a literal
 *  and any session payload (SessionOut, an /ide row) fits. */
/** A fault the fleet owns on a `working` session (`SessionOut.attention.delayed`): never
 *  the person's move. Shown as a small muted marker, never a card or a push. */
export type Delay = {
  kind: string
  why: string
  /** Who holds its failure investigation ("canopy" when nobody does). */
  handled_by: string
  investigation_id?: number | null
}

/** Whose move a session is, for the viewer (`SessionOut.attention`). */
export type Attention = {
  move: string
  why?: string
  qualifier?: string
  blocking?: boolean
  /** Something is running right now: the only thing a spinner or a green dot may show. */
  running?: boolean
  delayed?: Delay | null
  unseen?: boolean
}

export type SessionDisplayInput = SessionRunnerLiveness & {
  /** The server's verdict (`?reply=true` reads); absent on other reads. */
  attention?: Attention | null
  running?: boolean | null
  /** A turn that drives it is claimed or running on a reachable runner: a run is in flight. */
  turn_in_flight?: boolean | null
  waiting_on_you?: boolean | null
  /** The runner the session is bound to. */
  runner_name?: string | null
  /** The runner its latest turn ran on. */
  turn_runner_name?: string | null
  /** The runner it was asked to start on, before its first message binds it. */
  requested_runner_name?: string | null
  /** Its subagents running now (the server counts them only while it runs). */
  subagents_running?: number | null
  /** Turns waiting behind it: messages sent while it works, or waiting for a runner. */
  queued_turns?: number | null
  /** When it last did something (ISO). Checks a `running` claim against what it wrote. */
  last_activity_at?: string | null
}

export type SessionDisplay = {
  tone: DotTone
  /** With the server's verdict: "working", "queued", "waiting on you", "your move",
   *  "your move · asks", "your move · finished" or "done". Without it:
   *  "runner offline", "runner paused", "waiting on you", "running", "stalled",
   *  "waiting to start" or "idle". */
  label: string
  /** Whose move (`attention.move`), or null when the row carries no verdict. */
  move: 'working' | 'yours' | 'done' | null
  /** Why, in a few words ("waiting for jj-laptop", what to clear in the prompt, why it is
   *  done); "" when there is nothing to add. */
  why: string
  /** A fault the fleet owns, on a working session; null otherwise. */
  delayed: Delay | null
  /** New agent output since the viewer last opened it. */
  unseen: boolean
  /** The runner to name for it; a requested-but-unbound runner reads "→ name".
   *  Null when it has no runner at all (an unbound web chat). */
  runner: string | null
  /** `runner` names the runner it will start on, not one it is on. */
  runnerRequested: boolean
  /** Running subagents to show beside the running icon; 0 unless the tone is running. */
  subagents: number
  /** Messages queued behind it. */
  queued: number
  /** The status with its kind of running, in words: "running · 2 subagents · 1 message queued". */
  detail: string
}

/** A delayed marker in words: "delayed: last turn failed — with Ada". With no
 *  investigation holding it, "nobody is on it yet": the stuck-message email says the same. */
export function delayedWords(d: Delay): string {
  const who = !d.handled_by || d.handled_by === 'canopy' ? 'nobody is on it yet' : `with ${d.handled_by}`
  return `delayed: ${d.why} — ${who}`
}

/** Where a delayed marker leads: its investigation's page, in the session's workspace
 *  (the page's read rule is the session's). Null when no investigation holds it. */
export function investigationPath(workspace: string, d: Delay | null | undefined): string | null {
  return d?.investigation_id ? scopedPath(workspace, `/investigations/${d.investigation_id}`) : null
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`

/** A session whose engine says it is running, with no run in flight, that has
 *  written nothing for this long reads "stalled". */
export const STALLED_AFTER_MS = 30 * 60 * 1000
/** …and after this long it is simply not running ("idle"). */
export const IDLE_AFTER_MS = 24 * 60 * 60 * 1000

/**
 * A run in flight (`turn_in_flight`: a turn claimed or running on a reachable
 * runner) is running however quiet it is: one long tool call writes nothing.
 * Without one, the server's `running` is the engine's own flag (`agent_status`),
 * which nothing clears when a turn dies without its Stop hook, so that claim is
 * checked against the session's last activity: quiet past STALLED_AFTER_MS it is
 * "stalled", past IDLE_AFTER_MS it is "idle".
 */
export function runningState(
  s: Pick<SessionDisplayInput, 'running' | 'turn_in_flight' | 'last_activity_at'>,
  now: number = Date.now(),
): 'running' | 'stalled' | 'idle' {
  if (!s.running) return 'idle'
  if (s.turn_in_flight) return 'running'
  const last = s.last_activity_at ? Date.parse(s.last_activity_at) : NaN
  if (Number.isNaN(last)) return 'running'
  const quiet = now - last
  if (quiet >= IDLE_AFTER_MS) return 'idle'
  if (quiet >= STALLED_AFTER_MS) return 'stalled'
  return 'running'
}

/**
 * Status, in one precedence:
 * 1. held — its bound runner is offline or paused, so nothing it shows can move
 *    until that box is back (a pending question or a stale `running` included);
 * 2. asking — an agent is blocked on a question to a person; it outranks
 *    `running` because the engine is parked on it;
 * 3. running — a run in flight always; the engine's flag alone unless its last
 *    activity says otherwise (`runningState`): "stalled" after half an hour's
 *    quiet, "idle" after a day;
 * 4. waiting to start — nothing is running and a message is queued: no runner has
 *    taken it yet;
 * 5. idle.
 *
 * Runner: the bound runner, else the one its latest turn ran on, else the one
 * it was asked to start on.
 */
/** The verdict in words and a tone: working → running when something is (`running`), else
 *  held; yours → asking, done → idle.
 *  A blocking `yours` reads "waiting on you"; an unknown qualifier reads plain "your
 *  move", never "finished". A fault is not a move: it rides on `working` as `delayed`. */
export function attentionStatus(a: Attention): Pick<SessionDisplay, 'tone' | 'label' | 'move' | 'why' | 'delayed'> {
  const why = a.why ?? ''
  switch (a.move) {
    case 'working':
      return {
        tone: a.running ? 'running' : 'held',
        label: why === 'queued' ? 'queued' : 'working',
        move: 'working',
        why: why === 'queued' ? '' : why,
        delayed: a.delayed ?? null,
      }
    case 'yours':
      return {
        tone: 'asking',
        label: a.blocking
          ? 'waiting on you'
          : a.qualifier === 'asks'
            ? 'your move · asks'
            : a.qualifier === 'finished'
              ? 'your move · finished'
              : 'your move',
        move: 'yours',
        // A dialog's "waiting on your answer" says nothing the label does not; any other
        // reason (held text, work that stopped partway) says what to do about it.
        why: why !== 'waiting on your answer' ? why : '',
        delayed: null,
      }
    default:
      return { tone: 'idle', label: 'done', move: 'done', why, delayed: null }
  }
}

export function sessionDisplay(s: SessionDisplayInput, now: number = Date.now()): SessionDisplay {
  const parked = parkedReason(s)
  const run = runningState(s, now)
  const legacy = (): Pick<SessionDisplay, 'tone' | 'label'> => parked
    ? { tone: 'held', label: `runner ${parked}` }
    : s.waiting_on_you
      ? { tone: 'asking', label: 'waiting on you' }
      : run === 'running'
        ? { tone: 'running', label: 'running' }
        : run === 'stalled'
          ? { tone: 'held', label: 'stalled' }
          : (s.queued_turns ?? 0) > 0
            ? { tone: 'held', label: 'waiting to start' }
            : { tone: 'idle', label: 'idle' }
  const status: Pick<SessionDisplay, 'tone' | 'label' | 'move' | 'why' | 'delayed'> = s.attention
    ? attentionStatus(s.attention)
    : { ...legacy(), move: null, why: '', delayed: null }
  const bound = s.runner_name || s.turn_runner_name || null
  const requested = !bound && s.requested_runner_name ? s.requested_runner_name : null
  const subagents = status.tone === 'running' ? Math.max(0, s.subagents_running ?? 0) : 0
  const queued = Math.max(0, s.queued_turns ?? 0)
  const detail = [
    status.why ? `${status.label} · ${status.why}` : status.label,
    subagents ? plural(subagents, 'subagent', 'subagents') : '',
    queued ? `${plural(queued, 'message', 'messages')} queued` : '',
  ]
    .filter(Boolean)
    .join(' · ')
  return {
    ...status,
    unseen: Boolean(s.attention?.unseen),
    runner: bound ?? (requested ? `→ ${requested}` : null),
    runnerRequested: requested !== null,
    subagents,
    queued,
    detail,
  }
}
