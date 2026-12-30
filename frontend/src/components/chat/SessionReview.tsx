import { useEffect, useState } from 'react'

import { Button } from 'canopy-ui/ui'
import { askMySessionReview, getMySessionReview, withdrawMySessionReview } from '@/api/people'
import type { SessionReviewOffer } from '@/api/people'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { scopedPath } from '@/lib/scopedLinks'

/** The coach this session could be asked to review by, or null. Asked only of a session the
 *  viewer owns; a failure hides the menu item, since the offer is never what the page is for. */
export function useSessionReviewOffer(sessionId: string, enabled: boolean) {
  const [offer, setOffer] = useState<SessionReviewOffer | null>(null)
  useEffect(() => {
    if (!enabled) return
    let live = true
    getMySessionReview(sessionId)
      .then((s) => { if (live) setOffer(s.offer ?? null) })
      .catch(() => { if (live) setOffer(null) })
    return () => { live = false }
  }, [sessionId, enabled])
  return [offer, setOffer] as const
}

/** "Ask <coach> to review this": what it does, then the press; or, once asked, where the reply
 *  is and how to take it back. Each sentence is a claim about `access.turn_reach`,
 *  `interface.SESSION_REVIEW` and `apps/contacts/session_review_asks.py`. */
export function SessionReviewPanel({
  sessionId,
  offer,
  onChange,
}: {
  sessionId: string
  offer: SessionReviewOffer
  onChange: (offer: SessionReviewOffer | null) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const name = offer.name

  async function act(run: (id: string) => Promise<{ offer?: SessionReviewOffer | null }>) {
    setBusy(true)
    setError('')
    try {
      onChange((await run(sessionId)).offer ?? null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That did not work')
    } finally {
      setBusy(false)
    }
  }

  if (offer.ask) {
    const until = new Date(offer.ask.expires_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    return (
      <div className="space-y-2 text-[12px] text-foreground-secondary" data-testid="session-review-live">
        <p>
          You asked {name} to review this session. It can read this one session until {until}, only in{' '}
          <a
            className="text-primary underline"
            href={scopedPath(offer.ask.workspace, `/sessions/${offer.ask.conversation}`)}
          >
            the chat where it replies to you
          </a>.
        </p>
        <p data-testid="session-review-withdraw-says">
          Withdrawing stops {name} reading this session and stops it if it is working now. It can&apos;t make{' '}
          {name} forget what it has already read, and anything it has already said stays in that chat.
        </p>
        <Button
          disabled={busy}
          onClick={() => void act(withdrawMySessionReview)}
          data-testid="session-review-withdraw"
          variant="outline" size="sm"
        >
          {busy ? 'Withdrawing…' : 'Withdraw'}
        </Button>
        {error && <p className="text-destructive">{error}</p>}
      </div>
    )
  }

  const others = offer.others ?? []
  const choose = others.length > 0 && (
    <AgentPicker
      agents={[{ slug: offer.agent, name }, ...others.map((o) => ({ slug: o.agent, name: o.name }))]}
      value={offer.agent} label="Coach" empty="" disabled={busy}
      onChange={(slug) => { if (slug) void act((id) => getMySessionReview(id, slug)) }}
    />
  )

  if (!offer.available) {
    return (
      <div className="space-y-2 text-[12px] text-foreground-secondary">
        {choose}
        <p data-testid="session-review-reason">{offer.reason}</p>
        {error && <p className="text-destructive">{error}</p>}
      </div>
    )
  }

  return (
    <div className="space-y-2 text-[12px] text-foreground-secondary" data-testid="session-review-ask">
      {choose}
      <p>
        This opens a chat with {name}, which reads this one session, read-only, and replies to you there. You
        can withdraw it, and its access ends by itself after 7 days. Withdrawing can&apos;t undo what it has
        already read.
      </p>
      <p>
        It does not turn coaching on, reads no other session of yours, and sends no email. The session and {name}'s
        working log are yours in canopy, and the computer that does the run holds a copy while it works.
      </p>
      {offer.note && <p data-testid="session-review-note">{offer.note}</p>}
      <Button
        disabled={busy}
        onClick={() => void act((id) => askMySessionReview(id, offer.agent))}
        data-testid="session-review-press"
        size="sm"
      >
        {busy ? 'Asking…' : `Ask ${name}`}
      </Button>
      {error && <p className="text-destructive">{error}</p>}
    </div>
  )
}
