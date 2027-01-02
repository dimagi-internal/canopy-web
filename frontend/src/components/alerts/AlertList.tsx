import { useCallback, useEffect, useRef, useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'

import { Button, buttonVariants, Chip, Loading } from 'canopy-ui/ui'
import {
  actOnAlert, loadAlertHistory, loadAlerts, undismissAlert,
  type Alert, type AlertAction, type AlertEvent, type AlertSeverity,
} from '@/api/alerts'
import { ApiError } from '@/api/problem'
import { openInBrowser, passkeysWorkHere } from '@/auth/passkeyHere'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'

// ALERTS — the one component every screen shows alerts with (Home, Topology,
// the agent page, a runner's detail). A screen never decides what to show: it
// names a scope and gets the open alerts there that the viewer has an action on,
// in the server's order (blocking, action, setup; most recently raised first).
//
// Compact on purpose: one line per alert — severity dot · source chip · title ·
// how long ago it started (and how often) · its actions inline · ×. Clicking the
// title opens the whole alert in place: its timing, full text and history. The × is the source's shared dismiss ("Dismiss for
// everyone"): it clears the alert for everybody and is logged, so it is not a
// personal hide, and there is no "quiet" fold — an open alert stays until the
// thing underneath is fixed or someone dismisses it. → docs/architecture/alerts.md

/** Source chip text per alert kind; an unknown kind says only that it is an alert. */
export const KIND_LABEL: Record<string, string> = {
  runner_credential: 'Claude sign-in',
  runner_code: 'Computer',
  runner_refresh: 'Computer',
  runner_behind: 'Computer',
  runner_check: 'Computer',
  runner_fleet: 'Computer',
  device_key_pending: 'Computer',
  turn_failure: 'Problem',
  nightly_red: 'Problem',
  runner_release: 'Problem',
  team_turn_failed: 'Problem',
  stalled_turn: 'Stuck',
  left_over: 'Left over',
  stuck_message: 'Stuck',
  unclaimable_turns: 'Stuck',
  agents_out_of_usage: 'Stuck',
  agent_cant_run: 'Agent setup',
  agent_token_expiring: 'Agent setup',
  google_sign_in_missing: 'Agent setup',
  skill_catalog_empty: 'Agent setup',
  trigger_stopped: 'Agent setup',
  mailbox_waiting: 'Mail waiting',
  vault_key_missing: 'Access',
  vault_grant_waiting: 'Access',
  vault_rotation_dropped: 'Access',
  vault_read_anomaly: 'Security',
  approval_request: 'Approval',
  canopy_projects_off: 'Setup',
  transfer_left_open: 'Old copy',
  reply_latency: 'Slow replies',
  learning_removal: 'Learning',
  learning_run_health: 'Learning',
}

/** Kinds that are a request for the viewer's own yes or no, not a problem to
 *  fix. Their row is drawn apart (accent bar, filled chip, filled Approve) so
 *  it does not read as one more alert. */
const DECISION_KINDS = new Set(['approval_request'])
export const isDecision = (kind: string): boolean => DECISION_KINDS.has(kind)

const SEVERITIES: { id: AlertSeverity; label: string; dot: string }[] = [
  { id: 'blocking', label: 'Urgent', dot: 'bg-destructive' },
  { id: 'action', label: 'To fix', dot: 'bg-warning' },
  { id: 'setup', label: 'Setup', dot: 'bg-muted-foreground' },
]
const DOT: Record<AlertSeverity, string> = Object.fromEntries(SEVERITIES.map((s) => [s.id, s.dot])) as Record<
  AlertSeverity,
  string
>

type Lists = { open: Alert[]; dismissed: Alert[] }

export function AlertList({
  scope,
  hideEmpty = false,
  showCounts = false,
  showDismissed = false,
  title,
  className,
}: {
  /** `workspace:<slug>`, `runner:<id>` or `agent:<slug>`; none = everything you can act on. */
  scope?: string
  /** Render nothing at all while there is nothing to show (no empty state, no heading). */
  hideEmpty?: boolean
  /** Severity count chips above the list, which filter it. */
  showCounts?: boolean
  /** A collapsed "Dismissed (n)" fold: who dismissed each one, when, and Undo. */
  showDismissed?: boolean
  /** A small heading with the open count, for a screen that gives alerts their own section. */
  title?: string
  className?: string
}): JSX.Element | null {
  const [filter, setFilter] = useState<AlertSeverity | null>(null)
  const [foldOpen, setFoldOpen] = useState(false)
  const [handledOpen, setHandledOpen] = useState(false)
  const [pending, setPending] = useState<Set<number>>(new Set())
  const [actError, setActError] = useState<string | null>(null)
  // An action's error survives the refresh that action itself triggers, and
  // clears on the next successful read after that.
  const keepError = useRef(0)
  const failAct = (message: string) => {
    keepError.current = 1
    setActError(message)
  }

  const fetchLists = useCallback(async (): Promise<Lists> => {
    const [open, dismissed] = await Promise.all([
      loadAlerts(scope, 'open'),
      showDismissed ? loadAlerts(scope, 'dismissed') : Promise.resolve([] as Alert[]),
    ])
    if (keepError.current > 0) keepError.current -= 1
    else setActError(null)
    return { open, dismissed }
  }, [scope, showDismissed])

  const { data, error, refresh, setData } = usePolled(fetchLists, { ms: 30_000, deps: [fetchLists] })

  // A severity filter whose last alert went away falls back to All, rather than
  // leaving an empty list behind a chip that is no longer there.
  useEffect(() => {
    if (filter && !(data?.open ?? []).some((a) => a.needs_you !== 'no' && a.severity === filter)) setFilter(null)
  }, [data, filter])

  const busy = (id: number, on: boolean) =>
    setPending((prev) => {
      const next = new Set(prev)
      if (on) next.add(id)
      else next.delete(id)
      return next
    })

  async function run(alert: Alert, action: AlertAction) {
    if (action.passkey && !passkeysWorkHere()) return openInBrowser(alert.page)
    setActError(null)
    busy(alert.id, true)
    // A closing action takes the row off at once; the next read confirms it.
    if (action.closes) setData((d) => d && { ...d, open: d.open.filter((a) => a.id !== alert.id) })
    try {
      await actOnAlert(alert.id, action.id)
    } catch (e) {
      failAct(
        e instanceof ApiError && e.code === 'action-not-offered'
          ? `“${action.label}” is no longer yours to do on that alert.`
          : e instanceof Error
            ? e.message
            : 'That did not work',
      )
    } finally {
      busy(alert.id, false)
      void refresh()
    }
  }

  async function undo(alert: Alert) {
    setActError(null)
    busy(alert.id, true)
    try {
      await undismissAlert(alert.id)
    } catch (e) {
      failAct(e instanceof Error ? e.message : 'Could not put it back')
    } finally {
      busy(alert.id, false)
      void refresh()
    }
  }

  // What an agent or another person has is not the viewer's to do (the server's
  // `needs_you`): it is folded below, and never counted with what needs them.
  const all = data?.open ?? []
  const open = all.filter((a) => a.needs_you !== 'no')
  const handled = all.filter((a) => a.needs_you === 'no')
  const dismissed = data?.dismissed ?? []
  if (hideEmpty && all.length === 0 && dismissed.length === 0) return null
  if (data === undefined && !error) return null

  const shown = filter ? open.filter((a) => a.severity === filter) : open
  const counts = SEVERITIES.map((s) => ({ ...s, n: open.filter((a) => a.severity === s.id).length })).filter((s) => s.n)

  return (
    <section className={clsx('flex flex-col gap-1.5', className)} data-testid="alert-list">
      {(title || (showCounts && open.length > 0)) && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {title && (
            <h2 className="m-0 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
              {title} <span className="tabular-nums">{open.length}</span>
            </h2>
          )}
          {showCounts && open.length > 0 && (
            <div className="flex flex-wrap gap-1 text-[11px]" role="group" aria-label="Severity">
              <CountChip label="All" n={open.length} on={filter === null} onClick={() => setFilter(null)} />
              {counts.map((s) => (
                <CountChip key={s.id} label={s.label} n={s.n} dot={s.dot} on={filter === s.id}
                  onClick={() => setFilter(filter === s.id ? null : s.id)} />
              ))}
            </div>
          )}
        </div>
      )}

      {error && !data && <p className="text-[12px] text-destructive">{error.message}</p>}
      {actError && <p className="text-[12px] text-destructive" role="alert">{actError}</p>}

      {open.length === 0 ? (
        !hideEmpty && <p className="text-[12px] text-muted-foreground">No alerts need you.</p>
      ) : (
        <div className="overflow-hidden rounded border border-border bg-background">
          {shown.map((a) => (
            <AlertRow key={a.id} alert={a} busy={pending.has(a.id)} onAct={(action) => void run(a, action)} />
          ))}
        </div>
      )}

      {handled.length > 0 && (
        <div data-testid="alerts-handled">
          <Button onClick={() => setHandledOpen((v) => !v)} aria-expanded={handledOpen}
            variant="link-muted" size="inline" className="text-[12px]">
            <span aria-hidden className="mr-1 inline-block w-2">{handledOpen ? '▾' : '▸'}</span>
            Being handled ({handled.length})
          </Button>
          {handledOpen && (
            <div className="mt-1 overflow-hidden rounded border border-border bg-background">
              {handled.map((a) => (
                <AlertRow key={a.id} alert={a} busy={pending.has(a.id)} onAct={(action) => void run(a, action)} />
              ))}
            </div>
          )}
        </div>
      )}

      {showDismissed && dismissed.length > 0 && (
        <div>
          <Button onClick={() => setFoldOpen((v) => !v)} aria-expanded={foldOpen}
            variant="link-muted" size="inline" className="text-[12px]">
            <span aria-hidden className="mr-1 inline-block w-2">{foldOpen ? '▾' : '▸'}</span>
            Dismissed ({dismissed.length})
          </Button>
          {foldOpen && (
            <div className="mt-1 overflow-hidden rounded border border-border bg-background">
              {dismissed.map((a) => (
                <div key={a.id} className="flex items-center gap-2 border-t border-border px-2.5 py-1 text-[12px] first:border-t-0">
                  <Dot severity={a.severity} />
                  <SourceChip kind={a.kind} />
                  <span className="min-w-0 flex-1 truncate text-muted-foreground">{a.title}</span>
                  {/* Who and when stay visible on a phone; the title gives way. */}
                  <span className="max-w-[45%] shrink-0 truncate text-[11px] text-muted-foreground"
                    title={a.closed_at ? new Date(a.closed_at).toLocaleString() : undefined}>
                    {a.closed_by_email || 'someone'}
                    {a.closed_at ? ` · ${relativeAge(a.closed_at, new Date(), { seconds: false })}` : ''}
                  </span>
                  <Button disabled={pending.has(a.id)} onClick={() => void undo(a)}
                    aria-label={`Undo dismiss: ${a.title}`}
                    variant="link" size="inline" className="shrink-0 text-[12px] px-1">
                    Undo
                  </Button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  )
}

function AlertRow({ alert, busy, onAct }: { alert: Alert; busy: boolean; onAct: (a: AlertAction) => void }): JSX.Element {
  // The row is a summary; clicking it opens the whole story in place — when it
  // started, how often, who was told, the full diagnosis and its history.
  const [open, setOpen] = useState(false)
  const dismiss = alert.actions.find((a) => a.id === 'dismiss')
  const actions = alert.actions.filter((a) => a.id !== 'dismiss')
  const decision = isDecision(alert.kind)
  const now = new Date()
  return (
    <div
      className={clsx('border-t border-border first:border-t-0', decision && 'border-l-2 border-l-primary bg-primary/5')}
      data-testid="alert-row"
      data-decision={decision || undefined}
    >
      <div className={clsx('group flex flex-wrap items-center gap-x-2 gap-y-1 py-1 text-[13px]',
        decision ? 'pl-2 pr-2.5 hover:bg-primary/10' : 'px-2.5 hover:bg-muted/50')}>
        {decision ? <DecisionMark /> : <Dot severity={alert.severity} />}
        <SourceChip kind={alert.kind} />
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          title={open ? undefined : 'Show details'}
          className="flex min-w-40 flex-1 items-center gap-1.5 text-left"
        >
          <span aria-hidden className="w-2 shrink-0 text-[10px] text-muted-foreground">{open ? '▾' : '▸'}</span>
          <span className={clsx('min-w-0 flex-1 truncate text-foreground', decision && 'font-medium')}>{alert.title}</span>
          <span
            className="shrink-0 text-[11px] tabular-nums text-muted-foreground"
            title={`Last seen ${new Date(alert.last_seen_at).toLocaleString()}`}
            data-testid="alert-age"
          >
            {relativeAge(alert.first_seen_at, now, { seconds: false })}
            {alert.occurrences > 1 ? ` · ${alert.occurrences}×` : ''}
            {alert.overdue ? ` · ${alert.handler_agent} has not finished it` : ''}
          </span>
        </button>
        <span className="flex shrink-0 items-center gap-1">
          {actions.map((a) => {
            const inner = a.label
            const cls = buttonVariants({ variant: decision && a.id === 'approve' ? 'default' : 'outline', size: 'xs' })
            if (a.href) {
              // Following a link is logged (fire-and-forget); navigation never waits on it.
              const follow = () => void actOnAlert(alert.id, a.id).catch(() => {})
              return /^https?:\/\//.test(a.href) ? (
                <a key={a.id} href={a.href} target="_blank" rel="noreferrer" onClick={follow} className={cls}>{inner}</a>
              ) : (
                <Link key={a.id} to={a.href} onClick={follow} className={cls}>{inner}</Link>
              )
            }
            return (
              <button key={a.id} type="button" disabled={busy} onClick={() => onAct(a)} className={cls}>{inner}</button>
            )
          })}
          {dismiss && (
            <Button
              
              disabled={busy}
              onClick={() => onAct(dismiss)}
              aria-label="Dismiss for everyone"
              title="Dismiss for everyone. It is logged, and comes back only if something new happens."
              variant="ghost" size="icon-xs" className="text-muted-foreground"
            >
              ×
            </Button>
          )}
        </span>
      </div>
      {open && <AlertDetail alert={alert} now={now} />}
    </div>
  )
}

const EVENT_LABEL: Record<string, string> = {
  raised: 'Raised', changed: 'Changed', acted: 'Acted on', notified: 'Notified', dismissed: 'Dismissed',
  undismissed: 'Put back', resolved: 'Resolved', reopened: 'Came back', assigned: 'Handed to', asked: 'Question asked',
}

/** The expanded alert: facts, what to do in everyday words, the technical side folded,
 *  and its history, read when first opened. */
function AlertDetail({ alert, now }: { alert: Alert; now: Date }): JSX.Element {
  const [history, setHistory] = useState<AlertEvent[] | null>(null)
  const [historyError, setHistoryError] = useState('')
  const [technical, setTechnical] = useState(false)
  useEffect(() => {
    let live = true
    loadAlertHistory(alert.id)
      .then((h) => { if (live) setHistory(h) })
      .catch((e: unknown) => { if (live) setHistoryError(e instanceof Error ? e.message : 'Could not load its history') })
    return () => { live = false }
  }, [alert.id])

  const when = (iso: string) => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
  const facts = [
    `First seen ${when(alert.first_seen_at)} (${relativeAge(alert.first_seen_at, now, { seconds: false })})`,
    `last seen ${relativeAge(alert.last_seen_at, now, { seconds: false })}`,
    alert.occurrences > 1 ? `${alert.occurrences} times` : '',
    alert.last_notify,
    alert.handler_agent ? `handled by ${alert.handler_agent}` : '',
    alert.needs_you === 'no' && alert.handler_email ? `waiting for ${alert.handler_email}` : '',
  ].filter(Boolean)

  return (
    <div className="flex flex-col gap-2 border-t border-border/60 bg-muted/30 px-7 py-2 text-[12px]" data-testid="alert-detail">
      <p className="m-0 text-[11px] text-muted-foreground">
        {facts.join(' · ')}
        {alert.url && (
          <> · <Link to={alert.url} className="text-primary hover:underline">Open</Link></>
        )}
      </p>
      {alert.body && (
        <p className="m-0 whitespace-pre-wrap text-[13px] text-foreground" data-testid="alert-body">{alert.body.trim()}</p>
      )}
      {alert.details && (
        <div>
          <Button onClick={() => setTechnical((v) => !v)} aria-expanded={technical}
            variant="link-muted" size="inline" className="text-[12px]">
            <span aria-hidden className="mr-1 inline-block w-2">{technical ? '▾' : '▸'}</span>
            Technical details
          </Button>
          {technical && (
            <pre className="m-0 mt-1 whitespace-pre-wrap break-words rounded border border-border bg-background p-2 font-mono text-[11px] text-foreground-secondary">
              {alert.details}
            </pre>
          )}
        </div>
      )}
      <div>
        <div className="mb-0.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">History</div>
        {historyError ? (
          <p className="m-0 text-destructive">{historyError}</p>
        ) : history === null ? (
          <Loading />
        ) : (
          <ol className="m-0 flex list-none flex-col gap-0.5 p-0" data-testid="alert-history">
            {history.map((e, i) => (
              <li key={i} className="flex gap-2">
                <span className="w-28 shrink-0 tabular-nums text-muted-foreground">{when(e.at)}</span>
                <span className="text-foreground-secondary">
                  {EVENT_LABEL[e.kind] ?? e.kind}
                  {e.action_id ? ` · ${e.action_id}` : ''}
                  {e.actor_email ? ` · ${e.actor_email}` : ''}
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </div>
  )
}

function Dot({ severity }: { severity: AlertSeverity }): JSX.Element {
  return <span role="img" aria-label={severity} title={severity} className={clsx('inline-block h-2 w-2 shrink-0 rounded-full', DOT[severity])} />
}

/** In place of the severity dot on a decision: a filled check-mark disc. */
function DecisionMark(): JSX.Element {
  return (
    <span role="img" aria-label="your decision" title="Waiting on your decision"
      className="inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full bg-primary text-[9px] font-bold leading-none text-primary-foreground">
      ✓
    </span>
  )
}

function SourceChip({ kind }: { kind: string }): JSX.Element {
  const decision = isDecision(kind)
  return (
    <span className={clsx('shrink-0 rounded px-1.5 py-px text-[10px] font-medium uppercase tracking-wide',
      decision ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground')}>
      {decision ? 'Your decision' : (KIND_LABEL[kind] ?? 'Alert')}
    </span>
  )
}

function CountChip({ label, n, dot, on, onClick }: {
  label: string
  n: number
  dot?: string
  on: boolean
  onClick: () => void
}): JSX.Element {
  return (
    <Chip pressed={on} onPressedChange={onClick} count={n}>
      {dot && <span aria-hidden className={clsx('inline-block h-1.5 w-1.5 rounded-full', dot)} />}
      {label}
    </Chip>
  )
}
