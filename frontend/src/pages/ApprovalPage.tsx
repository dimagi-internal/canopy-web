import { useEffect, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { fmtDateTime } from '@/lib/format'
import { scopedPath } from '@/lib/scopedLinks'
import { Button, Loading } from 'canopy-ui/ui'
import { approveWithPasskey, decideApproval, getApproval, type ApprovalCard } from '@/api/approvals'
import { stopWorkRequest } from '@/api/startAtOnce'
import { openInBrowser, PASSKEY_IN_BROWSER, passkeysWorkHere, useWhileAway } from '@/auth/passkeyHere'
import { AwsSealedApprove } from '@/components/approvals/AwsSealedApprove'
import { CredentialChangeApprove } from '@/components/approvals/CredentialChangeApprove'
import { FleetNewKeyApprove } from '@/components/approvals/FleetNewKeyApprove'

const OUTCOME: Record<ApprovalCard['status'], string> = {
  pending: 'Waiting',
  done: 'Approved and done',
  failed: 'Approved, but it could not be done',
  declined: 'Declined',
  cancelled: 'Withdrawn',
  expired: 'Expired',
}

/** Kinds whose plan reads the same every time: it goes under the buttons, and the server's one-line
 *  summary (what is asked this time) leads. Any other kind's plan is what is being approved, so it stays
 *  above them. */
const STANDARD_PLAN: ReadonlySet<string> = new Set(['agent.act_as'])

/** Kinds whose approval starts an agent's work, so "no agent involved" is not true of them. */
const STARTS_AN_AGENT: ReadonlySet<string> = new Set(['agent.run_turns', 'agent.work_request', 'agent.outbound'])

function sameOrigin(url: string): boolean {
  try {
    return new URL(url).origin === window.location.origin
  } catch {
    return false
  }
}

/**
 * One step of a plan, with a link to this Canopy made clickable (a release's step that opens its
 * code review). Only this Canopy's own: a plan also quotes what a submitter wrote, and someone
 * deciding shouldn't be one click from a page that person chose.
 */
function PlanStep({ text }: { text: string }): JSX.Element {
  return (
    <>
      {text.split(/(https?:\/\/\S+)/).map((part, i) =>
        i % 2 === 1 && sameOrigin(part) ? (
          <a key={i} href={part} className="text-primary hover:underline" target="_blank" rel="noreferrer">{part}</a>
        ) : (
          part
        ),
      )}
    </>
  )
}

/** An earlier request for the same thing, said before anything else: the two read alike, so this one is
 *  easily taken for the one already approved. */
function Replaces({ earlier, waiting }: { earlier: NonNullable<ApprovalCard['replaces']>; waiting: boolean }): JSX.Element {
  const names = earlier.names.join(', ')
  const at = fmtDateTime(earlier.at)
  return (
    <p
      className="mb-3 rounded-md border border-border bg-muted/40 p-3 text-[13px] text-foreground [overflow-wrap:anywhere]"
      data-testid="approval-replaces"
    >
      {earlier.status === 'pending' ? (
        <><b>Not the same as the one asked on {at}</b>, which is still waiting: {names}.</>
      ) : (
        <>
          <b>Replaces the one {earlier.by_you ? 'you' : earlier.by || 'someone'} approved on {at}</b>
          {earlier.status === 'failed' && ', which could not be done'}: {names}.
          {waiting && ' That approval does not cover this one.'}
        </>
      )}{' '}
      <Link to={earlier.url} className="text-primary hover:underline">Open the earlier one</Link>
    </p>
  )
}

/**
 * One approval request (`/w/:workspace/approvals/:id`) — the page a push, a Slack message, an email and
 * an alert all open. Top to bottom: an earlier request it could be taken for; what is asked this time, with a link to the session asking; the
 * buttons; then what is the same for every request. What approving WILL DO is the server's rendering of
 * the request's typed params; the requester's own words are kept apart and labelled as theirs. `?do=approve|decline`
 * (the email's buttons) pre-selects the choice and asks for one more tap — a link never decides by itself.
 * A kind whose approval needs a passkey (`step_up`) is approved here and nowhere else: every other channel
 * links to this page instead of offering Approve, and approving asks for a passkey touch made for this
 * request (a recent one for something else does not count). In the Canopy Runner app, where no passkey
 * can be used, approving opens this page in the person's browser and this one follows it.
 */
export function ApprovalPage(): JSX.Element | null {
  const { approvalId } = useParams()
  const [search] = useSearchParams()
  const chosen = search.get('do') === 'approve' || search.get('do') === 'decline' ? search.get('do') : null
  const [card, setCard] = useState<ApprovalCard | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)
  const [inBrowser, setInBrowser] = useState(false)
  useWhileAway(
    () => approvalId && getApproval(approvalId).then(setCard).catch(() => undefined),
    inBrowser && card?.status === 'pending',
  )

  useEffect(() => {
    if (!approvalId) return
    let cancelled = false
    getApproval(approvalId)
      .then((c) => !cancelled && setCard(c))
      .catch((e: unknown) => !cancelled && setError(e instanceof Error ? e.message : 'Could not load the request'))
    return () => {
      cancelled = true
    }
  }, [approvalId])

  if (!approvalId) return null
  if (error && !card) return <p className="max-w-2xl text-sm text-destructive">{error}</p>
  if (!card) return <Loading rows={5} className="max-w-2xl" />

  // A kind whose approval needs work only this browser can do (a sealed AWS session).
  const sealedStep = card.client_step?.name === 'aws.sealed_session'
    ? { agent: String(card.client_step.agent), request: Number(card.client_step.request) } : null
  // An agent's own vault change: this browser writes its values under the vault key.
  const vaultStep = card.client_step?.name === 'vault.credential_change'
    ? { agent: String(card.client_step.agent), request: Number(card.client_step.request) } : null
  // Machines this person approved have a new key: this browser checks their proof and signs.
  const newKeyStep = card.client_step?.name === 'fleet.new_key'
    ? { fleet: String(card.client_step.fleet), charters: (card.client_step.charters as string[]).map(String) } : null

  const decide = async (decision: 'approve' | 'decline', choice = '') => {
    setBusy(true)
    setError(null)
    try {
      setCard(
        decision === 'approve' && card.step_up
          ? await approveWithPasskey(card.id, comment.trim(), choice)
          : await decideApproval(card.id, decision, comment.trim()),
      )
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Something went wrong')
      // Someone else may have decided first: show what happened.
      getApproval(card.id).then(setCard).catch(() => undefined)
    } finally {
      setBusy(false)
    }
  }

  // Started on their words in a conversation (`apps/approvals/live_yes.py`): nobody approved it here.
  const startedInChat = card.status === 'done' && card.decided?.via === 'conversation'
  const canStop = card.kind === 'agent.work_request' && card.status === 'done' && !card.result.stopped_at

  const stopWork = async () => {
    setBusy(true)
    setError(null)
    try {
      await stopWorkRequest(card.id)
      setCard(await getApproval(card.id))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not stop it')
    } finally {
      setBusy(false)
    }
  }

  // Closed because the ask was over, not because its time ran out: `outcome` says why.
  const lapsed = card.status === 'expired' && !!card.result.lapsed
  const standardPlan = STANDARD_PLAN.has(card.kind)
  const plan = (
    <div className={standardPlan ? '' : 'mt-4'} data-testid="approval-plan">
      <h2 className="text-[12px] font-semibold uppercase tracking-wide text-muted-foreground">
        {startedInChat ? 'What was started' : 'If you approve, this happens'}
      </h2>
      <ol className="mt-1 list-decimal space-y-0.5 pl-5 text-[13px] text-foreground [overflow-wrap:anywhere]">
        {card.plan.map((s, i) => (
          <li key={i} className="whitespace-pre-wrap"><PlanStep text={s} /></li>
        ))}
      </ol>
    </div>
  )

  return (
    <div className="max-w-2xl space-y-4" data-testid="approval-card">
      <section className="rounded-lg border border-border bg-card p-5" aria-label="The request">
        {card.replaces && <Replaces earlier={card.replaces} waiting={card.status === 'pending'} />}
        <p className="text-[12px] text-muted-foreground" data-testid="approval-kind">
          {card.kind_label} · asked by {card.requested_by || (newKeyStep ? 'canopy' : 'someone')}
          {card.session_url && (
            <>
              {' · '}
              <Link to={card.session_url} className="text-primary hover:underline" data-testid="approval-session">
                Open the session
              </Link>
            </>
          )}
        </p>
        <h1 className="mt-1 text-lg font-semibold text-foreground">{card.title}</h1>

        {standardPlan ? (
          <p className="mt-1 text-[13px] text-foreground [overflow-wrap:anywhere]" data-testid="approval-summary">
            {card.summary}
          </p>
        ) : (
          plan
        )}

        {(card.reason || card.evidence.length > 0) && (
          <div className="mt-5 rounded-md border border-border bg-muted/40 p-3" data-testid="approval-theirs">
            <h2 className="text-[12px] font-semibold uppercase tracking-wide text-muted-foreground">
              In {card.requested_by ? `${card.requested_by}’s` : 'their'} own words
            </h2>
            {card.reason && <p className="mt-1 text-[13px] text-foreground whitespace-pre-wrap">{card.reason}</p>}
            {card.evidence.map((e, i) => (
              <blockquote key={i} className="mt-2 border-l-2 border-border pl-3 text-[13px] text-foreground">
                <span className="whitespace-pre-wrap [overflow-wrap:anywhere]">{e.quote}</span>
                <footer className="mt-0.5 text-[12px] text-muted-foreground">
                  {e.who || 'someone'}
                  {e.source_url && (
                    <>
                      {' · '}
                      <a href={e.source_url} className="text-primary hover:underline" target="_blank" rel="noreferrer">
                        source
                      </a>
                    </>
                  )}
                </footer>
              </blockquote>
            ))}
          </div>
        )}
      </section>

      {card.status === 'pending' ? (
        <section className="rounded-lg border border-border bg-card p-4" aria-label="Decide">
          {chosen && (
            <p className="mb-2 text-[13px] text-foreground" data-testid="approval-confirm">
              You chose to <b>{chosen}</b> this. Tap {chosen === 'approve' ? 'Approve' : 'Decline'} to confirm.
            </p>
          )}
          {card.step_up && card.can_decide && (
            <p className="mb-2 text-[13px] text-muted-foreground" data-testid="approval-passkey">
              Approving this needs your passkey. Declining doesn&rsquo;t.
            </p>
          )}
          {!card.can_decide && (
            <p className="mb-2 text-[13px] text-muted-foreground" data-testid="approval-cannot">
              You can look, but not decide: {card.why_not || `this needs ${card.needs}`}.
            </p>
          )}
          <textarea
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            placeholder="A note (optional)"
            aria-label="A note"
            rows={2}
            className="w-full"
          />
          {error && <p className="mt-2 text-sm text-destructive">{error}</p>}
          {card.step_up && card.can_decide && !passkeysWorkHere() && (
            <p className="mt-2 text-[12px] text-muted-foreground" data-testid="approval-in-browser">
              {inBrowser ? 'Waiting for you to approve in your browser…' : PASSKEY_IN_BROWSER}
            </p>
          )}
          <div className="mt-3 flex flex-wrap gap-2">
            {sealedStep && passkeysWorkHere() ? (
              <AwsSealedApprove card={card} step={sealedStep} comment={comment.trim()} onCard={setCard} />
            ) : vaultStep && passkeysWorkHere() ? (
              <CredentialChangeApprove card={card} step={vaultStep} comment={comment.trim()} onCard={setCard} />
            ) : newKeyStep && passkeysWorkHere() ? (
              <FleetNewKeyApprove card={card} step={newKeyStep} comment={comment.trim()} onCard={setCard} />
            ) : card.step_up && !passkeysWorkHere() ? (
              <Button
                variant={inBrowser || chosen === 'decline' ? 'outline' : 'default'}
                disabled={!card.can_decide}
                data-testid="approval-approve"
                onClick={() => {
                  openInBrowser(card.url)
                  setInBrowser(true)
                }}
              >
                {inBrowser ? 'Open it again' : 'Approve in your browser'}
              </Button>
            ) : (card.choices ?? []).length > 0 ? (
              (card.choices ?? []).map((c, i) => (
                <Button
                  key={c.value}
                  variant={i === 0 && chosen !== 'decline' ? 'default' : 'outline'}
                  disabled={busy || !card.can_decide}
                  data-testid={`approval-choose-${c.value}`}
                  onClick={() => void decide('approve', c.value)}
                >
                  {c.label}
                </Button>
              ))
            ) : (
              <Button
                variant={chosen === 'decline' ? 'outline' : 'default'}
                disabled={busy || !card.can_decide}
                data-testid="approval-approve"
                onClick={() => void decide('approve')}
              >
                {card.step_up ? 'Approve with your passkey' : 'Approve'}
              </Button>
            )}
            <Button
              variant={chosen === 'decline' ? 'default' : 'outline'}
              disabled={busy || !card.can_decide}
              data-testid="approval-decline"
              onClick={() => void decide('decline')}
            >
              Decline
            </Button>
          </div>
        </section>
      ) : (
        <section className="rounded-lg border border-border bg-card p-4 text-[13px]" data-testid="approval-outcome">
          <b>{lapsed ? 'Closed' : startedInChat ? 'Started' : OUTCOME[card.status]}</b> — {card.outcome}
          {card.decided?.comment && <span className="block text-muted-foreground">“{card.decided.comment}”</span>}
          {card.status === 'failed' && <p className="mt-1 text-destructive">{card.error}</p>}
          {card.status === 'done' && newKeyStep && (
            <p className="mt-1 text-muted-foreground" data-testid="approval-new-key-finish">
              Closed this page before it finished?{' '}
              <Link className="underline" to={scopedPath(card.workspace, `/settings/topology/fleets/${newKeyStep.fleet}`)}>
                Finish on the fleet&rsquo;s page
              </Link>
            </p>
          )}
          {card.status === 'done' && sealedStep && passkeysWorkHere() && (
            <div className="mt-3">
              <AwsSealedApprove card={card} step={sealedStep} comment="" renew onCard={setCard} />
            </div>
          )}
          {canStop && (
            <div className="mt-3">
              <Button variant="outline" disabled={busy} data-testid="approval-stop-work" onClick={() => void stopWork()}>
                Stop this work
              </Button>
            </div>
          )}
          {error && <p className="mt-2 text-destructive">{error}</p>}
          <ol className="mt-3 space-y-0.5 text-[12px] text-muted-foreground" data-testid="approval-history">
            {card.history.map((h, i) => (
              <li key={i}>
                {lapsed && h.kind === 'expired' ? 'closed' : h.kind}
                {h.by ? ` · ${h.by}` : ''}
              </li>
            ))}
          </ol>
        </section>
      )}

      <section className="rounded-lg border border-border bg-card p-5" aria-label="How this works" data-testid="approval-how">
        {standardPlan && plan}
        <p className="mt-2 text-[12px] text-muted-foreground">
          {standardPlan ? 'This' : 'The list above'} is exactly what runs — canopy does it as you, with no agent involved
          {STARTS_AN_AGENT.has(card.kind) ? ', except this kind, which starts the runs listed' : ''}.
        </p>
        <div className="mt-3" data-testid="approval-if-decline">
          <h2 className="text-[12px] font-semibold uppercase tracking-wide text-muted-foreground">
            If you decline
          </h2>
          <p className="mt-1 text-[13px] text-foreground">{card.if_declined}</p>
        </div>
        <p className="mt-3 text-[11px] text-muted-foreground">
          Needs {card.needs}.
          {card.sent_to.length > 0 && <> Sent to {card.sent_to.join(', ')}.</>}
        </p>
      </section>
    </div>
  )
}
