import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react'
import { isFolded, withFold } from '@/components/sessions/sessionBundle'
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { clsx } from 'clsx'
import { ChevronDown, ChevronUp, Menu, MoreHorizontal } from 'lucide-react'
import { WorkbenchRail, WorkbenchShell } from 'canopy-ui'
import {
  Button,
  Chip,
  confirmAction,
  Dialog,
  DialogContent,
  DialogTitle,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuShortcut,
  DropdownMenuTrigger,
  IconButton,
} from 'canopy-ui/ui'
import { setAppBarHidden, useAppBarHidden } from '@/components/AppLayout/appBarStore'
import { useIsPhone } from '@/hooks/useIsPhone'
import {
  archiveSession,
  closeSession,
  setSessionOwnership,
  stopSession,
  transferSession,
  unarchiveSession,
  type ChatSession,
} from '@/api/chat'
import { NewChatMenu, type NewChatTarget } from '@/components/chat/NewChatMenu'
import { repoChoices } from '@/components/chat/runnerEligibility'
import { copyText } from 'canopy-ui/lib'
import { ChatPage } from '@/pages/ChatPage'
import { AskAboutSessionPanel } from '@/components/chat/AskAboutSession'
import { closeResultMessage } from '@/components/chat/closeAction'
import { BundleContextMenu, SessionContextMenu, type IdeAction } from './SessionContextMenu'
import { scopedPath } from '@/lib/scopedLinks'
import { SessionInfoPanel } from '@/components/chat/SessionInfoPanel'
import { AddRepoToRunnerDialog } from '@/components/supervisor/AddRepoToRunnerDialog'
import { useCloseReview } from './useCloseReview'
import { runnerChips } from './runnerChips'
import { parkedByRunner } from '@/components/supervisor/feedRules'
import { RunnerNotice } from '@/components/supervisor/RunnerNotice'
import { SessionFilterBar, sourceChips } from '@/components/sessions/SessionFilterBar'
import { useAuth } from '@/auth/AuthProvider'
import { IdeTree, STATE_LABEL, StateDot, sessionLabel } from './SessionTree'
import { LIST_LIMIT, POLL_MS, useIdeData } from './useIdeData'
import { RAIL_DEFAULT, clampRail, useIdePrefs } from './useIdePrefs'
import {
  DEFAULT_FILTERS,
  IDE_STATES,
  buildTree,
  childLinks,
  collapsedIds,
  hostId,
  deleteConsequence,
  sessionBelow,
  type IdeFilters,
  type IdeState,
} from './ideTree'

/** The rail's header is dense: its chips sit on one line with the counts. */
const IDE_CHIP = 'min-h-6 border-transparent px-1 text-[11px]'

/**
 * /ide — an emdash-style session viewer across every runner and login:
 * a tree of emdash projects (repos and agents) with their sessions, each row
 * showing what the server reports about it, and the open session on the right.
 *
 * It shows data, not verdicts: every filter is a plain on/off toggle over a
 * reported field, and nothing ranks one session above another.
 */

export function IdePage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const {
    filters: savedFilters,
    setFilters: setSavedFilters,
    collapsed,
    setCollapsed,
    collapsedLinks,
    setCollapsedLinks,
    railWidth,
    setRailWidth,
    railHidden,
    setRailHidden,
  } = useIdePrefs()
  // `?agent=` (an agent page's "All sessions"): that agent's sessions only, until
  // "Show all". It has filters of its own, never saved: everyone's sessions with that
  // agent, whatever your saved filters hide.
  const [params] = useSearchParams()
  const [onlyAgent, setOnlyAgent] = useState(() => params.get('agent'))
  const [agentFilters, setAgentFilters] = useState<IdeFilters>({
    ...DEFAULT_FILTERS,
    states: { yours: true, working: true, done: true },
  })
  const filters = onlyAgent ? agentFilters : savedFilters
  const setFilters = onlyAgent ? setAgentFilters : setSavedFilters
  const state = filters.archived ? 'all' : 'active'
  const {
    sessions,
    runners,
    agents,
    loading,
    error,
    now,
    note,
    setNote,
    closing,
    trackClose,
    refresh,
    live,
  } = useIdeData(state)
  const appBarHidden = useAppBarHidden()
  const me = useAuth().user?.email ?? null
  // A phone shows the list OR the chat, each on the whole screen: the list until a
  // session is picked, then the chat, with a bar at the top to open the list again.
  // Every pick (the open session again included) folds the list. Not a saved
  // preference: the desktop rail's `railHidden` is.
  const phone = useIsPhone()
  // The list is open for the navigation it was opened on; the next one closes it.
  const locationKey = useLocation().key
  const [listOpenAt, setListOpenAt] = useState<string | null>(null)
  const setPhoneList = (open: boolean) => setListOpenAt(open ? locationKey : null)
  const listShown = phone ? !id || listOpenAt === locationKey : !railHidden
  const searchRef = useRef<HTMLInputElement>(null)
  const [menu, setMenu] = useState<{ session: ChatSession; x: number; y: number } | null>(null)
  const [bundleMenu, setBundleMenu] = useState<{ title: string; sessions: ChatSession[]; x: number; y: number } | null>(null)

  // ⌘B / Ctrl-B hides the rail; "/" jumps to the filter box (not while typing).
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'b') {
        e.preventDefault()
        setRailHidden((h) => !h)
        return
      }
      const t = e.target as HTMLElement | null
      const typing = t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))
      if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault()
        setRailHidden(false)
        requestAnimationFrame(() => searchRef.current?.focus())
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [setRailHidden])

  // Every runner you can see, plus any a visible session is bound to (a
  // teammate's box you cannot list), plus "no runner" for web chats; a runner
  // fleet is one row with its runners under it (`runnerChips`).
  const chips = useMemo(() => runnerChips(runners, sessions, filters.archived), [runners, sessions, filters.archived])
  const runnerNotices = useMemo(() => parkedByRunner(sessions, runners), [sessions, runners])
  // Each agent (or agentless repo) with a listed session, for the "Agents & repos" filter.
  const sources = useMemo(() => {
    const names = new Map(agents.map((a) => [a.slug, a.name] as const))
    const listed = filters.archived ? sessions : sessions.filter((s) => s.status !== 'archived')
    return sourceChips(listed, (s) => (s.agent_slug ? names.get(s.agent_slug) ?? s.agent_slug : s.project || s.emdash_project || 'no agent'))
  }, [agents, sessions, filters.archived])

  const tree = useMemo(() => buildTree(onlyAgent ? sessions.filter((s) => s.agent_slug === onlyAgent) : sessions, filters, undefined, me), [sessions, onlyAgent, filters, me])
  // What each folder's + starts a session with: the agent of that name, else a
  // repo some online runner holds. A folder with neither gets no +.
  const repos = useMemo(() => repoChoices(runners), [runners])
  const folderTarget = (key: string, isAgent: boolean): NewChatTarget | null => {
    const agent = isAgent ? agents.find((a) => a.slug === key) : undefined
    if (agent) return { kind: 'agent', agent }
    const project = repos.find((r) => r.slug === key)
    return project ? { kind: 'project', project } : null
  }
  // A session made here opens with its title being named.
  const [justCreated, setJustCreated] = useState<string | null>(null)
  const [renamingId, setRenamingId] = useState<string | null>(null)
  // The session whose Session info dialog is open (the row menu's "Session info…").
  const [infoId, setInfoId] = useState<string | null>(null)
  // The session being asked about (the row menu's "Ask an agent about this…").
  const [askAbout, setAskAbout] = useState<ChatSession | null>(null)
  // "Add repo": ask one of your laptops to clone a repo and add it to emdash.
  const [addRepo, setAddRepo] = useState(false)
  useEffect(() => {
    if (justCreated && id !== justCreated) setJustCreated(null)
  }, [id, justCreated])
  const onCreated = (s: ChatSession) => {
    void refresh()
    setJustCreated(s.id)
    navigate(`/ide/${s.id}`)
  }
  const shown = useMemo(() => tree.flatMap((f) => f.sessions), [tree])
  const collapsedKids = useMemo(() => collapsedIds(sessions, filters, me), [sessions, filters, me])
  const links = useMemo(() => childLinks(sessions, filters, collapsedKids), [sessions, filters, collapsedKids])
  // A session opened here that the list does not hold yet — a fork just made
  // from the open chat — is fetched now, not on the next poll, and its folder
  // opened, so it shows highlighted in its place and linked under its parent.
  const fetchedFor = useRef<string | null>(null)
  useEffect(() => {
    if (!id || loading || fetchedFor.current === id || sessions.some((s) => s.id === id)) return
    fetchedFor.current = id
    void refresh()
  }, [id, loading, sessions, refresh])
  const toggleLinks = (sessionId: string) =>
    setCollapsedLinks((prev) => {
      const next = new Set(prev)
      if (next.has(sessionId)) next.delete(sessionId)
      else next.add(sessionId)
      return next
    })
  // Once per opened session (adjusted during render, not in an effect), so a
  // folder collapsed by hand afterwards stays collapsed.
  // A managed child has no row of its own, only a link under the top row of its
  // chain: then it is that row's folder that opens, and its links with it.
  const openHost = shown.some((s) => s.id === id)
    ? id
    : id && collapsedKids.has(id) ? hostId(new Map(sessions.map((s) => [s.id, s])), collapsedKids, id) : undefined
  const openFolderOf = tree.find((f) => f.sessions.some((s) => s.id === openHost))?.key
  const [revealed, setRevealed] = useState<string | null>(null)
  if (id && openFolderOf !== undefined && revealed !== id) {
    setRevealed(id)
    if (isFolded(collapsed, openFolderOf)) setCollapsed((c) => withFold(c, openFolderOf, false))
    if (openHost && openHost !== id && collapsedLinks.has(openHost)) toggleLinks(openHost)
  }
  // Sessions the filters keep out of the tree. Said in the list itself, with a
  // way back: a runner switched off weeks ago otherwise reads as "no sessions".
  const filteredOut = sessions.filter(
    (s) => (filters.archived || s.status !== 'archived') && !collapsedKids.has(s.id),
  ).length - shown.length
  const showAll = () => {
    if (onlyAgent) return setOnlyAgent(null)
    setFilters((f) => ({ ...DEFAULT_FILTERS, archived: f.archived }))
  }
  // The agent panel's close review reads what is on screen, as you.
  useCloseReview(shown, state)
  const totals = useMemo(() => {
    const t: Record<IdeState, number> = { working: 0, yours: 0, done: 0 }
    for (const f of tree) for (const k of IDE_STATES) t[k] += f.counts[k]
    return t
  }, [tree])

  const toggleState = (k: IdeState) => setFilters((f) => ({ ...f, states: { ...f.states, [k]: f.states[k] === false } }))
  const toggleFolder = (key: string) =>
    setCollapsed((prev) => withFold(prev, key, !isFolded(prev, key)))

  const allCollapsed = tree.length > 0 && tree.every((f) => isFolded(collapsed, f.key))
  const setAllCollapsed = (on: boolean) => setCollapsed((c) => tree.reduce((acc, f) => withFold(acc, f.key, on), c))

  const visibleRows = () => tree.flatMap((f) => (isFolded(collapsed, f.key) ? [] : f.sessions))

  // Up/down walks the visible rows while focus is in the tree.
  const onTreeKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    const visible = visibleRows()
    if (!visible.length) return
    e.preventDefault()
    const i = visible.findIndex((s) => s.id === id)
    const next = e.key === 'ArrowDown' ? Math.min(visible.length - 1, i + 1) : Math.max(0, i < 0 ? 0 : i - 1)
    navigate(`/ide/${visible[next].id}`)
  }

  const startDrag = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    const startX = e.clientX
    const startW = railWidth
    const move = (ev: PointerEvent) => setRailWidth(clampRail(startW + ev.clientX - startX))
    const up = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
      document.body.style.removeProperty('cursor')
      document.body.style.removeProperty('user-select')
    }
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
  }

  const dismissMenu = useCallback(() => {
    setMenu(null)
    setBundleMenu(null)
  }, [])
  const label = sessionLabel
  const failed = (e: unknown, fallback: string) =>
    setNote({ text: e instanceof Error ? e.message : fallback, error: true })

  // A close was accepted: say so, and if it was the open session, leave it now.
  // A relayed one is not finished until its runner reports, but the row says
  // that (marked, then gone, or an error in the note), so the transcript of a
  // session you just closed has no reason to stay up.
  const afterClose = (s: ChatSession, relayed: boolean) => {
    if (relayed) trackClose([s.id], `Deleting “${label(s)}” on ${s.runner_name ?? 'its runner'}…`, `Deleted “${label(s)}”`)
    else setNote({ text: `Deleted “${label(s)}”`, error: false })
    if (s.id !== id) return
    const below = sessionBelow(visibleRows(), s.id, closing)
    navigate(below ? `/ide/${below.id}` : '/ide', { replace: true })
  }

  const runAction = async (s: ChatSession, a: IdeAction) => {
    setMenu(null)
    const url = `${window.location.origin}/ide/${s.id}`
    try {
      switch (a.kind) {
        case 'open-tab':
          window.open(url, '_blank', 'noopener')
          return
        case 'copy-link':
          setNote(
            (await copyText(url))
              ? { text: 'Link copied', error: false }
              : { text: 'Could not copy — the clipboard is blocked here', error: true },
          )
          return
        case 'copy-join-link':
          setNote(
            (await copyText(`${window.location.origin}${scopedPath(s.workspace, `/sessions/${s.id}`)}`))
              ? { text: `Join link for “${label(s)}” copied`, error: false }
              : { text: 'Could not copy — the clipboard is blocked here', error: true },
          )
          return
        case 'rename':
          setRenamingId(s.id)
          return
        case 'info':
          setInfoId(s.id)
          return
        case 'ask-about':
          setAskAbout(s)
          return
        case 'open-desktop':
          window.location.href = a.href
          setNote({ text: `Opening “${label(s)}” in Claude desktop`, error: false })
          return
        case 'stop': {
          const r = await stopSession(s.id)
          setNote({ text: r.cancelled ? `Stopped “${label(s)}”` : `Asked ${s.runner_name ?? 'its runner'} to interrupt “${label(s)}”`, error: false })
          break
        }
        case 'transfer-fleet': {
          const r = await transferSession(s.id, { fleet: a.fleet.id })
          setNote({
            text:
              r.status === 'moved'
                ? `Moved “${label(s)}” to ${r.runner || a.fleet.name}`
                : `Transfer to ${a.fleet.name} is waiting on ${r.approvers?.join(', ') || 'its admin'}`,
            error: false,
          })
          break
        }
        case 'transfer': {
          const r = await transferSession(s.id, a.runner.id)
          setNote({
            text:
              r.status === 'moved'
                ? `Moved “${label(s)}” to ${r.runner || a.runner.name}`
                : `Transfer to ${a.runner.name} is waiting on ${r.approvers?.join(', ') || 'its admin'}`,
            error: false,
          })
          break
        }
        case 'archive':
          await archiveSession(s.id)
          setNote({ text: `Archived “${label(s)}”`, error: false })
          break
        case 'take-over':
          await setSessionOwnership(s.id, { ownership: 'handoff' })
          setNote({ text: `“${label(s)}” is yours to drive now`, error: false })
          break
        case 'hand-back':
          await setSessionOwnership(s.id, { ownership: 'managed' })
          setNote({ text: `Handed “${label(s)}” back to ${s.owner_agent_slug ?? 'its agent'}`, error: false })
          break
        case 'unarchive':
          await unarchiveSession(s.id)
          setNote({ text: `Unarchived “${label(s)}”`, error: false })
          break
        case 'close': {
          const working = s.running ? ' It is still working.' : ''
          if (!(await confirmAction({ title: `Delete “${label(s)}”?`, body: `${working} ${deleteConsequence(s)}`.trim(), action: 'Delete', destructive: true }))) return
          const r = await closeSession(s.id)
          const message = closeResultMessage(r, s)
          if (message) {
            setNote({ text: message, error: true })
            return
          }
          afterClose(s, r.closing)
          break
        }
      }
      void refresh()
    } catch (e) {
      failed(e, 'That did not work')
    }
  }

  // Every session of one team email at once. One that refuses is named; the rest still go.
  const runBundle = async (title: string, rows: ChatSession[], kind: 'archive' | 'close') => {
    setBundleMenu(null)
    const n = rows.length === 1 ? '1 session' : `${rows.length} sessions`
    if (kind === 'close') {
      const working = rows.filter((s) => s.running).length
      const still = working ? ` ${working} still working.` : ''
      if (!(await confirmAction({ title: `Delete ${n} of “${title}”?`, body: `${still} This stops them on their runners.`.trim(), action: 'Delete', destructive: true }))) return
    }
    const refused: string[] = []
    const gone: ChatSession[] = []
    const relayed: string[] = []
    await Promise.all(
      rows.map(async (s) => {
        try {
          if (kind === 'archive') await archiveSession(s.id)
          else {
            const r = await closeSession(s.id)
            const why = closeResultMessage(r, s)
            if (why) throw new Error(why)
            if (r.closing) relayed.push(s.id)
          }
          gone.push(s)
        } catch (e) {
          refused.push(`${s.agent_slug ?? label(s)}: ${e instanceof Error ? e.message : 'that did not work'}`)
        }
      }),
    )
    const did = kind === 'archive' ? 'Archived' : 'Deleted'
    if (relayed.length) trackClose(relayed, `Deleting ${n} of “${title}”…`, `${did} “${title}”`)
    else if (!refused.length) setNote({ text: `${did} “${title}”`, error: false })
    if (refused.length) setNote({ text: `${did} ${gone.length} of ${rows.length}. ${refused.join(' · ')}`, error: true })
    if (kind === 'close' && gone.some((s) => s.id === id)) {
      const leaving = { ...closing, ...Object.fromEntries(gone.map((s) => [s.id, true])) }
      const below = id ? sessionBelow(visibleRows(), id, leaving) : null
      navigate(below ? `/ide/${below.id}` : '/ide', { replace: true })
    }
    void refresh()
  }

  const header = (
    <div className="flex flex-col gap-1 px-2 py-1.5">
      <div className="flex items-center gap-1.5">
        <IconButton
          label={appBarHidden ? 'Show the app bar' : 'Hide the app bar for more room'}
          aria-pressed={appBarHidden}
          onClick={() => setAppBarHidden(!appBarHidden)}
          data-testid="ide-appbar-toggle"
        >
          <Menu className="h-3.5 w-3.5" aria-hidden />
        </IconButton>
        <span className="text-[13px] font-semibold text-foreground">IDE</span>
        <span className="text-[11px] tabular-nums text-muted-foreground" data-testid="ide-totals">
          {shown.length}
        </span>
        {sessions.length >= LIST_LIMIT && (
          <span
            className="text-[11px] text-warning"
            title={`The list returns at most ${LIST_LIMIT} sessions per organisation; older ones are not shown.`}
          >
            capped
          </span>
        )}
        <NewChatMenu
          agents={agents}
          runners={runners}
          label="New session"
          className="ml-auto h-6 shrink-0 px-1.5 text-[12px]"
          onError={(message) => setNote({ text: message, error: true })}
          onCreated={onCreated}
        />
        <span
          aria-label={live ? 'live' : 'polling'}
          className={clsx('shrink-0 text-[11px]', live ? 'text-success' : 'text-muted-foreground')}
          title={live ? 'Updates as runners report' : `Live updates unavailable — polling every ${POLL_MS / 1000}s`}
        >
          {live ? '●' : '○'}
        </span>
        {/* A phone's list covers the open chat; this goes back to it. */}
        {(id || !phone) && (
        <IconButton
          size="md"
          label={phone ? 'Back to the chat' : 'Hide the session list'}
          onClick={() => (phone ? setPhoneList(false) : setRailHidden(true))}
          data-testid="ide-rail-hide"
          className="md:hidden"
        >
          <ChevronUp className="h-4 w-4" aria-hidden />
        </IconButton>
        )}
      </div>
      {/* The totals ARE the state filters: a count struck through is hidden.
          They have a line of their own, so they stay on one line on a narrow rail. */}
      <div className="flex flex-wrap items-center gap-0.5" data-testid="ide-state-totals">
        {IDE_STATES.map((k) => (
          <button
            key={k}
            type="button"
            aria-pressed={filters.states[k] !== false}
            onClick={() => toggleState(k)}
            data-testid={`ide-state-${k}`}
            title={`${filters.states[k] !== false ? 'Hide' : 'Show'} ${STATE_LABEL[k]} sessions`}
            className={clsx(
              'inline-flex items-center gap-1 whitespace-nowrap rounded px-1 py-0.5 text-[11px] tabular-nums hover:bg-muted',
              filters.states[k] !== false
                ? 'text-foreground-secondary'
                : 'text-muted-foreground line-through decoration-muted-foreground/50',
            )}
          >
            <StateDot state={k} />
            {totals[k]} {STATE_LABEL[k]}
          </button>
        ))}
        <Chip
          className={IDE_CHIP}
          pressed={Boolean(filters.unseenOnly)}
          onPressedChange={(unseenOnly) => setFilters((f) => ({ ...f, unseenOnly }))}
          data-testid="ide-unseen-only"
          title={filters.unseenOnly ? 'Show every session' : 'Show only sessions with something new since you last opened them'}
        >
          Unseen
        </Chip>
        <Chip
          className={IDE_CHIP}
          pressed={filters.sort === 'yours-first'}
          onPressedChange={(on) => setFilters((f) => ({ ...f, sort: on ? 'yours-first' : 'activity' }))}
          data-testid="ide-sort-yours-first"
          title={
            filters.sort === 'yours-first'
              ? 'Sort by latest activity'
              : 'Your move first, the one waiting longest at the top'
          }
        >
          Your move first
        </Chip>
      </div>
      {/* Your own paused/offline box, once per runner — the sessions on it stay `working`. */}
      {runnerNotices.length > 0 && <RunnerNotice groups={runnerNotices} testId="ide-parked" />}

      <SessionFilterBar
        filters={filters}
        setFilters={setFilters}
        runners={chips}
        sources={sources}
        archived
        searchRef={searchRef}
        testIdPrefix="ide"
      >
        <DropdownMenu>
          <DropdownMenuTrigger
            aria-label="More"
            data-testid="ide-more"
            className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
          >
            <MoreHorizontal className="h-3.5 w-3.5" aria-hidden />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-48">
            {/* Here rather than in the header row: a second button there squeezed
                the state counts under it on a narrow rail. */}
            <DropdownMenuItem
              className="text-[12px]"
              onClick={() => setAddRepo(true)}
              title="Add a repo to one of your laptop runners, as an emdash project"
              data-testid="ide-add-repo"
            >
              Add repo…
            </DropdownMenuItem>
            <DropdownMenuItem className="text-[12px]" onClick={() => setAllCollapsed(!allCollapsed)}>
              {allCollapsed ? 'Expand all projects' : 'Collapse all projects'}
            </DropdownMenuItem>
            <DropdownMenuItem className="text-[12px]" onClick={() => setRailHidden(true)}>
              Hide the session list
              <DropdownMenuShortcut>⌘B</DropdownMenuShortcut>
            </DropdownMenuItem>
            <DropdownMenuItem className="text-[12px]" onClick={() => setAppBarHidden(!appBarHidden)}>
              {appBarHidden ? 'Show the app bar' : 'Hide the app bar'}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </SessionFilterBar>
      {note && (
        <div
          className={clsx('flex items-start gap-2 text-[11px]', note.error ? 'text-destructive' : 'text-muted-foreground')}
          data-testid="ide-note"
        >
          <span className="min-w-0 flex-1">{note.text}</span>
          <button type="button" onClick={() => setNote(null)} className="shrink-0 hover:text-foreground" aria-label="Dismiss">
            ×
          </button>
        </div>
      )}
    </div>
  )

  return (
    <WorkbenchShell>
      {/* An open conversation brings its own heading. */}
      {!id && <h1 className="sr-only">Sessions</h1>}
      {listShown && (
      <div
        // The dragged width is the desktop rail's; on a phone the list takes the screen.
        className="relative flex min-h-0 w-full flex-1 md:w-[var(--ide-rail-w)] md:flex-none md:shrink-0"
        style={{ '--ide-rail-w': `${railWidth}px` } as CSSProperties}
        data-testid="ide-rail"
      >
      <WorkbenchRail width="md:w-full" className="min-w-0 flex-1 max-h-none border-b-0" header={header}>
        <IdeTree
          id={id}
          tree={tree}
          sessions={sessions}
          loading={loading}
          error={error}
          now={now}
          collapsed={collapsed}
          toggleFolder={toggleFolder}
          folderTarget={folderTarget}
          agents={agents}
          runners={runners}
          onCreated={onCreated}
          onError={(message) => setNote({ text: message, error: true })}
          closing={closing}
          links={links}
          collapsedLinks={collapsedLinks}
          toggleLinks={toggleLinks}
          menuSessionId={menu?.session.id}
          onRowMenu={(session, x, y) => setMenu({ session, x, y })}
          onBundleMenu={(folder, x, y) => setBundleMenu({ title: folder.label, sessions: folder.sessions, x, y })}
          renamingId={renamingId}
          onRename={setRenamingId}
          onChanged={() => void refresh()}
          filteredOut={filteredOut}
          showAll={showAll}
          onKeyDown={onTreeKey}
        />
      </WorkbenchRail>
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize the session list"
        title="Drag to resize · double-click to reset"
        data-testid="ide-rail-resize"
        onPointerDown={startDrag}
        onDoubleClick={() => setRailWidth(RAIL_DEFAULT)}
        className="absolute inset-y-0 -right-1 z-10 hidden w-2 cursor-col-resize hover:bg-primary/30 active:bg-primary/40 md:block"
      />
      </div>
      )}
      {!listShown && !phone && (
        <button
          type="button"
          onClick={() => setRailHidden(false)}
          title="Show the session list (⌘B)"
          aria-label="Show the session list"
          data-testid="ide-rail-show"
          className="flex w-5 shrink-0 items-start justify-center border-r border-border pt-2 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          ›
        </button>
      )}
      {!listShown && phone && (
        // Phone: a bar across the top of the chat, where the list was.
        <div className="flex shrink-0 items-center gap-1 border-b border-border px-1" data-testid="ide-phone-bar">
          <IconButton
            size="md"
            label={appBarHidden ? 'Show the app bar' : 'Hide the app bar for more room'}
            aria-pressed={appBarHidden}
            onClick={() => setAppBarHidden(!appBarHidden)}
            data-testid="ide-phone-appbar"
          >
            <Menu className="h-4 w-4" aria-hidden />
          </IconButton>
          <Button
            onClick={() => setPhoneList(true)}
            aria-label="Show the session list"
            data-testid="ide-rail-show"
            variant="ghost" size="sm" className="min-w-0 flex-1 text-muted-foreground"
          >
            <ChevronDown className="h-4 w-4" aria-hidden />
            <span className="font-semibold text-foreground">Sessions</span>
            <span className="tabular-nums">{shown.length}</span>
          </Button>
        </div>
      )}
      {/* Under a phone's open list the chat stays mounted, its draft and place kept. */}
      <div className={clsx('ide-dense min-h-0 min-w-0 flex-1', phone && listShown && 'hidden')}>
        {id ? (
          <ChatPage
            key={id}
            editTitle={id === justCreated}
            onTitleChange={() => void refresh()}
            onLeave={(relayed) => {
              const open = sessions.find((s) => s.id === id)
              if (open) afterClose(open, relayed)
              else navigate('/ide', { replace: true })
              void refresh()
            }}
            sessionPath={(s) => `/ide/${encodeURIComponent(s.id)}`}
          />
        ) : (
          <div className="flex h-full items-center justify-center p-8 text-sm text-muted-foreground">
            Pick a session on the left.
          </div>
        )}
      </div>
      {menu && (
        <SessionContextMenu
          session={menu.session}
          x={menu.x}
          y={menu.y}
          runners={runners}
          me={me}
          onAction={(a) => void runAction(menu.session, a)}
          onDismiss={dismissMenu}
        />
      )}
      {bundleMenu && (
        <BundleContextMenu
          {...bundleMenu}
          onArchive={(rows) => void runBundle(bundleMenu.title, rows, 'archive')}
          onClose={(rows) => void runBundle(bundleMenu.title, rows, 'close')}
          onDismiss={dismissMenu}
        />
      )}
      {addRepo && (
        <AddRepoToRunnerDialog open onClose={() => setAddRepo(false)} runners={runners} agents={agents} />
      )}
      <Dialog open={infoId !== null} onOpenChange={(open: boolean) => !open && setInfoId(null)}>
        <DialogContent className="w-[calc(100%-2rem)] max-w-2xl bg-card">
          <DialogTitle className="text-sm font-semibold text-foreground">Session info</DialogTitle>
          {infoId && <SessionInfoPanel sessionId={infoId} />}
        </DialogContent>
      </Dialog>
      <Dialog open={askAbout !== null} onOpenChange={(open: boolean) => !open && setAskAbout(null)}>
        <DialogContent className="w-[calc(100%-2rem)] max-w-md bg-card">
          <DialogTitle className="text-sm font-semibold text-foreground">Ask an agent about this session</DialogTitle>
          {askAbout && (
            <AskAboutSessionPanel session={askAbout} label={label(askAbout)} onDone={() => setAskAbout(null)} />
          )}
        </DialogContent>
      </Dialog>
    </WorkbenchShell>
  )
}

export default IdePage


