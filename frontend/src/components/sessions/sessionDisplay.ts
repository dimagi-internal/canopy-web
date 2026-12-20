import { parkedReason, type SessionRunnerLiveness } from '@/components/chat/runnerEligibility'
import type { DotTone } from './StateDot'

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
/** Whose move a session is, for the viewer (`SessionOut.attention`). */
export type Attention = {
  move: string
  why?: string
  qualifier?: string
  blocking?: boolean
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
   *  "your move · asks", "your move · finished", "stuck" or "done". Without it:
   *  "runner offline", "runner paused", "waiting on you", "running", "stalled",
   *  "waiting to start" or "idle". */
  label: string
  /** Whose move (`attention.move`), or null when the row carries no verdict. */
  move: 'working' | 'yours' | 'stuck' | 'done' | null
  /** Why it is stuck (or done), in a few words; "" when there is nothing to add. */
  why: string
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
/** The verdict in words and a tone: working → running, yours → asking, stuck → held,
 *  done → idle. A dialog reads "waiting on you"; an unknown qualifier reads plain
 *  "your move", never "finished". */
export function attentionStatus(a: Attention): Pick<SessionDisplay, 'tone' | 'label' | 'move' | 'why'> {
  const why = a.why ?? ''
  switch (a.move) {
    case 'working':
      return { tone: 'running', label: why === 'queued' ? 'queued' : 'working', move: 'working', why: '' }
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
        why: '',
      }
    case 'stuck':
      return { tone: 'held', label: 'stuck', move: 'stuck', why }
    default:
      return { tone: 'idle', label: 'done', move: 'done', why }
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
  const status: Pick<SessionDisplay, 'tone' | 'label' | 'move' | 'why'> = s.attention
    ? attentionStatus(s.attention)
    : { ...legacy(), move: null, why: '' }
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
