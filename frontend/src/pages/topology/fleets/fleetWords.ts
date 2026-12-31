import type { StatusTone } from 'canopy-ui/lib'

import type { RunnerFleetMachineOut, RunnerFleetOut, RunnerFleetReplacementOut } from '@/api/runnerFleets'

// The words for a fleet's machines and their replacements, in one place: both pages say them.

const ACTIVE = ['starting', 'draining', 'deleting']
const OPEN = ['waiting', ...ACTIVE]

/** What a person calls a machine: the first eight characters of its instance id, which is
 *  how its runners' names begin too. */
export function machineName(instanceId: string): string {
  return instanceId.replace(/^i-/, '').slice(0, 8)
}

export const count = (n: number, one: string, many = `${one}s`): string => `${n} ${n === 1 ? one : many}`

/** "25 minutes", "14 hours", "3 days". */
export function span(ms: number): string {
  const minutes = Math.max(0, Math.round(ms / 60_000))
  if (minutes < 60) return count(minutes, 'minute')
  const hours = Math.round(minutes / 60)
  return hours < 48 ? count(hours, 'hour') : count(Math.round(hours / 24), 'day')
}

export const hoursWords = (hours: number): string =>
  hours >= 48 && hours % 24 === 0 ? count(hours / 24, 'day') : count(hours, 'hour')

export const limitWords = (minutes: number): string => (minutes === 0 ? 'No limit' : count(minutes, 'minute'))

export function isOpen(r: RunnerFleetReplacementOut): boolean {
  return OPEN.includes(r.status)
}

export function whyReplaced(r: RunnerFleetReplacementOut): string {
  if (r.reason === 'age') return 'Reached its age limit'
  if (r.reason === 'idle') return 'No longer needed'
  if (r.reason === 'unjoined') return 'Never finished starting'
  return r.asked_by_email ? `Asked by ${r.asked_by_email}` : 'Asked for'
}

/** "26 moved (2 were stopped first), 9 closed". */
export function sessionWords(r: RunnerFleetReplacementOut): string {
  const parts: string[] = []
  if (r.moved) {
    const how = [
      r.stopped ? `${r.stopped} stopped at the limit` : '',
      r.asking ? `${r.asking} waiting for an answer` : '',
    ].filter(Boolean)
    parts.push(`${r.moved} moved${how.length ? ` (${how.join(', ')})` : ''}`)
  }
  if (r.closed) parts.push(`${r.closed} closed as finished`)
  if (r.refused) parts.push(`${r.refused} could not move at first`)
  const found = r.closed_looked_at
  const looked = found ? (found.nothing ?? 0) + (found.saved ?? 0) + (found.only_there ?? 0) : 0
  if (found && looked) {
    const held = [
      found.saved ? `the work of ${found.saved} saved` : '',
      found.only_there ? `${found.only_there} held work that could not be copied` : '',
    ].filter(Boolean)
    parts.push(`${looked} closed before looked at (${held.join(', ') || 'no unsaved work'})`)
  }
  return parts.join(', ') || 'None open'
}

type ReplacedSession = NonNullable<RunnerFleetReplacementOut['sessions']>[number]

const OUTCOME: Record<string, string> = {
  moved: 'moved', closed: 'closed as finished', kept: 'moved, but its old task was left open',
  refused: 'could not move', restore_failed: 'moved, but its work did not restore', waiting: 'still to move',
}

/** "Echo session started by Ann (“Fix the reaper”): moved, but its work did not restore — restore: …" */
export function replacedSessionWords(s: ReplacedSession): string {
  const who = `${s.agent ? `${s.agent} session` : 'A session'}${s.person ? ` started by ${s.person}` : ''}`
  const what = `${who}${s.title ? ` (“${s.title}”)` : ''}: ${OUTCOME[s.outcome] ?? s.outcome}`
  const ended = s.ended === 'stopped' ? ' (stopped at the limit)' : s.ended === 'asking' ? ' (waiting for an answer)' : ''
  return `${what}${ended}${s.why ? ` — ${s.why}` : ''}`
}

export function resultWords(r: RunnerFleetReplacementOut): string {
  if (r.status === 'done') return 'Machine and disk deleted'
  if (r.status === 'gone') return 'It left the fleet by itself'
  return 'Kept: the replacement was stopped'
}

export type Said = { label: string; tone: StatusTone; detail: string }

/** Under 10% of its disk is free, and 15% has not been since (`capacity.LOW_DISK`, `DISK_BACK`). */
const LOW_DISK: Record<string, string> = {
  held: 'New chats go to other machines until 15% of its disk is free. The chats on it go on',
  only: 'It still takes new chats, because no other machine can take them now',
}

export function machineSaid(m: RunnerFleetMachineOut, r: RunnerFleetReplacementOut | undefined): Said {
  const removing = r?.reason === 'idle' || r?.reason === 'unjoined'
  if (r && m.state === 'draining') {
    return { label: removing ? 'Being removed' : 'Being replaced', tone: r.problem ? 'warning' : 'info', detail: sentence(r.note) }
  }
  if (m.state === 'deleting') return { label: 'Being deleted', tone: r?.problem ? 'warning' : 'info', detail: r?.note ?? '' }
  if (m.state === 'spare') return { label: 'Spare', tone: 'neutral', detail: 'Set up, never used. Starts in minutes' }
  if (m.state === 'starting') return { label: 'Starting', tone: 'info', detail: '' }
  const detail = r
    ? r.status === 'waiting' ? `To be replaced: ${r.note || 'after the machine before it'}` : `To be replaced: ${r.note}`
    : m.taking_over_from ? `Takes over from ${machineName(m.taking_over_from)}` : ''
  if (m.state === 'silent') return { label: 'Not answering', tone: 'destructive', detail }
  return m.low_disk
    ? { label: 'Disk nearly full', tone: 'warning', detail: [LOW_DISK[m.low_disk] ?? LOW_DISK.held, detail].filter(Boolean).join('. ') }
    : { label: 'Running', tone: 'success', detail }
}

/** What waits for a person, most pressing first. */
export function waitingOnYou(fleet: RunnerFleetOut, replacements: RunnerFleetReplacementOut[]): {
  key: string; title: string; body: string; href?: string; to?: string; action?: string
}[] {
  const rows = []
  if (fleet.group_problem) {
    rows.push({ key: 'group', title: 'No machine can be replaced yet', body: `${sentence(fleet.group_problem)}.` })
  }
  if (fleet.unready) {
    rows.push({
      key: 'unready', title: 'A machine the fleet does not need is still running',
      body: `No other machine is ready to take over from it: ${fleet.unready.trim().replace(/\.$/, '')}.`
        + (fleet.unready_since ? ` Since ${new Date(fleet.unready_since).toLocaleString()}.` : ''),
    })
  }
  for (const r of replacements.filter((x) => isOpen(x) && x.problem && x.problem !== fleet.group_problem)) {
    rows.push({
      key: r.id, title: `${machineName(r.instance_id)} cannot be replaced yet`, body: `${sentence(r.problem)}.`,
      to: `machines/${r.instance_id}`, action: 'Show it',
    })
  }
  for (const t of (fleet.trees ?? []).filter((x) => fleet.can_manage && x.status === 'pending')) {
    rows.push({
      key: t.id, title: `This fleet needs approval for ${t.workspace}`,
      body: `Until an admin of ${t.workspace} approves it, its machines run no work for ${t.workspace}. It takes one passkey touch.`,
      href: t.approve_url, action: 'Review and approve',
    })
  }
  return rows
}

export const sentence = (s: string): string => {
  const t = s.trim().replace(/\.$/, '')
  // A name that starts it ("dimagi-03be19f0 has no login", an instance id) keeps its case.
  return /^\S*\d/.test(t) ? t : t.charAt(0).toUpperCase() + t.slice(1)
}
