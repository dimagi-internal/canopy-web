import { useEffect, useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'

import { ApiError } from '@/api/problem'
import { getInvestigationView, type InvestigationSession, type InvestigationView } from '@/api/investigations'
import { scopedPath } from '@/lib/scopedLinks'

/**
 * One failure investigation, in words — the page the /ide "delayed" marker, the session
 * page, the Supervisor's failure alert and a stuck-message email link to
 * (`/w/:workspace/investigations/:id`).
 *
 * It answers what a person whose message went wrong wants to know: what went wrong and
 * when it started, who has it now, what its status is, what the investigator found once
 * it is fixed, and which of their sessions it is about (with any retry canopy made).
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

export function InvestigationPage(): JSX.Element | null {
  const { workspace, id: rawId } = useParams()
  const id = Number(rawId)
  const [inv, setInv] = useState<InvestigationView | null>(null)
  const [error, setError] = useState<string | null>(null)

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
  }, [id])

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
      <section className="space-y-1">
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
      </section>
    </div>
  )
}
