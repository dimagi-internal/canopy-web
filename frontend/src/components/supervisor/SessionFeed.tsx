import { useCallback, useMemo, useState, type JSX, type KeyboardEvent } from 'react'
import { Link } from 'react-router-dom'
import { Button, buttonVariants, Textarea } from 'canopy-ui/ui'
import { closeSession, listSessions, sendMessage, type ChatSession } from '@/api/chat'
import type { AgentOut } from '@/api/agents'
import { Markdown } from '@/components/Markdown'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'
import { CLOSE_POLL_MS, closeFailure, closeIntent, closeResultMessage, settleClosing } from '@/components/chat/closeAction'
import { CloseFailedNote } from '@/components/chat/CloseFailedNote'
import { SessionTitle, sessionTitle } from '@/components/chat/privateConversation'
import { NewChatMenu } from '@/components/chat/NewChatMenu'
import { TurnModeBadge } from '@/components/chat/TurnModeBadge'
import { DropdownMenuCheckboxItem, DropdownMenuSeparator } from 'canopy-ui/ui'
import { useAuth } from '@/auth/AuthProvider'
import { SessionFilterBar, sourceChips } from '@/components/sessions/SessionFilterBar'
import { useStoredFilters } from '@/components/sessions/useStoredFilters'
import { childLinks, linkKind, matches } from '@/pages/ide/ideTree'
import { runnerChips } from '@/pages/ide/runnerChips'
import { StateDot } from '@/components/sessions/StateDot'
import { sessionDisplay } from '@/components/sessions/sessionDisplay'
import { statusWord } from '@/lib/statusWords'
import {
  COMPACT_ABOVE, feedCards, feedSessions, parkedByRunner,
  type ParkedGroup, type ParkedRunnerInfo,
} from './feedRules'
import { runnerHref, scopedPath } from '../../lib/scopedLinks'

const POLL_MS = 20_000
// The feed card's one chip style: source, approval mode and status alike.
const CHIP = 'rounded px-1.5 py-0.5 text-[11px] leading-4 font-medium'
// Per-viewer and best-effort: storage can be missing or throw (private window).
const SHOW_AUTO_KEY = 'canopy.supervisor.feed.showAuto'
// The feed's filters: the same model and menu as /ide's, kept apart from them.
const FILTERS_KEY = 'canopy.supervisor.feed.filters.v1'

function readShowAuto(): boolean {
  try {
    return window.localStorage.getItem(SHOW_AUTO_KEY) === '1'
  } catch {
    return false
  }
}

/**
 * The supervisor's main screen: every session that finished a turn (or is
 * blocked on a dialog) and is waiting for your next prompt — what the agent
 * said, rendered, with a reply box right under it. Answer in place, open the
 * chat for the full transcript, or Close it — the same close as the chat page
 * and the session list (ends its emdash task).
 */
export function SessionFeed({
  agents,
  runners = null,
  toolbar = true,
}: {
  agents: AgentOut[] | null
  /** The viewer's fleet, so a runner holding sessions back can be named and linked. */
  runners?: readonly ParkedRunnerInfo[] | null
  /** Show the filter row. Folded away (Supervisor's collapsed header) the filters
   *  still apply, and a line says so while any narrows the feed. */
  toolbar?: boolean
}): JSX.Element {
  const [sessions, setSessions] = useState<ChatSession[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Sent or archived from this screen: hidden at once rather than waiting out
  // the poll, which would otherwise show a card you just dealt with for ~20s.
  // Keyed to the activity stamp it was handled at, not just the id: a runner
  // session can claim your reply, run, and finish its NEXT turn between two
  // polls, and that new reply must not stay hidden behind the old dismissal.
  const [handled, setHandled] = useState<Map<string, string>>(() => new Map())
  // Agents & repos, runners, approval mode, mine — the shared session filters.
  const [filters, setFilters] = useStoredFilters(FILTERS_KEY)
  const me = useAuth().user?.email ?? null
  // Closes relayed to a runner and not yet confirmed (id -> when), and the ones
  // the runner never confirmed. Same contract as the Sessions list's ×: the card
  // stays, marked "Closing…", until the runner has deleted the emdash task and
  // its report retires the session — hiding it at once would be a lie whenever
  // the delete failed.
  const [closing, setClosing] = useState<Record<string, number>>({})
  const [stuck, setStuck] = useState<Set<string>>(() => new Set())
  // Sessions an agent drove on its own (auto mode) are held back unless shown.
  const [showAuto, setShowAuto] = useState(readShowAuto)
  const [newChatError, setNewChatError] = useState<string | null>(null)
  const toggleAuto = useCallback(() => {
    setShowAuto((v) => {
      try {
        window.localStorage.setItem(SHOW_AUTO_KEY, v ? '0' : '1')
      } catch { /* the toggle still works for this visit */ }
      return !v
    })
  }, [])

  const reload = useCallback(() => {
    return listSessions('active', { reply: true })
      .then((rows) => {
        setSessions(rows)
        setError(null)
        setClosing((prev) => {
          if (Object.keys(prev).length === 0) return prev
          const { pending, stuck: late } = settleClosing(prev, rows, Date.now())
          if (late.length > 0) setStuck((s) => new Set([...s, ...late]))
          return pending
        })
        setHandled((prev) => {
          if (prev.size === 0) return prev
          const stamp = new Map(rows.map((s) => [s.id, s.last_activity_at] as const))
          const next = new Map([...prev].filter(([id, at]) => stamp.get(id) === at))
          return next.size === prev.size ? prev : next
        })
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Failed to load'))
  }, [])

  usePolled(reload, { ms: POLL_MS, deps: [reload], refreshOnFocus: true })

  // Watch relayed closes through quickly rather than leaving them to the 20s poll.
  const awaitingClose = Object.keys(closing).length > 0
  usePolled(reload, { ms: CLOSE_POLL_MS, deps: [reload], enabled: awaitingClose, immediate: false })

  const markClosing = useCallback((s: ChatSession) => {
    setStuck((prev) => {
      if (!prev.has(s.id)) return prev
      const next = new Set(prev)
      next.delete(s.id)
      return next
    })
    setClosing((prev) => ({ ...prev, [s.id]: Date.now() }))
  }, [])

  const agentName = useMemo(() => {
    const by = new Map((agents ?? []).map((a) => [a.slug, a.name]))
    return (slug: string | null) => (slug ? by.get(slug) ?? slug : null)
  }, [agents])

  const markHandled = useCallback((s: ChatSession) => {
    setHandled((prev) => new Map(prev).set(s.id, s.last_activity_at))
  }, [])

  if (error && sessions === null) {
    return (
      <p className="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-[13px] text-destructive">
        {error}
      </p>
    )
  }
  if (sessions === null) {
    // Placeholder cards, pulsing: on a slow load a line of grey text read as
    // nothing happening.
    return (
      <div className="flex flex-col gap-3" aria-busy="true" aria-label="Loading sessions" data-testid="feed-loading">
        {[0, 1, 2].map((i) => (
          <div key={i} className="animate-pulse rounded-lg border border-border bg-card p-3">
            <div className="h-4 w-1/3 rounded bg-muted" />
            <div className="mt-2 h-3 w-1/4 rounded bg-muted" />
            <div className="mt-4 h-3 w-full rounded bg-muted" />
            <div className="mt-2 h-3 w-5/6 rounded bg-muted" />
            <div className="mt-4 h-14 w-full rounded bg-muted" />
          </div>
        ))}
      </div>
    )
  }

  const sourceLabel = (s: ChatSession) => agentName(s.agent_slug) ?? (s.project || 'no agent')
  const unhandled = sessions.filter((s) => handled.get(s.id) !== s.last_activity_at)
  const { feed: pending, auto: autoCount } = feedSessions(unhandled, { showAuto })
  const parkedGroups = parkedByRunner(unhandled, runners)
  // The facets list what is on the feed now, counted before filtering, so a
  // row switched off stays in the menu to switch back on.
  const sources = sourceChips(pending, (s) => sourceLabel(s))
  const runnerRows = runnerChips([], pending, false)
  const visible = pending.filter((s) => matches(s, filters, me))
  const filteredOut = pending.length - visible.length
  // One card per conversation: a managed child folds under its parent's card,
  // listed there with the parent's other started sessions — /ide's rule and links.
  const shown = (s: ChatSession) => matches(s, filters, me)
  const { cards } = feedCards(unhandled, visible, shown)
  const links = childLinks(unhandled, filters)
  const onFeed = new Set(visible.map((s) => s.id))
  const compact = cards.length > COMPACT_ABOVE
  // Name the workspace only when the feed spans several — one person's feed
  // crosses every workspace they are in, and then "which one" matters.
  const multiWorkspace = new Set(pending.map((s) => s.workspace)).size > 1
  const now = new Date()

  return (
    <div className="flex flex-col gap-3" data-testid="session-feed">
      {toolbar ? (
        <SessionFilterBar
          filters={filters}
          setFilters={setFilters}
          runners={runnerRows}
          sources={sources}
          placeholder="Filter by title, agent or runner"
          testIdPrefix="feed"
          extraActive={showAuto}
          extra={
            autoCount > 0 || showAuto ? (
              <>
                <DropdownMenuSeparator />
                <DropdownMenuCheckboxItem
                  checked={showAuto}
                  onClick={toggleAuto}
                  data-testid="feed-show-auto"
                  title="Sessions an agent ran on its own, acting without asking first — from a schedule, an email, Slack or a dispatch"
                  className="min-h-9 text-[13px] md:min-h-0 md:text-[12px]"
                >
                  Show auto sessions{autoCount > 0 ? ` (${autoCount})` : ''}
                </DropdownMenuCheckboxItem>
              </>
            ) : null
          }
        >
          <NewChatMenu agents={agents ?? []} onError={setNewChatError} iconOnPhone />
        </SessionFilterBar>
      ) : (
        filteredOut > 0 && (
          <p className="text-[12px] text-muted-foreground" data-testid="feed-filtered-note">
            {filteredOut} session{filteredOut === 1 ? '' : 's'} hidden by your filters.
          </p>
        )
      )}
      {newChatError && <p className="text-[12px] text-destructive">{newChatError}</p>}
      {parkedGroups.length > 0 && <ParkedBanner groups={parkedGroups} />}
      {cards.length === 0 ? (
        <div className="rounded-lg border border-border bg-card p-4 text-center" data-testid="feed-empty">
          <p className="text-sm font-medium text-foreground">You're all caught up</p>
          <p className="mt-1 text-[12px] text-muted-foreground">
            When a session finishes a turn and needs your next prompt, it shows up here.
            {filteredOut > 0 &&
              ` ${filteredOut} session${filteredOut === 1 ? ' is' : 's are'} hidden by your filters.`}
            {!showAuto && autoCount > 0 &&
              ` ${autoCount} session${autoCount === 1 ? '' : 's'} an agent ran on its own ${autoCount === 1 ? 'is' : 'are'} hidden.`}
          </p>
        </div>
      ) : (
        cards.map((s) => (
          <FeedCard
            key={s.id}
            session={s}
            onFeed={onFeed.has(s.id)}
            links={links.get(s.id) ?? []}
            waiting={onFeed}
            source={sourceLabel(s)}
            sourceKind={s.agent_slug ? 'agent' : 'project'}
            workspace={multiWorkspace ? s.workspace : null}
            age={relativeAge(s.last_activity_at, now, { seconds: false })}
            compact={compact}
            closing={s.id in closing}
            stuck={stuck.has(s.id)}
            onHandled={markHandled}
            onClosing={markClosing}
            onClosed={reload}
          />
        ))
      )}
    </div>
  )
}

/**
 * Which runners are holding sessions back, and why — at the TOP of the feed, not
 * a count under it. A pause is somebody's decision (resume it); offline or
 * degraded is a box to go and fix, in the runner's own words.
 */
function ParkedBanner({ groups }: { groups: ParkedGroup[] }): JSX.Element {
  return (
    <div
      className="flex flex-col gap-1.5 rounded-lg border border-warning/30 bg-warning/10 p-3 text-[12px] text-foreground-secondary"
      role="status"
      data-testid="feed-parked"
    >
      {groups.map((g) => {
        const plural = (k: number) => (k === 1 ? '' : 's')
        // Say WHAT is held up — never a bare "waiting". A parked session has a
        // dialog up (it needs you) or a turn queued that this box cannot take.
        const what = [
          g.waiting > 0 ? `${g.waiting} session${plural(g.waiting)} need${g.waiting === 1 ? 's' : ''} you` : '',
          g.queued > 0
            ? `${g.queued}${g.waiting > 0 ? '' : ` session${plural(g.queued)}`} ha${g.queued === 1 ? 's' : 've'} a turn queued`
            : '',
        ]
          .filter(Boolean)
          .join(' and ')
        const name = g.runnerName || 'a runner'
        const state = g.reason === 'paused' ? 'is paused' : "can't take turns"
        const href = g.runner ? runnerHref(g.runner) : '/supervisor?tab=runners'
        return (
          <p key={g.runnerName} data-testid={`feed-parked-${g.runnerName || 'unknown'}`}>
            {what}, but <strong className="text-foreground">{name}</strong> {state}
            {g.note ? (
              <>
                : <em>{g.note}</em>
              </>
            ) : (
              ''
            )}
            .{' '}
            <Link to={href} className="font-medium text-foreground underline underline-offset-2">
              {g.reason === 'paused' ? 'Resume it from the runner →' : 'Open the runner →'}
            </Link>
          </p>
        )
      })}
    </div>
  )
}

/** The card's state chip: what is waiting on you, or, on a card shown only because
 *  a session started from it is (`feedCards`), its own state in the shared words. */
function StateChip({ s, onFeed }: { s: ChatSession; onFeed: boolean }): JSX.Element {
  if (s.waiting_on_you) return <span className={`${CHIP} shrink-0 bg-warning/15 text-warning`}>needs an answer</span>
  if (onFeed) return <span className={`${CHIP} shrink-0 bg-success/15 text-success`}>turn done</span>
  return (
    <span className={`${CHIP} shrink-0 bg-muted text-muted-foreground`}>
      {statusWord('session', sessionDisplay(s).label).label}
    </span>
  )
}

/** The sessions started from this one, as /ide links them under its row
 *  (`childLinks`): a managed child has no card of its own while this card is up,
 *  so this is where it is seen and opened. One waiting on you says so. */
function StartedFrom({
  parent,
  links,
  waiting,
}: {
  parent: ChatSession
  links: ChatSession[]
  waiting: ReadonlySet<string>
}): JSX.Element {
  return (
    <ul className="mt-2 flex flex-col gap-0.5 border-l border-border pl-2" data-testid={`feed-links-${parent.id}`}>
      {links.map((k) => {
        const display = sessionDisplay(k)
        return (
          <li key={k.id}>
            <Link
              to={scopedPath(k.workspace, `/sessions/${k.id}`)}
              data-testid={`feed-link-${parent.id}-${k.id}`}
              title={`${linkKind(k) === 'fork' ? 'Forked' : 'Started'} from this session${
                k.ownership === 'managed' && k.owner_agent_slug ? ` · ${k.owner_agent_slug} drives it` : ''
              } · opens it`}
              className="flex min-h-9 items-center gap-2 rounded px-1 text-[12px] text-muted-foreground hover:bg-muted hover:text-foreground md:min-h-0 md:py-0.5"
            >
              <StateDot tone={display.tone} />
              <span className="min-w-0 flex-1 truncate">
                ↳ {linkKind(k) === 'fork' && <span className="text-muted-foreground/80">fork · </span>}
                <SessionTitle s={k} />
              </span>
              {waiting.has(k.id) ? (
                <StateChip s={k} onFeed />
              ) : (
                <span className="shrink-0 text-[11px]">{statusWord('session', display.label).label}</span>
              )}
            </Link>
          </li>
        )
      })}
    </ul>
  )
}

function FeedCard({
  session: s,
  onFeed,
  links,
  waiting,
  source,
  sourceKind,
  workspace,
  age,
  compact,
  closing,
  stuck,
  onHandled,
  onClosing,
  onClosed,
}: {
  session: ChatSession
  /** It is waiting on you itself; false when it is up only for a child folded into it. */
  onFeed: boolean
  /** The sessions started from it (`childLinks`). */
  links: ChatSession[]
  /** Every session on the feed, so a child that is waiting is marked as such. */
  waiting: ReadonlySet<string>
  /** The agent's name, or for an agentless chat its project. */
  source: string
  sourceKind: 'agent' | 'project'
  /** Named only when the feed spans several workspaces. */
  workspace: string | null
  age: string
  compact: boolean
  /** A close was relayed to the runner and it has not confirmed yet. */
  closing: boolean
  /** The runner never confirmed a close (CLOSE_CONFIRM_TIMEOUT_MS). */
  stuck: boolean
  onHandled: (s: ChatSession) => void
  onClosing: (s: ChatSession) => void
  onClosed: () => void
}): JSX.Element {
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState<'send' | 'clear' | 'done' | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(false)
  const chatHref = scopedPath(s.workspace, `/sessions/${s.id}`)
  const reply = (s.last_reply ?? '').trim()
  // Long replies are clamped so one essay does not push every other card off
  // the screen; "Show more" opens it in place. In a long feed (compact) every
  // card starts as a short preview, so the list stays scannable.
  const long = compact
    ? reply.length > 240 || reply.split('\n').length > 4
    : reply.length > 700 || reply.split('\n').length > 12

  // `clear`: "Discard it and send", offered only once a send was blocked
  // (`prompt_blocked`) — the session's prompt on the runner's box holds unsent
  // text: delete it and send this, rather than the runner putting up a dialog
  // there that nobody away from that machine can answer.
  const send = async (clear = false) => {
    const text = draft.trim()
    if (!text || busy) return
    setBusy(clear ? 'clear' : 'send')
    setErr(null)
    try {
      await sendMessage(s.id, text, crypto.randomUUID(), undefined, clear)
      onHandled(s)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Send failed')
      setBusy(null)
    }
  }

  // A real close, not an archive. Archiving only flips the row's status, and a
  // runner session's emdash task is still open — the runner's next report
  // (~10s) un-archives anything it reports open (harness/services.py), so the
  // card came straight back. /close deletes the task; the report then retires it.
  const intent = closeIntent(s)
  const closeFailed = closeFailure(s)
  const done = async () => {
    if (busy || closing) return
    if (intent.kind === 'blocked') {
      setErr(intent.why)
      return
    }
    if (intent.confirm && !window.confirm(`${sessionTitle(s)} is still working. Close it anyway?`)) {
      return
    }
    setBusy('done')
    setErr(null)
    try {
      const result = await closeSession(s.id)
      const message = closeResultMessage(result, s)
      if (message) setErr(message)
      // Relayed to the runner: the card stays, marked, until its report has
      // retired the session — hiding it on faith would hide a failed delete.
      else if (result.closing) onClosing(s)
      else onClosed()   // closed server-side (unbound) — it leaves the list now
      setBusy(null)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not close this session')
      setBusy(null)
    }
  }

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault()
      void send()
    }
  }

  return (
    <article
      className="rounded-lg border border-border bg-card"
      data-testid={`feed-card-${s.id}`}
    >
      {/* Which agent (or project) this is matters as much as the title — a
          feed spans the whole fleet — so it leads the card, on one compact
          line with the status, rather than trailing in grey under the title. */}
      <header className="px-3 pt-3">
        {/* One chip style on the card (CHIP): who it is, how it runs, where it
            stands. The facts line goes under the title, where it can wrap
            rather than be truncated to "dimagi · dimagi-…" on a phone. */}
        <div className="flex items-start justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <span
              className={`${CHIP} max-w-[12rem] truncate font-semibold ${
                sourceKind === 'agent' ? 'bg-primary/10 text-primary' : 'bg-muted text-foreground'
              }`}
              data-testid={`feed-source-${s.id}`}
            >
              {source}
            </span>
            <TurnModeBadge mode={s.turn_mode} testId={`feed-mode-${s.id}`} />
          </div>
          <StateChip s={s} onFeed={onFeed} />
        </div>
        <Link
          to={chatHref}
          className="mt-1.5 block truncate text-[15px] font-semibold text-foreground hover:underline sm:text-sm"
          title={s.sensitive ? undefined : s.title?.trim() || undefined}
        >
          <SessionTitle s={s} />
        </Link>
        <p className="mt-0.5 text-[12px] text-muted-foreground" data-testid={`feed-facts-${s.id}`}>
          {[workspace, s.runner_name, age].filter(Boolean).join(' · ')}
        </p>
      </header>

      <div className="px-3 pt-2">
        {reply ? (
          // The reply itself toggles a long card open AND closed — only the small
          // "Show less" at the very bottom used to close it, which after a long
          // reply is a scroll away. Not when the click lands on a link in the
          // reply, or ends a text selection.
          <div
            className={`${long ? 'cursor-pointer' : ''} ${long && !expanded ? `relative overflow-hidden ${compact ? 'max-h-24' : 'max-h-60'}` : ''}`}
            onClick={(e) => {
              if (!long) return
              if ((e.target as HTMLElement).closest('a')) return
              if (window.getSelection()?.toString()) return
              setExpanded((v) => !v)
            }}
            data-testid={`feed-reply-${s.id}`}
          >
            <Markdown className="text-[13px] leading-relaxed text-foreground-secondary">{reply}</Markdown>
            {long && !expanded && (
              <div className="pointer-events-none absolute inset-x-0 bottom-0 h-12 bg-gradient-to-t from-card to-transparent" />
            )}
          </div>
        ) : (
          <p className="text-[13px] italic text-muted-foreground">No reply text — open the chat to see where it stopped.</p>
        )}
        {long && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="mt-1 text-[12px] text-primary hover:underline"
          >
            {expanded ? 'Show less' : 'Show more'}
          </button>
        )}
        {s.waiting_on_you && (
          <p className="mt-2 rounded-md bg-warning/10 px-2 py-1.5 text-[12px] text-warning">
            The agent is blocked on a question.{' '}
            <Link to={chatHref} className="font-medium underline underline-offset-2">
              Answer it in the chat →
            </Link>
          </p>
        )}
        {links.length > 0 && <StartedFrom parent={s} links={links} waiting={waiting} />}
      </div>

      <div className="flex flex-col gap-2 p-3">
        {/* "Clear & send" is not a standing button: it matters only when a send
            did not land because the emdash session's prompt on that box holds
            unsent text (`prompt_blocked`, set by the runner's collision report).
            Then, and only then, the card says so and offers to discard it. */}
        {s.prompt_blocked && (
          <div
            className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-warning/10 px-2 py-1.5 text-[12px] text-warning"
            data-testid={`feed-prompt-blocked-${s.id}`}
          >
            <span className="min-w-0 flex-1">
              Your last message did not reach it: {s.runner_name ?? 'its runner'} has unsent text in this session's prompt.
            </span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => void send(true)}
              disabled={!draft.trim() || busy !== null}
              title="Delete the unsent text in this session's prompt on that machine, then send what you typed below"
              data-testid={`feed-clear-send-${s.id}`}
            >
              {busy === 'clear' ? 'Discarding…' : 'Discard it and send'}
            </Button>
          </div>
        )}
        <Textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
          rows={2}
          placeholder="Your next prompt…"
          aria-label={`Reply to ${sessionTitle(s)}`}
          disabled={busy !== null}
          // The repo's readable-placeholder pair (e2e/mobile-a11y.spec.ts gates
          // 3:1): muted alone reaches only ~2.1 on a dark input.
          className="text-[13px] placeholder:text-placeholder"
        />
        {err && <p className="text-[12px] text-destructive">{err}</p>}
        {closeFailed && !closing ? (
          <CloseFailedNote
            reason={closeFailed}
            onRetry={() => void done()}
            busy={busy === 'done'}
            testId={`feed-close-failed-${s.id}`}
          />
        ) : stuck && !closing && (
          <p className="text-[12px] text-destructive" data-testid={`feed-close-stuck-${s.id}`}>
            Still open: {s.runner_name ?? 'its runner'} has not confirmed the close. Try again, or close it in emdash.
          </p>
        )}
        {/* Kit buttons only, one size: the 44px touch floor on a phone, the
            kit's compact `sm` from there up. Secondary actions are outline,
            Send is the one primary. */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <Link to={chatHref} className={buttonVariants({ variant: 'outline', size: 'sm' })}>
              Open chat
            </Link>
            <Button
              variant="outline"
              size="sm"
              onClick={() => void done()}
              disabled={busy !== null || closing}
              title={
                intent.kind === 'blocked'
                  ? intent.why
                  : 'Close this session — ends its emdash task and removes it from the feed'
              }
              data-testid={`feed-done-${s.id}`}
            >
              {closing ? 'Closing in emdash…' : busy === 'done' ? 'Closing…' : 'Close'}
            </Button>
          </div>
          <div className="flex items-center gap-1.5">
            <Button size="sm" onClick={() => void send()} disabled={!draft.trim() || busy !== null}>
              {busy === 'send' ? 'Sending…' : 'Send'}
            </Button>
          </div>
        </div>
      </div>
    </article>
  )
}
