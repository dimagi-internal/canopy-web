/**
 * The /ide session tree: filter the session list by what the viewer has toggled
 * on, then fold it into one folder per emdash project — or, for the sessions one
 * email to a team started, one bundle (`sessionBundle.ts`).
 *
 * Nothing here judges a session. Its state is the server's verdict on whose move
 * it is (`SessionOut.attention`, apps/canopy_sessions/feed.py — the same verdict the
 * supervisor feed and the pushes read): working, yours or done. Order is
 * stable by default: folders alphabetically, sessions by last activity. The
 * "your move first" sort is opt-in (`IdeFilters.sort`).
 *
 * Every session sits in its own place. A session another one was started from
 * (forked, Slack-branched, dispatched) also carries a LINK to it underneath —
 * a reference to the real row, never a move (`childLinks`). The one exception is a
 * `managed` child (its parent agent drives and closes it, `SessionOut.ownership`):
 * while its parent is in the tree it has no row of its own and shows only as a link
 * under the top row of its chain (`collapsedIds`, `hostId`). A `handoff` child keeps its own row as well. The
 * supervisor feed folds its cards by the same rule (`collapsedWhere`, `feedCards`).
 */

import { scopedPath } from '@/lib/scopedLinks'
import { sessionDisplay, type Attention } from '@/components/sessions/sessionDisplay'
import { bundleKey, bundleTitle, type SessionBundle } from '@/components/sessions/sessionBundle'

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
  /** Whose move it is, for the viewer (`?reply=true` reads). */
  attention?: Attention | null
  /** The team email it answers, shared by every agent's session of it (`SessionOut.bundle`). */
  bundle?: SessionBundle | null
  last_activity_at: string
}

/** Whose move a session is (`SessionOut.attention.move`): `working` (canopy or the
 *  fleet has it — a fault included, marked `delayed`), `yours` (it handed back, or
 *  something only you can clear blocks it), `done` (closed, settled, or reported back). */
export type IdeState = 'working' | 'yours' | 'done'

/** Every state, in the order the state filters show them. */
export const IDE_STATES: readonly IdeState[] = ['yours', 'working', 'done']

/** How the rows of a folder are ordered: newest activity first (stable), or the ones
 *  that are your move first, the longest-waiting at the top. */
export type IdeSort = 'activity' | 'yours-first'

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
  /** Show only sessions with agent output you have not opened yet. */
  unseenOnly?: boolean
  sort?: IdeSort
  query: string
}

export const DEFAULT_FILTERS: IdeFilters = {
  hiddenRunners: [],
  hiddenSources: [],
  // Done is hidden until asked for: the list is what still needs somebody.
  states: { yours: true, working: true, done: false },
  modes: { manual: true, auto: true, none: true },
  archived: false,
  mineOnly: false,
  unseenOnly: false,
  sort: 'activity',
  query: '',
}

/** The session's state: the server's verdict (`sessionDisplay(...).move`). A row
 *  without one (never on /ide, which reads `?reply=true`; a read mid-deploy could be)
 *  maps the reported tone: running or held → working, and anything else → yours.
 *  Never `done`: Done is hidden by default, and a row must not vanish for want of a
 *  verdict — "idle" there could be anybody's move. */
export function sessionState(s: IdeSession): IdeState {
  const d = sessionDisplay(s)
  if (d.move) return d.move
  return d.tone === 'running' || d.tone === 'held' ? 'working' : 'yours'
}

/** The server's `why` for a session nobody has said anything in yet
 *  (`feed.NOTHING_SAID`, apps/canopy_sessions/feed.py — keep the two in step). */
export const NOTHING_SAID = 'nothing said yet'

/** A session you just started and have not written the first message in. The
 *  server calls it `done` (nothing is pending), and Done is hidden by default, so
 *  without this it left the tree the moment it was made: click away mid-prompt
 *  and there was no row to get back to it by. It keeps its row under its agent
 *  or project whatever the state, mode and unseen filters say. */
export function isNewSession(s: IdeSession): boolean {
  return Boolean(s.started_by_you) && s.status !== 'archived' && s.attention?.why === NOTHING_SAID
}

/** The server's `why` for a session whose agent answered mail to its team by email
 *  (`feed.ANSWERED_BY_EMAIL`, apps/canopy_sessions/feed.py — keep the two in step). */
export const ANSWERED_BY_EMAIL = 'answered by email'

/** New agent output since the viewer last opened it (`attention.unseen`). */
export function isUnseen(s: IdeSession): boolean {
  return Boolean(s.attention?.unseen)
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

/** The folder a session sits in: its team email's bundle, else the emdash project
 *  its worktree lives under. Home groups its sessions by the same key. */
export function folderKey(s: Pick<IdeSession, 'emdash_project' | 'project' | 'agent_slug' | 'bundle'>): string {
  return bundleKey(s) ?? (s.emdash_project || s.project || s.agent_slug || '').trim()
}

/** Handed to the viewer (`me`, their email) to take over. */
export function handedToMe(s: IdeSession, me: string | null | undefined): boolean {
  return s.ownership === 'handoff' && !!me && (s.handoff_to ?? '').toLowerCase() === me.toLowerCase()
}

/** Yours at the top level: you started it, or it was handed to you. */
export function isMine(s: IdeSession, me?: string | null): boolean {
  return Boolean(s.started_by_you) || handedToMe(s, me)
}

/** The managed children that are shown only as a link: those whose parent is in the
 *  tree, with a row of its own or under one. A managed child whose parent is filtered out (or
 *  not listed) keeps its own row, so it never disappears from the tree. */
export function collapsedIds(
  sessions: readonly IdeSession[],
  filters: IdeFilters,
  me?: string | null,
): Set<string> {
  return collapsedWhere(sessions, (s) => matches(s, filters, me))
}

/** `collapsedIds` for any surface: `shown` says whether a session would have a row
 *  of its own there (the /ide tree's filters; the supervisor feed's). A managed child
 *  collapses into a parent that is shown, however deep the chain: a managed child of a
 *  managed child sits under the top session's row (`hostId`). A parent that is not
 *  shown ends the chain, so the child below it keeps its own row. */
export function collapsedWhere<T extends IdeSession>(
  sessions: readonly T[],
  shown: (s: T) => boolean,
): Set<string> {
  const byId = new Map(sessions.map((s) => [s.id, s]))
  const parentRow = (s: T): T | undefined => {
    const parent = s.ownership === 'managed' && s.parent_session_id ? byId.get(s.parent_session_id) : undefined
    return parent && shown(parent) ? parent : undefined
  }
  // Parents that go round in a circle have no top row: nothing on it collapses.
  const reachesTop = (s: T): boolean => {
    const seen = new Set<string>()
    for (let at: T | undefined = s; at; at = parentRow(at)) {
      if (seen.has(at.id)) return false
      seen.add(at.id)
    }
    return true
  }
  return new Set(sessions.filter((s) => parentRow(s) && reachesTop(s)).map((s) => s.id))
}

/** The session whose row `id` is found under: itself, or for a collapsed managed child
 *  the top of its chain. `collapsed` is `collapsedWhere`'s answer for the same list. */
export function hostId(
  byId: ReadonlyMap<string, IdeSession>,
  collapsed: ReadonlySet<string>,
  id: string,
): string {
  let at = id
  while (collapsed.has(at)) {
    const parent = byId.get(at)?.parent_session_id
    if (!parent) break
    at = parent
  }
  return at
}

export function matches(s: IdeSession, f: IdeFilters, me?: string | null): boolean {
  if (!f.archived && s.status === 'archived') return false
  if (f.mineOnly && !isMine(s, me)) return false
  if (f.hiddenRunners.includes(runnerKey(s))) return false
  // `?.`: a filter built before this facet existed has no list.
  if (f.hiddenSources?.includes(sourceKey(s))) return false
  // How far along a session is never hides one you have not started typing in yet.
  if (!isNewSession(s)) {
    // Only an explicit `false` hides a state, so a filter saved before a state
    // existed still shows it.
    // A team email's sessions are `done` as soon as they are answered, and this tree is
    // where they are found (the supervisor feed leaves them out), so they stay until closed.
    const teamMail = s.attention?.why === ANSWERED_BY_EMAIL
    if (f.states[sessionState(s)] === false && !teamMail) return false
    if (!f.modes[sessionMode(s)]) return false
    if (f.unseenOnly && !isUnseen(s)) return false
  }
  const q = f.query.trim().toLowerCase()
  if (q && !`${s.title} ${s.bundle ? `${s.bundle.team} ${s.bundle.address} ${s.agent_slug ?? ''}` : folderKey(s)} ${s.runner_name ?? ''}`.toLowerCase().includes(q)) return false
  return true
}

export type IdeFolder<T extends IdeSession = IdeSession> = {
  key: string
  /** What its row says: the project or agent, or a bundle's team and subject. */
  label: string
  /** One email to a team, a session per agent. */
  isBundle: boolean
  /** The folder is an agent's own repo (its sessions are chats with that agent). */
  isAgent: boolean
  /** Newest activity first. */
  sessions: T[]
  counts: Record<IdeState, number>
}

const activity = (s: IdeSession) => Date.parse(s.last_activity_at) || 0
const byNewest = (a: IdeSession, b: IdeSession) => activity(b) - activity(a)
const waitingOnYou = (s: IdeSession) => sessionState(s) === 'yours'
/** Your move first, the one waiting longest at the top; the rest newest first. */
export const yoursFirst = (a: IdeSession, b: IdeSession) => {
  const wa = waitingOnYou(a)
  const wb = waitingOnYou(b)
  if (wa !== wb) return wa ? -1 : 1
  return wa ? activity(a) - activity(b) : byNewest(a, b)
}

/** Filtered sessions, one folder per emdash project, folders A→Z with the
 *  unfiled ("") folder last, sessions newest-activity first (or `yoursFirst`). */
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
    const rows = [...list].sort(filters.sort === 'yours-first' ? yoursFirst : byNewest)
    const counts: Record<IdeState, number> = { working: 0, yours: 0, done: 0 }
    for (const r of rows) counts[sessionState(r)] += 1
    const isBundle = Boolean(rows[0].bundle)
    return {
      key,
      label: isBundle ? bundleTitle(rows) : key,
      isBundle,
      isAgent: agentSlugs.has(key) || rows.some((r) => r.agent_slug === key),
      sessions: rows,
      counts,
    }
  })
  return folders.sort((a, b) => {
    if (!a.key !== !b.key) return a.key ? -1 : 1
    return a.label.localeCompare(b.label)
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
 *  is linked only while archived sessions are shown. A child of a `collapsed` session
 *  is linked under the row that one is found under, since it has none (`hostId`). */
export function childLinks<T extends IdeSession>(
  sessions: readonly T[],
  filters: IdeFilters,
  collapsed: ReadonlySet<string> = new Set(),
): Map<string, T[]> {
  const byId = new Map(sessions.map((s) => [s.id, s]))
  const out = new Map<string, T[]>()
  for (const s of sessions) {
    const parent = s.parent_session_id
    if (!parent || parent === s.id) continue
    if (!filters.archived && s.status === 'archived') continue
    const host = hostId(byId, collapsed, parent)
    const list = out.get(host)
    if (list) list.push(s)
    else out.set(host, [s])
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
