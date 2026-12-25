import { useEffect, useState, type JSX } from 'react'
import { Ago } from '@/components/Ago'
import { Fact, Facts } from '@/components/objectPage/Facts'
import { PageHeader } from '@/components/PageHeader'
import { StatusChip } from '@/components/StatusChip'
import { Link, useParams } from 'react-router-dom'

import { buttonVariants, Button, Field, Input, Loading } from 'canopy-ui/ui'
import { actOnAlert } from '@/api/alerts'
import { ApiError } from '@/api/problem'
import {
  getInvestigationView,
  handOffInvestigation,
  type InvestigationAlertEvent,
  type InvestigationSession,
  type InvestigationView,
} from '@/api/investigations'
import { scopedPath } from '@/lib/scopedLinks'

/**
 * One failure investigation, in words — the page the /ide "delayed" marker, the session
 * page, the Supervisor's failure alert and a stuck-message email link to
 * (`/w/:workspace/investigations/:id`).
 *
 * Top to bottom: what the person must do and the buttons that end it (the actions of its
 * `turn_failure` alert), or where it stands when nothing is asked of them; what happened; their
 * sessions it is about (with any retry canopy made); then the facts, the code error and the trail,
 * for whoever wants them.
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

function SessionLine({ s }: { s: InvestigationSession }): JSX.Element {
  return (
    <li className="space-y-0.5 border-t border-border py-2 text-[13px]" data-testid={`investigation-session-${s.id}`}>
      <Link to={scopedPath(s.workspace, `/sessions/${s.id}`)} className="font-medium text-primary hover:underline">
        {s.title}
      </Link>
      {s.agent && <span className="text-muted-foreground"> · {s.agent}</span>}
      <div className="text-muted-foreground">
        Sent <Ago at={s.sent_at} />
        {s.ended_at ? <> · ended <Ago at={s.ended_at} />: {s.outcome}</> : ' · still going'}
        {s.retried
          ? ` · canopy tried it again once by itself (${s.attempts} tries in all)`
          : ' · not retried'}
      </div>
      {s.recorded && <div className="text-muted-foreground [overflow-wrap:anywhere]">What canopy recorded: {s.recorded}</div>}
    </li>
  )
}

/** The page's one main thing: what is asked of a person, what was found, and the actions the
 *  viewer may take on its alert (the same ones the alert list offers). With nothing asked, where
 *  it stands. */
function NowCard({ inv, onChanged }: { inv: InvestigationView; onChanged: () => void }): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [handing, setHanding] = useState(false)
  // Cancel gives the keyboard back to the button that opened the form.
  const [cancelled, setCancelled] = useState(false)
  const [ask, setAsk] = useState('')
  const [to, setTo] = useState('')
  const alert = inv.alert
  // The one that ends it first; the shared dismiss last, as in the alert list.
  const rank = (id: string) => (id === 'mark_resolved' ? 0 : id === 'dismiss' ? 2 : 1)
  const actions = Array.from(alert?.actions ?? []).sort((a, b) => rank(a.id) - rank(b.id))
  const run = (work: () => Promise<unknown>) => {
    setBusy(true)
    setErr(null)
    work()
      .then(onChanged)
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false))
  }
  const canHandOff = inv.can_handle && alert != null && alert.status !== 'resolved'
  return (
    <section className="space-y-4 rounded-lg border border-border bg-card p-5" data-testid="investigation-now">
      {inv.asked_for ? (
        <div className="space-y-1">
          <h2 className="text-[13px] font-semibold">
            {inv.yours ? 'What you need to do' : `What ${inv.with_person || 'someone'} needs to do`}
          </h2>
          <p className="text-sm [overflow-wrap:anywhere]" data-testid="investigation-ask">{inv.asked_for}</p>
        </div>
      ) : !(inv.status === 'resolved' && inv.resolution_note) && (
        <p className="text-sm" data-testid="investigation-status">{inv.status_words}</p>
      )}
      {inv.found && (
        <div className="space-y-1">
          <h2 className="text-[13px] font-semibold">What happened</h2>
          <p className="whitespace-pre-wrap text-[13px] [overflow-wrap:anywhere]" data-testid="investigation-found">{inv.found}</p>
        </div>
      )}
      {inv.resolution_note && (
        <div className="space-y-1" data-testid="investigation-notes">
          <h2 className="text-[13px] font-semibold">What was found</h2>
          <p className="whitespace-pre-wrap text-[13px] [overflow-wrap:anywhere]">{inv.resolution_note}</p>
          {inv.resolved_at && (
            <p className="text-[12px] text-muted-foreground [overflow-wrap:anywhere]">
              {inv.resolved_by ? `${inv.resolved_by}, ` : ''}
              <Ago at={inv.resolved_at} />
              {inv.fix_pr && <> · {/^https:\/\//.test(inv.fix_pr)
                ? <a href={inv.fix_pr} target="_blank" rel="noreferrer" className="text-primary hover:underline">See the change</a>
                : inv.fix_pr}</>}
            </p>
          )}
        </div>
      )}
      {(actions.length > 0 || canHandOff) && (
        <div className="flex flex-wrap gap-2" data-testid="investigation-alert-actions">
          {actions.map((a) => {
            const look = buttonVariants({ variant: 'outline' })
            if (a.href) {
              return /^https?:\/\//.test(a.href)
                ? <a key={a.id} href={a.href} target="_blank" rel="noreferrer" className={look}>{a.label}</a>
                : <Link key={a.id} to={a.href} className={look}>{a.label}</Link>
            }
            return (
              <Button key={a.id} disabled={busy} variant={a.id === 'mark_resolved' && inv.yours ? 'default' : 'outline'}
                onClick={() => run(() => actOnAlert(inv.alert!.id, a.id))}>
                {a.id === 'dismiss' ? 'Dismiss for everyone' : a.label}
              </Button>
            )
          })}
          {canHandOff && !handing && (
            <Button variant="outline" autoFocus={cancelled} onClick={() => setHanding(true)}>Hand to someone else</Button>
          )}
        </div>
      )}
      {canHandOff && handing && (
        <form
          className="space-y-3 border-t border-border pt-4"
          data-testid="investigation-hand-off"
          onSubmit={(e) => {
            e.preventDefault()
            if (!ask.trim()) return
            run(() => handOffInvestigation(inv.id, ask.trim(), to.trim()).then(() => {
              setAsk('')
              setTo('')
              setHanding(false)
            }))
          }}
        >
          <Field label="What they need to do" hint="They are emailed this, with what happened.">
            <Input autoFocus value={ask} maxLength={300} onChange={(e) => setAsk(e.target.value)} />
          </Field>
          <Field label="Their email" optional hint="Leave it empty to ask the owner of the agent that investigated.">
            <Input type="email" value={to} onChange={(e) => setTo(e.target.value)} />
          </Field>
          <div className="flex gap-2">
            <Button type="submit" disabled={busy || !ask.trim()}>Hand it over</Button>
            <Button type="button" variant="outline" onClick={() => { setHanding(false); setCancelled(true) }}>Cancel</Button>
          </div>
        </form>
      )}
      {err && <p role="alert" className="text-[13px] text-destructive" data-testid="investigation-alert-error">{err}</p>}
    </section>
  )
}

/** Its alert's trail, folded: who had it when, and who was told. */
function History({ events }: { events: readonly InvestigationAlertEvent[] }): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <section>
      <Button onClick={() => setOpen((v) => !v)} aria-expanded={open} variant="link-muted" size="inline"
        className="min-h-6 text-[13px]">
        <span aria-hidden className="mr-1 inline-block w-2">{open ? '▾' : '▸'}</span>
        History
      </Button>
      {open && (
        <ol className="mt-1 space-y-1 text-[12px] text-muted-foreground" data-testid="investigation-alert-events">
          {events.map((ev, i) => (
            <li key={i} className="[overflow-wrap:anywhere]"><Ago at={ev.at} /> · {ev.words || ev.kind}</li>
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
        <PageHeader title="Failure investigation" />
        <p className="text-[13px] text-muted-foreground" data-testid="investigation-error">
          {error}
        </p>
      </div>
    )
  }
  if (!inv) return <Loading className="max-w-2xl" />

  const fixed = inv.status === 'resolved' || inv.status === 'pending_deploy'
  const sessions = Array.from(inv.sessions ?? [])
  const others = inv.other_sessions ?? 0
  const events = Array.from(inv.alert?.events ?? [])
  const state = inv.alert?.status === 'dismissed' ? 'dismissed' : inv.yours ? 'yours' : inv.status
  const product = inv.kind === 'product'
  return (
    <div className="max-w-2xl space-y-6" data-testid="investigation-page">
      <PageHeader
        title={product && inv.product ? `${inv.product} has a problem` : KIND_LABEL[inv.kind] ?? KIND_LABEL.other}
        status={<span role="status"><StatusChip kind="investigation" status={state} /></span>}
        subtitle={product ? undefined : inv.what_went_wrong} />
      <NowCard inv={inv} onChanged={() => setReloads((n) => n + 1)} />
      {!product && <section className="space-y-1">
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
      <Facts title="Details">
        <Fact label="Who has it">
          <span data-testid="investigation-holder">{inv.handled_by || (fixed ? 'Nobody: it is fixed' : 'Nobody yet')}</span>
        </Fact>
        <Fact label="Happened">
          {inv.occurrences === 1 ? <span>Once, <Ago at={inv.last_seen} /></span> : (
            <span>{inv.occurrences} times, first <Ago at={inv.first_seen} />, last <Ago at={inv.last_seen} /></span>
          )}
        </Fact>
        {product && (
          <Fact label="Recorded error">
            <span className="min-w-0 text-[12px] text-muted-foreground [overflow-wrap:anywhere]">{inv.what_went_wrong}</span>
          </Fact>
        )}
        <Fact label="Number">{inv.id}</Fact>
      </Facts>
      {events.length > 0 && <History events={events} />}
    </div>
  )
}
