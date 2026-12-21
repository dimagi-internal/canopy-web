import { useCallback, useEffect, useMemo, useState, type JSX, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'

import { type ProjectOut } from '@/api/agents'
import { hide, loadAttention, unhide, type Attention, type AttentionRow } from '@/api/attention'
import { listSessions, type ChatSession } from '@/api/chat'
import { apiV2 } from '@/api/client.v2'
import { PageHeader } from '@/components/PageHeader'
import { listMyInvites, type MyInviteOut } from '@/api/workspaces'
import { actOn } from '@/api/work'
import { AlertList } from '@/components/alerts/AlertList'
import { NewChatMenu } from '@/components/chat/NewChatMenu'
import { useAuth } from '@/auth/AuthProvider'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'
import { StateDot } from '@/components/sessions/StateDot'
import { DelayedMark } from '@/components/sessions/DelayedMark'
import { sessionDisplay } from '@/components/sessions/sessionDisplay'
import { SessionActivity } from '@/components/sessions/SessionActivity'
import { bundleTitle, isFolded, withFold } from '@/components/sessions/sessionBundle'
import { DEFAULT_FILTERS, folderKey, matches, sessionState, shortAge, type IdeFilters } from '@/pages/ide/ideTree'
import { sessionLabel } from '@/pages/ide/SessionTree'
import { LIST_LIMIT } from '@/pages/ide/useIdeData'
import { scopedPath } from '@/lib/scopedLinks'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { useOperatorCheck } from '@/workspace/useOperatorCheck'
import { PrivateMark } from '@/components/chat/privateConversation'
import { ActorChip, useAgentName } from '@/components/people/ActorChip'

// HOME — your sessions, and what is waiting on you, across every workspace you are in.
//
// Two user-level reads, each one call across every organisation:
//
// Sessions lead, and they are exactly /ide's "Started by me": the same list
// (`/api/me/sessions/`) through the same filter (`ideTree.matches` with
// `mineOnly`, i.e. the server's `started_by_you`), every state, idle included.
// One rule for which sessions are yours; Home never keeps a second one.
//
// Then `/api/me/attention/` (the same list MCP and any client get), ranked by
// what just happened rather than as a queue: an oldest-first queue floated
// whatever had gone stale to the top, where it stayed. Tasks and requests, open: each task's title is
// its page (`/w/<ws>/tasks/<KEY>`), and its buttons act on it by key through
// the one task route (`actOn`) — Start now starts its agent at once. Anything
// nobody has touched in a few days drops into "Gone quiet", folded, with one
// button to hide all of it. Hiding is not deciding: the task stays open, the
// chat stays as it is, nobody is told; it comes back by itself when something
// new happens on it.
//
// Alerts sit above all of it, in their own section and under their own rules
// (docs/architecture/alerts.md): system problems you can fix, with no quiet
// fold and no personal hide — the × there is a shared dismiss, and dismissed
// ones fold below with who and when, and Undo.

/** Invites waiting for you. Signing in never joins a workspace — only
 *  accepting does — so someone who signed in without opening their invite link
 *  landed here with nothing to do and no way to find it. */
function PendingInvites(): JSX.Element | null {
  const [invites, setInvites] = useState<MyInviteOut[]>([])
  useEffect(() => {
    listMyInvites().then(setInvites, () => setInvites([]))
  }, [])
  if (!invites.length) return null
  return (
    <div className="mb-6 rounded border border-primary/30 bg-primary/5 px-3 py-2 text-[13px]">
      {invites.map((inv) => (
        <div key={inv.token} className="flex items-center justify-between gap-3 py-1">
          <span className="text-foreground">
            You're invited to <span className="font-medium">{inv.workspace_display_name}</span> as {inv.role}
            {inv.invited_by_email ? <span className="text-muted-foreground"> by {inv.invited_by_email}</span> : null}.
          </span>
          <Link to={`/invite/${inv.token}`} className="shrink-0 font-medium text-primary hover:underline">
            Accept →
          </Link>
        </div>
      ))}
    </div>
  )
}

/** How many sessions show before "Show more" — the list is meant to be read in
 *  one look, not worked through. Rows are one line each, like /ide's tree. */
const SHOWN = 15

const KIND_LABEL: Record<string, string> = {
  task: 'Task',
  access_request: 'Access',
  sign_off: 'Sign-off',
  session_handoff: 'Session',
  session_moved: 'Moved',
}

/** Home's three kinds of attention row. Tasks are "Waiting on you" — the
 *  count in the header and the list it links to (`waiting=me`). Requests (to
 *  join a workspace you manage, sign-offs) are their own section and count. A
 *  session handed to you is a session: it is listed, and counted, in Sessions. */
type Group = 'task' | 'request' | 'session'
export function groupOf(i: Pick<AttentionRow, 'kind'>): Group {
  return i.kind === 'task' ? 'task' : i.kind === 'session_handoff' ? 'session' : 'request'
}

/** /ide's "Started by me", with its other filters at their defaults. */
const STARTED_BY_ME: IdeFilters = { ...DEFAULT_FILTERS, mineOnly: true }

const activity = (s: ChatSession) => Date.parse(s.last_activity_at) || 0

export function HomePage(): JSX.Element {
  const auth = useAuth()
  const { workspaces, loading: wsLoading } = useWorkspace()
  // Schedules and Runners are how canopy is RUN, not the work: only someone who
  // operates a workspace gets them on Home.
  const operatesSomewhere = useOperatorCheck()()
  const [data, setData] = useState<Attention | null>(null)
  const [sessionList, setSessionList] = useState<ChatSession[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [newChatError, setNewChatError] = useState<string | null>(null)
  const [showAll, setShowAll] = useState(false)
  const [showTasks, setShowTasks] = useState(true)
  const [showQuiet, setShowQuiet] = useState(false)
  const [showHidden, setShowHidden] = useState(false)
  const [undo, setUndo] = useState<{ keys: string[]; label: string } | null>(null)

  const refresh = useCallback(async () => {
    if (!workspaces.length) return
    const [a, s] = await Promise.allSettled([loadAttention(), listSessions('active', { limit: LIST_LIMIT })])
    if (a.status === 'fulfilled') setData(a.value)
    if (s.status === 'fulfilled') setSessionList(s.value)
    const failed = [a, s].find((r): r is PromiseRejectedResult => r.status === 'rejected')
    setError(failed ? (failed.reason instanceof Error ? failed.reason.message : 'Could not load') : null)
  }, [workspaces])

  usePolled(refresh, { ms: 30_000, deps: [refresh] })

  const names = useMemo(() => new Map(workspaces.map((w) => [w.slug, w.display_name])), [workspaces])
  const multi = workspaces.length > 1
  // Home's scope is the header's workspace switcher (`?workspace=`, "All
  // workspaces" by default): one control, not a second row of chips beside it.
  // A workspace covers the ones below it, as every list pinned to it does.
  const [params] = useSearchParams()
  const filter = homeScope(params.get('workspace'), workspaces)
  const scope = useMemo(() => (filter ? subtree(filter, workspaces) : null), [filter, workspaces])
  const inScope = (ws: string) => !scope || scope.has(ws)
  const inFilter = (i: AttentionRow) => inScope(i.workspace)
  const inGroup = (g: Group) => (i: AttentionRow) => inFilter(i) && groupOf(i) === g
  const now = (data?.now ?? []).filter(inGroup('task'))
  const quiet = (data?.quiet ?? []).filter(inGroup('task'))
  const requests = [...(data?.now ?? []), ...(data?.quiet ?? [])].filter(inGroup('request'))
  const handedToYou = [...(data?.now ?? []), ...(data?.quiet ?? [])].filter(inGroup('session'))
  const hidden = (data?.hidden ?? []).filter(inFilter)
  const hiddenTasks = hidden.filter((i) => groupOf(i) === 'task').length
  const mine = useMemo(
    () => (sessionList ?? []).filter((s) => matches(s, STARTED_BY_ME)).sort((a, b) => activity(b) - activity(a)),
    [sessionList],
  )
  const live = mine.filter((s) => inScope(s.workspace))
  const [collapsed, setCollapsed] = useState<Set<string>>(readCollapsed)
  function toggleGroup(key: string) {
    setCollapsed((prev) => {
      const next = withFold(prev, key, !isFolded(prev, key))
      writeCollapsed(next)
      return next
    })
  }

  // Optimistic: the row leaves at once; a failure puts it back on the next read.
  function drop(keys: string[]) {
    setData((d) =>
      d && {
        now: d.now.filter((i) => !keys.includes(i.key)),
        quiet: d.quiet.filter((i) => !keys.includes(i.key)),
        hidden: d.hidden,
      },
    )
  }

  async function onHide(items: AttentionRow[], days?: number) {
    const keys = items.map((i) => i.key)
    drop(keys)
    setUndo({
      keys,
      label: items.length === 1 ? `Hid “${items[0].title}”` : `Hid ${items.length}`,
    })
    try {
      await hide(keys, days)
    } finally {
      void refresh()
    }
  }

  async function onUnhide(keys: string[]) {
    setUndo(null)
    await Promise.all(keys.map((k) => unhide(k)))
    void refresh()
  }

  async function onAct(item: AttentionRow, action: 'approve' | 'decline' | 'reply' | 'handback', comment = '') {
    if (!item.target.key) return
    drop([item.key])
    try {
      await actOn(item.target.key, action, comment, item.workspace)
    } finally {
      void refresh()
    }
  }

  // One count, the same set as Tasks' "Waiting on you" (`waiting=me`, which the
  // task rows here are built from): what is new, plus what has gone quiet or
  // you hid. Only the new ones are listed open; the rest stay folded below.
  // Requests and sessions handed to you are not tasks, so not in it.
  const waitingTotal = now.length + quiet.length + hiddenTasks
  const waitingList = waitingListPath(filter, workspaces)
  const firstName = auth.status === 'authenticated' ? (auth.user.name || auth.user.email).split(/[ @]/)[0] : ''
  const shown = showAll ? live : live.slice(0, SHOWN)

  return (
    <div className="grid gap-8 lg:grid-cols-[minmax(0,1fr)_18rem]">
      <div className="min-w-0">
        <PageHeader
          title="Home"
          subtitle={
            data == null ? (
              'Your sessions, and what is waiting on you, across every workspace you are in.'
            ) : waitingTotal === 0 ? (
              <>
                {`Nothing is waiting on you${firstName ? `, ${firstName}` : ''}.`}
                {requests.length > 0 && ` ${requestSummary(requests)}`}
              </>
            ) : (
              <>
                {waitingSummary(now.length, quiet.length, hiddenTasks)}{' '}
                <Link to={waitingList} className="text-primary hover:underline">
                  See the list →
                </Link>
                {requests.length > 0 && ` ${requestSummary(requests)}`}
              </>
            )
          }
        />

        <PendingInvites />

        {workspaces.length > 0 && <AlertList title="Alerts" hideEmpty showCounts showDismissed className="mb-6" />}

        {undo && (
          <div className="mb-3 flex items-center justify-between gap-3 rounded border border-border bg-card px-3 py-2 text-[13px]">
            <span className="truncate text-foreground-secondary">
              {undo.label} from your Home. Nothing was closed; it comes back when something new happens on it.
            </span>
            <button type="button" onClick={() => void onUnhide(undo.keys)} className="shrink-0 font-medium text-primary hover:underline">
              Undo
            </button>
          </div>
        )}

        {error && <p className="mb-3 text-sm text-destructive">{error}</p>}
        {newChatError && <p className="mb-3 text-sm text-destructive">{newChatError}</p>}
        {wsLoading || ((data == null || sessionList == null) && !error && workspaces.length > 0) ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : null}

        <Section
          title="Sessions"
          count={live.length + handedToYou.length}
          hint="Your open sessions: the ones you started, and the ones handed to you."
          action={
            <div className="flex shrink-0 items-center gap-3">
              <Link to="/ide" className="text-[12px] text-muted-foreground hover:text-primary">
                All sessions in the IDE →
              </Link>
              <NewChatMenu label="Ask an agent" className="h-6 px-1.5 text-[12px]" onError={setNewChatError} />
            </div>
          }
        >
          {handedToYou.length > 0 && (
            <div className="border-t border-border first:border-t-0" data-testid="handed-to-you">
              <div className="bg-card/60 px-3 py-1 text-[12px] font-semibold text-foreground-secondary">Handed to you</div>
              {handedToYou.map((item) => (
                <AttentionRow key={item.key} item={item} workspaceName={multi ? names.get(item.workspace) : undefined}
                  onAct={onAct} onHide={onHide} />
              ))}
            </div>
          )}
          {sessionList && live.length === 0 && handedToYou.length === 0 && (
            <p className="px-3 py-4 text-[13px] text-muted-foreground">You have no open sessions.</p>
          )}
          {groupSessions(shown).map((g) => {
            const open = !isFolded(collapsed, g.key)
            return (
            <div key={g.key} className="border-t border-border first:border-t-0">
              <button
                type="button"
                onClick={() => toggleGroup(g.key)}
                aria-expanded={open}
                className="flex w-full items-center gap-1.5 bg-card/60 px-3 py-1 text-left text-[12px] font-semibold text-foreground-secondary hover:bg-muted"
              >
                <span className="w-2 text-muted-foreground">{open ? '▾' : '▸'}</span>
                <span className="truncate">{(g.isBundle ? bundleTitle(g.rows) : g.key) || 'No project'}</span>
                {g.isBundle && <span className="font-normal text-muted-foreground">team</span>}
                {g.isAgent && <span className="font-normal text-muted-foreground">agent</span>}
                <span className="ml-auto flex shrink-0 items-center gap-2 font-normal text-[11px] text-muted-foreground">
                  {g.running > 0 && (
                    <span className="flex items-center gap-1" title="running">
                      <span aria-hidden className="inline-block h-2 w-2 animate-pulse rounded-full bg-success" />
                      {g.running}
                    </span>
                  )}
                  {g.asking > 0 && (
                    <span className="flex items-center gap-1" title="needs an answer">
                      <span aria-hidden className="inline-block h-2 w-2 rounded-full bg-warning" />
                      {g.asking}
                    </span>
                  )}
                  <span>{g.rows.length}</span>
                </span>
              </button>
              {open && g.rows.map((s) => (
                <SessionRow key={s.id} s={s} workspaceName={multi ? names.get(s.workspace) : undefined}
                  showAgent={!g.isAgent} />
              ))}
            </div>
            )
          })}
          {live.length > SHOWN && (
            <button type="button" onClick={() => setShowAll((v) => !v)}
              className="w-full border-t border-border px-3 py-2 text-left text-[12px] text-muted-foreground hover:text-foreground">
              {showAll ? 'Show fewer' : `Show ${live.length - SHOWN} more`}
            </button>
          )}
        </Section>

        {now.length > 0 && (
          <Section
            title="Waiting on you"
            count={now.length}
            hint="Approvals, questions and tasks parked on you."
            open={showTasks}
            onToggle={() => setShowTasks((v) => !v)}
          >
            {now.map((item) => (
              <AttentionRow key={item.key} item={item} workspaceName={multi ? names.get(item.workspace) : undefined}
                onAct={onAct} onHide={onHide} />
            ))}
          </Section>
        )}

        {requests.length > 0 && (
          <Section
            title="Requests"
            count={requests.length}
            hint="People asking to join a workspace you manage, and sign-offs."
          >
            {requests.map((item) => (
              <AttentionRow key={item.key} item={item} workspaceName={multi ? names.get(item.workspace) : undefined}
                onAct={onAct} onHide={onHide} />
            ))}
          </Section>
        )}

        {quiet.length > 0 && (
          <Section
            title="Gone quiet"
            count={quiet.length}
            hint="Tasks still open, but nothing has happened on these for 3+ days."
            open={showQuiet}
            onToggle={() => setShowQuiet((v) => !v)}
            action={
              <button type="button" onClick={() => void onHide(quiet)}
                title="Takes them off your Home only. Nothing is closed and nobody is told."
                className="rounded border border-border px-2 py-0.5 text-[12px] text-foreground-secondary hover:bg-muted">
                Hide all {quiet.length}
              </button>
            }
          >
            {quiet.map((item) => (
              <AttentionRow key={item.key} item={item} workspaceName={multi ? names.get(item.workspace) : undefined}
                onAct={onAct} onHide={onHide} />
            ))}
          </Section>
        )}

        {hidden.length > 0 && (
          <Section
            title="Hidden"
            count={hidden.length}
            hint="Off your Home, still open. Each comes back when something new happens on it."
            open={showHidden}
            onToggle={() => setShowHidden((v) => !v)}
          >
            {hidden.map((item) => (
              <div key={item.key} className="flex items-center gap-3 border-t border-border px-3 py-2 text-[13px] first:border-t-0">
                <KindBadge kind={item.kind} />
                <Link to={item.url} className="min-w-0 flex-1 truncate text-foreground-secondary hover:text-primary">{item.private && <PrivateMark className="mr-1" />}{item.title}</Link>
                <button type="button" onClick={() => void onUnhide([item.key])} className="shrink-0 text-[12px] text-primary hover:underline">
                  Show again
                </button>
              </div>
            ))}
          </Section>
        )}
      </div>

      <aside className="flex flex-col gap-6">
        <YourProjects />
        <div>
          <h2 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Across your workspaces</h2>
          <ul className="flex flex-col gap-1 text-[13px]">
            <li><Link to="/activity" className="text-foreground-secondary hover:text-primary">Activity — what agents ran</Link></li>
            {operatesSomewhere && (<>
              <li><Link to="/schedules" className="text-foreground-secondary hover:text-primary">Schedules — what will run</Link></li>
              <li><Link to="/supervisor?tab=runners" className="text-foreground-secondary hover:text-primary">Runners</Link></li>
            </>)}
          </ul>
        </div>
      </aside>
    </div>
  )
}

/** The workspace Home is scoped to: `?workspace=` when it names one you are in, else all. */
export function homeScope(raw: string | null, workspaces: readonly { slug: string }[]): string {
  return raw && workspaces.some((w) => w.slug === raw) ? raw : ''
}

/** `root` and every workspace below it that you are in. */
export function subtree(root: string, workspaces: readonly { slug: string; parent?: string | null }[]): Set<string> {
  const out = new Set([root])
  for (let grew = true; grew; ) {
    grew = false
    for (const w of workspaces) {
      if (w.parent && out.has(w.parent) && !out.has(w.slug)) {
        out.add(w.slug)
        grew = true
      }
    }
  }
  return out
}

/** Where "See the list →" goes: Tasks' Waiting on you in the workspace Home is
 *  scoped to (a list pinned to a workspace covers the ones below it). Across
 *  all your workspaces it is that list in the one tree they all sit in, or —
 *  when they span more than one — the cross-workspace list on /supervisor
 *  (`GET /api/me/tasks/?waiting=me`), so the link never shows less than the count. */
export function waitingListPath(
  filter: string,
  workspaces: readonly { slug: string; parent?: string | null }[],
): string {
  if (filter) return scopedPath(filter, '/tasks?tab=waiting')
  const mine = new Set(workspaces.map((w) => w.slug))
  const roots = workspaces.filter((w) => !w.parent || !mine.has(w.parent))
  return roots.length === 1 ? scopedPath(roots[0].slug, '/tasks?tab=waiting') : '/supervisor?tab=waiting'
}

/** "Also 1 request to join and 2 sign-offs." — the requests, each kind by name. */
export function requestSummary(items: readonly Pick<AttentionRow, 'kind'>[]): string {
  const join = items.filter((i) => i.kind === 'access_request').length
  const signOff = items.length - join
  const parts = [
    join && `${join} ${join === 1 ? 'request' : 'requests'} to join`,
    signOff && `${signOff} ${signOff === 1 ? 'sign-off' : 'sign-offs'}`,
  ].filter(Boolean)
  return parts.length ? `Also ${parts.join(' and ')}.` : ''
}

/** "3 waiting on you (1 gone quiet, 1 hidden)." — the whole set, and how much
 *  of it is folded away, so the number matches the Tasks list it links to. */
export function waitingSummary(now: number, quiet: number, hidden: number): string {
  const folded = [quiet && `${quiet} gone quiet`, hidden && `${hidden} hidden`].filter(Boolean).join(', ')
  return `${now + quiet + hidden} waiting on you${folded ? ` (${folded})` : ''}.`
}

function Section({ title, count, hint, open = true, onToggle, action, children }: {
  title: string
  count: number
  hint?: string
  open?: boolean
  onToggle?: () => void
  action?: JSX.Element
  children: ReactNode
}): JSX.Element {
  return (
    <section className="mb-6">
      <div className="mb-1.5 flex items-center justify-between gap-3">
        <button type="button" onClick={onToggle} disabled={!onToggle}
          className="flex items-center gap-2 text-left disabled:cursor-default" aria-expanded={open}>
          <h2 className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
            {onToggle && <span className="mr-1 inline-block w-2">{open ? '▾' : '▸'}</span>}
            {title} <span className="tabular-nums">{count}</span>
          </h2>
          {hint && <span className="hidden text-[12px] text-muted-foreground sm:inline">{hint}</span>}
        </button>
        {action}
      </div>
      {open && <div className="overflow-hidden rounded border border-border bg-background">{children}</div>}
    </section>
  )
}

function KindBadge({ kind }: { kind: string }): JSX.Element {
  return (
    <span className="w-12 shrink-0 rounded bg-muted px-1.5 py-0.5 text-center text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
      {KIND_LABEL[kind] ?? kind}
    </span>
  )
}

/** On a computer a session opens in /ide (the tree beside the chat); on a
 *  phone, in its chat page. `md` is where the account menu starts offering IDE. */
function useDesktop(): boolean {
  const query = '(min-width: 768px)'
  const [desktop, setDesktop] = useState(() => typeof window !== 'undefined' && !!window.matchMedia?.(query).matches)
  useEffect(() => {
    const mq = window.matchMedia?.(query)
    if (!mq) return
    const on = () => setDesktop(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])
  return desktop
}

// Which session groups are folded — a per-browser convenience, so storage that
// throws (private window) just means everything starts open.
const COLLAPSED_KEY = 'canopy.home.collapsed.v1'
function readCollapsed(): Set<string> {
  try {
    return new Set(JSON.parse(window.localStorage.getItem(COLLAPSED_KEY) ?? '[]') as string[])
  } catch {
    return new Set()
  }
}
function writeCollapsed(keys: Set<string>) {
  try {
    window.localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...keys]))
  } catch {
    // Not remembered; fine.
  }
}

/** Sessions folded the way /ide folds them — one group per emdash project (a
 *  repo, or an agent's own) — but ordered by each group's newest session, since
 *  Home is about what just happened. Rows keep their newest-first order. */
function groupSessions(rows: ChatSession[]) {
  const groups = new Map<string, { key: string; isAgent: boolean; isBundle: boolean; asking: number; running: number; rows: ChatSession[] }>()
  for (const s of rows) {
    const key = folderKey(s)
    const g = groups.get(key) ?? { key, isAgent: false, isBundle: Boolean(s.bundle), asking: 0, running: 0, rows: [] }
    g.rows.push(s)
    g.isAgent ||= s.agent_slug === key
    const state = sessionState(s)
    if (sessionDisplay(s).tone === 'asking') g.asking += 1
    if (state === 'working') g.running += 1
    groups.set(key, g)
  }
  return [...groups.values()]
}

/** One session on one line, the way /ide lists it: its state dot (amber when a
 *  dialog is waiting on you), the title, its agent and workspace, and its age. */
function SessionRow({ s, workspaceName, showAgent = true }: {
  s: ChatSession
  workspaceName?: string
  /** Off inside an agent's own group, where its name is the heading. */
  showAgent?: boolean
}): JSX.Element {
  const desktop = useDesktop()
  const state = sessionState(s)
  const label = sessionLabel(s)
  const to = desktop ? `/ide/${s.id}` : scopedPath(s.workspace, `/sessions/${s.id}`)
  return (
    <div
      className="grid grid-cols-[8px_minmax(0,1fr)_auto] items-center gap-2 border-t border-border py-1.5 pl-5 pr-3 text-[13px] hover:bg-muted sm:grid-cols-[8px_minmax(0,1fr)_auto_auto_minmax(2.25rem,auto)]"
      data-testid="session-row"
    >
      <StateDot tone={sessionDisplay(s).tone} />
      <Link to={to} title={label} className="truncate text-foreground hover:text-primary">
        {s.sensitive && <PrivateMark className="mr-1" />}
        {label}
        {s.waiting_on_you && state === 'yours' && <span className="ml-2 text-[11px] text-warning">needs an answer</span>}
        {sessionDisplay(s).delayed && (
          <DelayedMark id={s.id} workspace={s.workspace} delayed={sessionDisplay(s).delayed!} testPrefix="home-delayed"
            className="ml-2" />
        )}
      </Link>
      <span className="hidden max-w-[160px] truncate text-[11px] sm:inline">
        {showAgent && s.agent_slug ? <ActorChip actor={{ kind: 'agent', slug: s.agent_slug }} workspace={s.workspace} /> : ''}
      </span>
      <span className="hidden max-w-[120px] truncate text-[11px] text-muted-foreground sm:inline">{workspaceName ?? ''}</span>
      <SessionActivity session={s} age={shortAge(s.last_activity_at, new Date())} />
    </div>
  )
}

function AttentionRow({ item, workspaceName, onAct, onHide }: {
  item: AttentionRow
  workspaceName?: string
  onAct: (i: AttentionRow, a: 'approve' | 'decline' | 'reply' | 'handback', comment?: string) => Promise<void>
  onHide: (items: AttentionRow[], days?: number) => Promise<void>
}): JSX.Element {
  const [replying, setReplying] = useState(false)
  const [text, setText] = useState('')
  // A task is acted on by its key; a row without one (another kind) only opens.
  const canTask = item.kind === 'task' && Boolean(item.target.key)
  const meta = [item.target.key, item.project, workspaceName].filter(Boolean).join(' · ')
  const nameOf = useAgentName(item.workspace)
  const starts = item.agent_slug ? `${nameOf(item.agent_slug)} starts on it now` : 'it moves to In progress now'

  return (
    <div className="group border-t border-border px-3 py-2.5 first:border-t-0 hover:bg-card/60" data-testid="attention-row">
      {/* Wraps: on a phone the actions drop below the text instead of squeezing it. */}
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <KindBadge kind={item.kind} />
        <div className="min-w-48 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2">
            <Link to={item.url} className="text-[13px] font-medium text-foreground hover:text-primary">{item.private && <PrivateMark className="mr-1" />}{item.title}</Link>
            <span className="text-[12px] text-warning">{item.reason}</span>
          </div>
          {item.body && <p className="mt-0.5 line-clamp-2 text-[12px] text-foreground-secondary">{item.body}</p>}
          <div className="mt-0.5 text-[11px] text-muted-foreground">
            {item.agent_slug && <><ActorChip actor={{ kind: 'agent', slug: item.agent_slug }} workspace={item.workspace} className="align-middle" /> · </>}
            {meta && <span>{meta} · </span>}
            <span title={new Date(item.last_activity_at).toLocaleString()}>{relativeAge(item.last_activity_at, new Date(), { seconds: false })}</span>
          </div>
          {canTask && item.actions.includes('approve') && (
            <div className="mt-0.5 text-[11px] text-muted-foreground">Start now: {starts}.</div>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1 pl-15 text-[12px] sm:pl-0">
          {canTask && item.actions.includes('approve') && (
            <button type="button" onClick={() => void onAct(item, 'approve')} title={`Approve and start: ${starts}`}
              className="rounded bg-primary px-2 py-0.5 font-medium text-primary-foreground hover:bg-primary/90">Start now</button>
          )}
          {canTask && item.actions.includes('decline') && (
            <button type="button" onClick={() => void onAct(item, 'decline')}
              className="rounded border border-border px-2 py-0.5 text-foreground-secondary hover:bg-muted">Decline</button>
          )}
          {canTask && item.actions.includes('handback') && (
            <button type="button" onClick={() => void onAct(item, 'handback')}
              title={item.agent_slug ? `You did what it was waiting on: ${nameOf(item.agent_slug)} checks it and carries on` : 'You did what it was waiting on'}
              className="rounded bg-primary px-2 py-0.5 font-medium text-primary-foreground hover:bg-primary/90">Did my part</button>
          )}
          {canTask && item.actions.includes('reply') && (
            <button type="button" onClick={() => setReplying((v) => !v)}
              className="rounded border border-border px-2 py-0.5 text-foreground-secondary hover:bg-muted">Reply</button>
          )}
          {!canTask && (
            <Link to={item.url} className="rounded border border-border px-2 py-0.5 text-foreground-secondary hover:bg-muted">Open</Link>
          )}
          <button type="button" onClick={() => void onHide([item])}
            title="Off your Home only. Nothing is closed or decided and nobody is told. It comes back when something new happens on it."
            className="rounded px-2 py-0.5 text-muted-foreground hover:bg-muted hover:text-foreground">Hide</button>
        </div>
      </div>
      {replying && (
        <form
          className="mt-2 flex gap-2 sm:pl-15"
          onSubmit={(e) => {
            e.preventDefault()
            if (text.trim()) void onAct(item, 'reply', text.trim())
          }}
        >
          <input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder={`Reply to ${item.agent_slug}…`}
            className="min-w-0 flex-1 rounded border border-input bg-input px-2 py-1 text-[13px] text-foreground" />
          <button type="submit" className="rounded bg-primary px-2.5 py-1 text-[12px] font-medium text-primary-foreground">Send</button>
        </form>
      )}
    </div>
  )
}

/** Projects you own, across your workspaces — what you are steering. */
function YourProjects(): JSX.Element | null {
  const { workspaces } = useWorkspace()
  const [projects, setProjects] = useState<ProjectOut[] | null>(null)

  useEffect(() => {
    if (!workspaces.length) return
    let cancelled = false
    // A user-level read: the server reads each organisation on its own.
    apiV2.GET('/api/me/projects/', { params: { query: { status: 'active' } } })
      .then((r) => !cancelled && setProjects(r.data ? (Array.from(r.data) as ProjectOut[]) : []))
      .catch(() => !cancelled && setProjects([]))
    return () => {
      cancelled = true
    }
  }, [workspaces])

  const mine = [...(projects ?? [])]
    .sort((a, b) => b.waiting_task_count - a.waiting_task_count || Date.parse(b.updated_at) - Date.parse(a.updated_at))
    .slice(0, 8)

  return (
    <div>
      <h2 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Your projects</h2>
      {projects && mine.length === 0 && <p className="text-[12px] text-muted-foreground">No active projects you own.</p>}
      <ul className="flex flex-col divide-y divide-border rounded border border-border">
        {mine.map((p) => (
          <li key={p.id} className="px-2.5 py-1.5">
            <Link to={p.url} className="block truncate text-[13px] text-foreground hover:text-primary">{p.name}</Link>
            <div className="text-[11px] text-muted-foreground">
              {p.agent_slug && <><ActorChip actor={{ kind: 'agent', slug: p.agent_slug }} workspace={p.workspace} className="align-middle" /> · </>}
              {p.open_task_count} open
              {p.waiting_task_count > 0 && <span className="text-warning"> · {p.waiting_task_count} asking someone</span>}
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
