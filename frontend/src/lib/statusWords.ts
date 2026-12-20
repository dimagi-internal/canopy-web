import type { StatusTone } from 'canopy-ui/lib'

import type { TaskStatus } from '@/api/work'
import { CATEGORY_TONE, STATUS_CATEGORY, statusName } from '@/components/work/meta'

// The one map from a session's, a run's or a task's status to the word a person reads
// and the tone of its chip (docs/ui-vocabulary.md, "A status is a chip with a person's
// word"). Every screen that shows one of these statuses asks `statusWord` and draws
// `StatusChip`, so "done" never reads "done" on one page and "Done" on another, and a
// raw enum ("claimed", "lost", "needs_human") never reaches a screen.

export type StatusKind = 'session' | 'run' | 'task'
export type StatusWord = { label: string; tone: StatusTone }

/** A run (`Turn.status`, apps/harness/models/turn.py). */
const RUN: Record<string, StatusWord> = {
  queued: { label: 'Queued', tone: 'neutral' },
  claimed: { label: 'Starting', tone: 'neutral' },
  running: { label: 'Running', tone: 'info' },
  needs_human: { label: 'Waiting on you', tone: 'warning' },
  done: { label: 'Done', tone: 'success' },
  failed: { label: 'Failed', tone: 'destructive' },
  missed: { label: 'Missed', tone: 'warning' },
  // Its runner stopped answering mid-run (a closed laptop, a lost box).
  lost: { label: 'Interrupted', tone: 'warning' },
  cancelled: { label: 'Cancelled', tone: 'neutral' },
}

/** A session, keyed by `sessionDisplay(...).label` (components/sessions/sessionDisplay.ts
 *  decides which; this only words it). */
const SESSION: Record<string, StatusWord> = {
  // Whose move it is (the server's verdict, `SessionOut.attention`).
  working: { label: 'Working', tone: 'info' },
  queued: { label: 'Queued', tone: 'info' },
  'your move': { label: 'Your move', tone: 'warning' },
  // The agent said it needs an answer or a decision.
  'your move · asks': { label: 'Your move · asks', tone: 'warning' },
  // The agent said the work is done: glance and close.
  'your move · finished': { label: 'Your move · finished', tone: 'success' },
  // Work is owed and nothing moves: the row's `why` says what to fix.
  stuck: { label: 'Stuck', tone: 'destructive' },
  done: { label: 'Done', tone: 'neutral' },
  'waiting on you': { label: 'Waiting on you', tone: 'warning' },
  running: { label: 'Running', tone: 'info' },
  // Says it is running but has written nothing for half an hour.
  stalled: { label: 'Stalled', tone: 'warning' },
  // A message is queued and no computer has taken it.
  'waiting to start': { label: 'Waiting to start', tone: 'warning' },
  idle: { label: 'Idle', tone: 'neutral' },
  // Where it runs is offline or paused, so nothing moves until that computer is back.
  'runner offline': { label: 'Computer offline', tone: 'neutral' },
  'runner paused': { label: 'Computer paused', tone: 'neutral' },
}

const capitalised = (s: string) => {
  const words = s.replace(/_/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}

/**
 * The word and tone for a status. A task's word is its category's, renamed when the
 * workspace renamed it (`names`, `TaskSettings.status_names`). An unknown status is
 * still shown, capitalised and neutral, rather than dropped.
 */
export function statusWord(
  kind: StatusKind,
  status: string,
  names?: Partial<Record<string, string>> | null,
): StatusWord {
  if (kind === 'task') {
    const cat = STATUS_CATEGORY[status as TaskStatus]
    if (cat) return { label: statusName(status as TaskStatus, names), tone: CATEGORY_TONE[cat] }
  } else {
    const found = (kind === 'run' ? RUN : SESSION)[status]
    if (found) return found
  }
  return { label: capitalised(status), tone: 'neutral' }
}
