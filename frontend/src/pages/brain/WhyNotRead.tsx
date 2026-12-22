import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { whyNotRead, type BrainWhy, type BrainState } from '@/api/brain'
import { FIELD, messageOf, Section } from './parts'

/** "Why can't this session be read?": for a session you are in or read yourself, whether a learner may read it and,
 *  if not, why, by the same rule every learning read asks. A reason about a person says "you" or "someone in it". */
export function WhyNotRead({ ws, state }: { ws: string; state: BrainState }): JSX.Element {
  const [session, setSession] = useState('')
  const [learner, setLearner] = useState('project-readers')
  const [got, setGot] = useState<BrainWhy | null>(null)
  const [error, setError] = useState('')
  // A session's id, or the link to its page.
  const id = (session.trim().match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i) ?? [''])[0]
  return (
    <Section title="Why is a session not read?"
             note="For a session you are in or read yourself: whether a learner may read it, and why not. Nobody else is named.">
      <form
        aria-label="Why is a session not read"
        className="flex flex-wrap items-center gap-2 text-xs"
        onSubmit={(e) => {
          e.preventDefault()
          setError('')
          setGot(null)
          whyNotRead(ws, id, learner).then(setGot, (err: unknown) => setError(messageOf(err, 'Could not look that up')))
        }}
      >
        <input aria-label="Session" placeholder="session id or link" value={session}
               onChange={(e) => setSession(e.target.value)} className={`w-80 ${FIELD}`} />
        <select aria-label="Learner" value={learner} onChange={(e) => setLearner(e.target.value)} className={FIELD}>
          {state.learners.map((l) => <option key={l.slug} value={l.slug}>{l.slug}</option>)}
        </select>
        <Button size="sm" variant="outline" type="submit" disabled={!id}>Look up</Button>
      </form>
      {error && <p className="text-xs text-destructive">{error}</p>}
      {got && (
        <p role="status" className="text-xs">
          {got.eligible ? `${got.learner} may read it.` : `${got.learner} may not read it: ${got.explanation}.`}
        </p>
      )}
    </Section>
  )
}
