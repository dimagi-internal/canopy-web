import { useEffect, useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'

import { actOnAlert } from '@/api/alerts'
import { ApiError } from '@/api/problem'
import {
  getInvestigationView,
  handOffInvestigation,
  type InvestigationAlert,
  type InvestigationSession,
  type InvestigationView,
} from '@/api/investigations'
import { scopedPath } from '@/lib/scopedLinks'

/**
 * One failure investigation, in words — the page the /ide "delayed" marker, the session
 * page, the Supervisor's failure alert and a stuck-message email link to
 * (`/w/:workspace/investigations/:id`).
 *
 * It answers what a person whose message went wrong wants to know: what went wrong and
 * when it started, who has it now, what its status is, what the investigator found once
 * it is fixed, and which of their sessions it is about (with any retry canopy made). It is
 * also the face of the investigation's `turn_failure` alert: its lifecycle and trail, who it
 * is assigned to, and the framework's actions on it (resolve, dismiss, hand off).
 *
 * Who sees it: whoever can read one of its sessions, the people who handle failures in its
 * workspace, and the person it was handed to. Sessions you cannot read are only counted.
 * Anyone else sees NOT_YOURS, the same as for an investigation that does not exist.
 */
export const NOT_YOURS =
  "You can't see this investigation. It is shown to the people who can read the session it is about, " +
  'and to the people who handle failures in its workspace.'

const KIND_LABEL: Record<string, string> = {
  failed: 'A message failed',
  lost: 'A computer stopped responding',
  stalled: 'A session went quiet',
  unpicked: 'A message was never picked up',
  stopped: 'A session stopped part-way',
  product: 'A product has a problem',
  other: 'Something went wrong',
}

const when = (iso?: string | null): string => (iso ? new Date(iso).toLocaleString() : '')

function Row({ label, children, testId }: { label: string; children: ReactNode; testId?: string }) {
  return (
    <div className="grid grid-cols-[9rem_minmax(0,1fr)] gap-3 text-[13px]" data-testid={testId}>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 text-foreground">{children}</dd>
    </div>
  )
}

function SessionLine({ s }: { s: InvestigationSession }): JSX.Element {
  return (
    <li className="space-y-0.5 border-t border-border py-2 text-[13px]" data-testid={`investigation-session-${s.id}`}>
      <Link to={scopedPath(s.workspace, `/sessions/${s.id}`)} className="font-medium text-primary hover:underline">
        {s.title}
      </Link>
      {s.agent && <span className="text-muted-foreground"> · {s.agent}</span>}
      <div className="text-muted-foreground">
        Sent {when(s.sent_at)}
        {s.ended_at ? ` · ended ${when(s.ended_at)}: ${s.outcome}` : ' · still going'}
        {s.retried
          ? ` · canopy tried it again once by itself (${s.attempts} tries in all)`
          : ' · not retried'}
      </div>
      {s.recorded && <div className="text-muted-foreground">What canopy recorded: {s.recorded}</div>}
    </li>
  )
}

const ALERT_STATUS: Record<string, string> = {
  open: 'Open',
  dismissed: 'Dismissed',
  resolved: 'Closed',
}

/** The investigation's alert, as the alert framework holds it: its status, who has it, the
 *  actions the viewer may take on it (the same ones the Supervisor's alert list offers), a
 *  hand-off for the people who handle failures, and its trail. */
function AlertSection({ alert, inv, onChanged }: {
  alert: InvestigationAlert
  inv: InvestigationView
  onChanged: () => void
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [ask, setAsk] = useState('')
  const [to, setTo] = useState('')
  const actions = Array.from(alert.actions ?? [])
  const events = Array.from(alert.events ?? [])
  const run = (work: () => Promise<unknown>) => {
    setBusy(true)
    setErr(null)
    work()
      .then(onChanged)
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false))
  }
  const btn = 'inline-flex items-center rounded border border-border px-2 py-0.5 text-[12px] text-foreground-secondary hover:bg-muted disabled:opacity-50'
  return (
    <section className="space-y-2" data-testid="investigation-alert">
      <h2 className="text-[13px] font-semibold">Its alert</h2>
      <dl className="space-y-2">
        <Row label="Status" testId="investigation-alert-status">
          {ALERT_STATUS[alert.status] ?? alert.status}
          {alert.closed_at ? ` · ${when(alert.closed_at)}` : ''}
          {alert.resolved_reason ? ` · ${alert.resolved_reason}` : ''}
        </Row>
        <Row label="Assigned to" testId="investigation-alert-handler">
          {alert.handler || 'Nobody'}
        </Row>
      </dl>
      {actions.length > 0 && (
        <div className="flex flex-wrap gap-1.5" data-testid="investigation-alert-actions">
          {actions.map((a) =>
            a.href ? (
              /^https?:\/\//.test(a.href) ? (
                <a key={a.id} href={a.href} target="_blank" rel="noreferrer" className={btn}>{a.label}</a>
              ) : (
                <Link key={a.id} to={a.href} className={btn}>{a.label}</Link>
              )
            ) : (
              <button key={a.id} type="button" disabled={busy} className={btn}
                onClick={() => run(() => actOnAlert(alert.id, a.id))}>
                {a.label}
              </button>
            ),
          )}
        </div>
      )}
      {inv.can_handle && alert.status !== 'resolved' && (
        <form
          className="flex flex-wrap items-center gap-1.5"
          data-testid="investigation-hand-off"
          onSubmit={(e) => {
            e.preventDefault()
            if (!ask.trim()) return
            run(() => handOffInvestigation(inv.id, ask.trim(), to.trim()).then(() => {
              setAsk('')
              setTo('')
            }))
          }}
        >
          <input
            aria-label="What you need them for"
            placeholder="Hand it to a person: what you need them for"
            value={ask}
            maxLength={300}
            onChange={(e) => setAsk(e.target.value)}
            className="min-w-[16rem] flex-1 rounded border border-border bg-background px-2 py-0.5 text-[12px]"
          />
          <input
            aria-label="Their email"
            placeholder="Their email (blank: the investigator's owner)"
            value={to}
            onChange={(e) => setTo(e.target.value)}
            className="w-64 rounded border border-border bg-background px-2 py-0.5 text-[12px]"
          />
          <button type="submit" disabled={busy || !ask.trim()} className={btn}>Hand off</button>
        </form>
      )}
      {err && <p className="text-[12px] text-destructive" data-testid="investigation-alert-error">{err}</p>}
      {events.length > 0 && (
        <ol className="space-y-0.5 text-[12px] text-muted-foreground" data-testid="investigation-alert-events">
          {events.map((ev, i) => (
            <li key={i}>
              {when(ev.at)} · {ev.words || ev.kind}
            </li>
          ))}
        </ol>
      )}
    </section>
  )
}

export function InvestigationPage(): JSX.Element | null {
  const { workspace, id: rawId } = useParams()
  const id = Number(rawId)
  const [inv, setInv] = useState<InvestigationView | null>(null)
  const [error, setError] = useState<string | null>(null)

  const [reloads, setReloads] = useState(0)

  useEffect(() => {
    if (!Number.isInteger(id) || id <= 0) {
      setError(NOT_YOURS)
      return
    }
    let cancelled = false
    getInvestigationView(id)
      .then((v) => {
        if (!cancelled) setInv(v)
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setError(e instanceof ApiError && e.status === 404 ? NOT_YOURS : e instanceof Error ? e.message : String(e))
      })
    return () => {
      cancelled = true
    }
  }, [id, reloads])

  if (!workspace) return null
  if (error) {
    return (
      <div className="max-w-2xl space-y-3" data-testid="investigation-page">
        <h1 className="text-lg font-semibold">Failure investigation</h1>
        <p className="text-[13px] text-muted-foreground" data-testid="investigation-error">
          {error}
        </p>
      </div>
    )
  }
  if (!inv) return <div className="h-32 max-w-2xl animate-pulse rounded-lg bg-muted" />

  const fixed = inv.status === 'resolved' || inv.status === 'pending_deploy'
  const sessions = Array.from(inv.sessions ?? [])
  const others = inv.other_sessions ?? 0
  return (
    <div className="max-w-2xl space-y-5" data-testid="investigation-page">
      <div className="space-y-1">
        <h1 className="text-lg font-semibold">
          {KIND_LABEL[inv.kind] ?? KIND_LABEL.other}
          <span className="ml-2 text-[13px] font-normal text-muted-foreground">investigation #{inv.id}</span>
        </h1>
        <p className="text-[13px]" data-testid="investigation-status">
          {inv.status_words}
        </p>
      </div>
      <dl className="space-y-2">
        <Row label="What went wrong">{inv.what_went_wrong}</Row>
        <Row label="Who has it" testId="investigation-holder">
          {inv.handled_by || (fixed ? 'Nobody: it is fixed.' : 'Nobody yet.')}
        </Row>
        <Row label="Started">{when(inv.first_seen)}</Row>
        <Row label="Last seen">
          {when(inv.last_seen)} · {inv.occurrences === 1 ? 'happened once' : `happened ${inv.occurrences} times`}
        </Row>
        <Row label="Investigator runs">
          {inv.investigator_runs === 0 ? 'Not started yet' : String(inv.investigator_runs)}
        </Row>
        {inv.asked_for && <Row label={`Asked of ${inv.with_person}`}>{inv.asked_for}</Row>}
        {inv.resolution_note && (
          <Row label="Investigator's notes" testId="investigation-notes">
            <span className="whitespace-pre-wrap">{inv.resolution_note}</span>
            {inv.resolved_at && (
              <span className="block text-muted-foreground">
                {inv.resolved_by ? `${inv.resolved_by}, ` : ''}
                {when(inv.resolved_at)}
                {inv.fix_pr ? ` · ${inv.fix_pr}` : ''}
              </span>
            )}
          </Row>
        )}
      </dl>
      {inv.kind !== 'product' && <section className="space-y-1">
        <h2 className="text-[13px] font-semibold">Your sessions it is about</h2>
        {sessions.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">None you can open.</p>
        ) : (
          <ul>{sessions.map((s) => <SessionLine key={s.id} s={s} />)}</ul>
        )}
        {others > 0 && (
          <p className="text-[12px] text-muted-foreground" data-testid="investigation-others">
            It also hit {others === 1 ? '1 session' : `${others} sessions`} you can't open.
          </p>
        )}
      </section>}
      {inv.alert && <AlertSection alert={inv.alert} inv={inv} onChanged={() => setReloads((n) => n + 1)} />}
    </div>
  )
}
