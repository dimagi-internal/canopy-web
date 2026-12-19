/**
 * The /ide session tree: filter the session list by what the viewer has toggled
 * on, then fold it into one folder per emdash project.
 *
 * Deliberately objective. Every filter and count reads a field the server
 * reports (running, a pending question, the mode, the runner) — nothing here
 * ranks a session as more urgent than another or calls it "stuck". Order is
 * stable: folders alphabetically, sessions by last activity, so rows do not
 * jump around because one of them was judged important.
 *
 * Every session sits in its own place. A session another one was started from
 * (forked, Slack-branched, dispatched) also carries a LINK to it underneath —
 * a reference to the real row, never a move (`childLinks`). The one exception is a
 * `managed` child (its parent agent drives and closes it, `SessionOut.ownership`):
 * while its parent's row is in the tree it has no row of its own and shows only as
 * that link (`collapsedIds`). A `handoff` child keeps its own row as well. The
 * supervisor feed folds its cards by the same rule (`collapsedWhere`, `feedCards`).
 */

import { scopedPath } from '@/lib/scopedLinks'
import { sessionDisplay } from '@/components/sessions/sessionDisplay'

export type IdeSession = {
  id: string
  title: string
  status: string
  running?: boolean
  waiting_on_you?: boolean
  turn_mode?: string
  runner_id?: string | null
  runner_name?: string | null
  /** The bound runner's liveness (`SessionOut.runner_online` / `runner_status`):
   *  a session behind an offline or paused runner is `held`. */
  runner_online?: boolean | null
  runner_status?: string | null
  turn_runner_name?: string | null
  requested_runner_name?: string | null
  /** Messages queued and not yet taken by a runner (`SessionOut.queued_turns`). */
  queued_turns?: number
  /** The bound runner is online but Claude is not signed in on it. */
  runner_signed_out?: boolean
  agent_slug?: string | null
  emdash_project?: string
  project?: string
  runner_reported?: boolean
  /** You started it, it was found on your own box, a schedule you set up fired it, an email you sent started it, or an agent dispatched it from one of those (`SessionOut.started_by_you`). */
  started_by_you?: boolean
  /** The session this one was started from: forked, Slack-branched or dispatched. */
  parent_session_id?: string | null
  /** What created it; a fork records `forked_from`. */
  provenance?: { [key: string]: unknown }
  /** Who drives it and must end it: `managed` by `owner_agent_slug`, `handoff` to `handoff_to`. */
  ownership?: string
  owner_agent_slug?: string | null
  handoff_to?: string | null
  handoff_reason?: string
  reap_state?: string
  last_activity_at: string
}

/** What a session is doing right now, as reported, never inferred: `held`
 *  behind an offline or paused runner or with a message no runner has taken,
 *  waiting for `input`, `running`, `idle`. */
export type IdeState = 'held' | 'running' | 'input' | 'idle'

/** Every state, in the order the state filters show them. */
export const IDE_STATES: readonly IdeState[] = ['running', 'input', 'held', 'idle']

/** The mode its driving turn ran in; `none` when no turn has been claimed yet
 *  (a session started by hand in emdash has no canopy turn behind it). */
export type IdeMode = 'manual' | 'auto' | 'none'

/** Approval mode in the vocabulary's words (`docs/ui-vocabulary.md`); `none` = no run claimed yet. */
export const MODE_LABEL: Record<IdeMode, string> = { manual: 'asks first', auto: 'acts on its own', none: 'no run yet' }

/** The key unbound (web) sessions file under in the runner filter. */
export const NO_RUNNER = 'none'

export type IdeFilters = {
  /** Runner ids switched OFF (an id absent here is shown, so a new runner appears). */
  hiddenRunners: string[]
  /** Agents and agentless repos switched OFF (`sourceKey`), the same way. */
  hiddenSources: string[]
  states: Record<IdeState, boolean>
  modes: Record<IdeMode, boolean>
  archived: boolean
  /** Show only your own sessions (`started_by_you`) and those handed to you. */
  mineOnly: boolean
  query: string
}

export const DEFAULT_FILTERS: IdeFilters = {
  hiddenRunners: [],
  hiddenSources: [],
  states: { running: true, input: true, held: true, idle: true },
  modes: { manual: true, auto: true, none: true },
  archived: false,
  mineOnly: false,
  query: '',
}

/** The session's state in the shared precedence (`sessionDisplay`): held by a
 *  parked runner, then a pending question, then running, then idle. */
export function sessionState(s: IdeSession): IdeState {
  const { tone } = sessionDisplay(s)
  return tone === 'asking' ? 'input' : tone
}

export function sessionMode(s: IdeSession): IdeMode {
  return s.turn_mode === 'manual' || s.turn_mode === 'auto' ? s.turn_mode : 'none'
}

export function runnerKey(s: IdeSession): string {
  return s.runner_id || NO_RUNNER
}

/** Which agent — or, for an agentless chat, which repo — a session is: the
 *  "Agents & repos" filter's key, on /ide and the supervisor feed alike. */
export function sourceKey(s: Pick<IdeSession, 'agent_slug' | 'project' | 'emdash_project'>): string {
  return s.agent_slug ? `agent:${s.agent_slug}` : `project:${s.project || s.emdash_project || ''}`
}

/** The folder a session sits in: the emdash project its worktree lives under.
 *  Home groups its sessions by the same key. */
export function folderKey(s: Pick<IdeSession, 'emdash_project' | 'project' | 'agent_slug'>): string {
  return (s.emdash_project || s.project || s.agent_slug || '').trim()
}

/** Handed to the viewer (`me`, their email) to take over. */
export function handedToMe(s: IdeSession, me: string | null | undefined): boolean {
  return s.ownership === 'handoff' && !!me && (s.handoff_to ?? '').toLowerCase() === me.toLowerCase()
}

/** Yours at the top level: you started it, or it was handed to you. */
export function isMine(s: IdeSession, me?: string | null): boolean {
  return Boolean(s.started_by_you) || handedToMe(s, me)
}

/** The managed children that are shown only under their parent: those whose parent
 *  has a row of its own in the tree. A managed child whose parent is filtered out (or
 *  not listed) keeps its own row, so it never disappears from the tree. */
export function collapsedIds(
  sessions: readonly IdeSession[],
  filters: IdeFilters,
  me?: string | null,
): Set<string> {
  return collapsedWhere(sessions, (s) => matches(s, filters, me))
}

/** `collapsedIds` for any surface: `shown` says whether a session would have a row
 *  of its own there (the /ide tree's filters; the supervisor feed's). A managed
 *  child collapses only into a parent that is itself shown and not collapsed, so
 *  a collapsed session's parent always has a row: one hop finds its host. */
export function collapsedWhere<T extends IdeSession>(
  sessions: readonly T[],
  shown: (s: T) => boolean,
): Set<string> {
  const byId = new Map(sessions.map((s) => [s.id, s]))
  const memo = new Map<string, boolean>()
  // Has a row of its own: shown, and not itself collapsed.
  const topLevel = (s: T, seen: Set<string>): boolean => {
    const known = memo.get(s.id)
    if (known !== undefined) return known
    let out = shown(s)
    if (out && collapses(s, seen)) out = false
    memo.set(s.id, out)
    return out
  }
  const collapses = (s: T, seen: Set<string>): boolean => {
    const pid = s.parent_session_id
    if (s.ownership !== 'managed' || !pid || pid === s.id || seen.has(pid)) return false
    const parent = byId.get(pid)
    if (!parent) return false
    return topLevel(parent, new Set(seen).add(s.id))
  }
  const out = new Set<string>()
  for (const s of sessions) if (collapses(s, new Set())) out.add(s.id)
  return out
}

export function matches(s: IdeSession, f: IdeFilters, me?: string | null): boolean {
  if (!f.archived && s.status === 'archived') return false
  if (f.mineOnly && !isMine(s, me)) return false
  if (f.hiddenRunners.includes(runnerKey(s))) return false
  // `?.`: a filter built before this facet existed has no list.
  if (f.hiddenSources?.includes(sourceKey(s))) return false
  // Only an explicit `false` hides a state, so a filter saved before a state
  // existed still shows it.
  if (f.states[sessionState(s)] === false) return false
  if (!f.modes[sessionMode(s)]) return false
  const q = f.query.trim().toLowerCase()
  if (q && !`${s.title} ${folderKey(s)} ${s.runner_name ?? ''}`.toLowerCase().includes(q)) return false
  return true
}

export type IdeFolder<T extends IdeSession = IdeSession> = {
  key: string
  /** The folder is an agent's own repo (its sessions are chats with that agent). */
  isAgent: boolean
  /** Newest activity first. */
  sessions: T[]
  counts: Record<IdeState, number>
}

const activity = (s: IdeSession) => Date.parse(s.last_activity_at) || 0
const byNewest = (a: IdeSession, b: IdeSession) => activity(b) - activity(a)

/** Filtered sessions, one folder per emdash project, folders A→Z with the
 *  unfiled ("") folder last, sessions newest-activity first. */
export function buildTree<T extends IdeSession>(
  sessions: readonly T[],
  filters: IdeFilters,
  agentSlugs: ReadonlySet<string> = new Set(),
  me?: string | null,
): IdeFolder<T>[] {
  const byKey = new Map<string, T[]>()
  const collapsed = collapsedIds(sessions, filters, me)
  for (const s of sessions) {
    if (collapsed.has(s.id)) continue
    if (!matches(s, filters, me)) continue
    const key = folderKey(s)
    const list = byKey.get(key)
    if (list) list.push(s)
    else byKey.set(key, [s])
  }
  const folders = [...byKey.entries()].map(([key, list]) => {
    const rows = [...list].sort(byNewest)
    const counts: Record<IdeState, number> = { running: 0, input: 0, held: 0, idle: 0 }
    for (const r of rows) counts[sessionState(r)] += 1
    return {
      key,
      isAgent: agentSlugs.has(key) || rows.some((r) => r.agent_slug === key),
      sessions: rows,
      counts,
    }
  })
  return folders.sort((a, b) => {
    if (!a.key !== !b.key) return a.key ? -1 : 1
    return a.key.localeCompare(b.key)
  })
}

/** What opens when the open session is closed: the row below it, skipping rows
 *  already being deleted. Null when nothing is below, or the row is not shown
 *  (the pane then goes empty). `rows` is what the tree shows, top to bottom. */
export function sessionBelow<T extends IdeSession>(
  rows: readonly T[],
  sessionId: string,
  deleting: Readonly<Record<string, unknown>> = {},
): T | null {
  const at = rows.findIndex((s) => s.id === sessionId)
  if (at < 0) return null
  return rows.slice(at + 1).find((s) => !(s.id in deleting)) ?? null
}

/** How a linked session came from its parent, for the link's words. */
export function linkKind(s: IdeSession): 'fork' | 'started' {
  return s.provenance?.forked_from ? 'fork' : 'started'
}

/** parent id → the sessions started from it, newest first: the links shown
 *  under the parent's row. Drawn from the list the server gave the viewer — it
 *  holds only sessions they can read, so a child they cannot open is never
 *  linked. A link is a reference, so the runner/state/mode filters do not hide
 *  it (its own row may be hidden; the link still opens it); an archived child
 *  is linked only while archived sessions are shown. */
export function childLinks<T extends IdeSession>(sessions: readonly T[], filters: IdeFilters): Map<string, T[]> {
  const out = new Map<string, T[]>()
  for (const s of sessions) {
    const parent = s.parent_session_id
    if (!parent || parent === s.id) continue
    if (!filters.archived && s.status === 'archived') continue
    const list = out.get(parent)
    if (list) list.push(s)
    else out.set(parent, [s])
  }
  for (const list of out.values()) list.sort(byNewest)
  return out
}

/** What deleting a session does, in the words a confirm shows. Only a session
 *  a runner reports as an emdash task has a task to delete; a cloud session or
 *  an unbound web chat has its turns cancelled and is archived. */
export function deleteConsequence(s: IdeSession): string {
  if (s.runner_reported && s.runner_name) return `Deletes its emdash task on ${s.runner_name}.`
  if (s.runner_name) return `Cancels its turns on ${s.runner_name} and archives it.`
  return 'Archives it (it has nothing on a runner).'
}

/** Compact age for a dense row: "now", "12m", "3h", "2d". */
export function shortAge(iso: string, now: Date): string {
  const secs = Math.max(0, Math.floor((now.getTime() - Date.parse(iso)) / 1000))
  if (secs < 60) return 'now'
  const mins = Math.floor(secs / 60)
  if (mins < 60) return `${mins}m`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours}h`
  return `${Math.floor(hours / 24)}d`
}

/** What dragging a row into a composer types: a markdown link to the session's
 *  page, its title as the text. The id in the URL is what an agent reads the
 *  session by; the title is for the people in the conversation. */
export function sessionReference(
  s: { id: string; workspace: string },
  label: string,
  origin: string,
): string {
  const text = label.replace(/[[\]\\]/g, '\\$&')
  return `[${text}](${origin}${scopedPath(s.workspace, `/sessions/${s.id}`)})`
}
