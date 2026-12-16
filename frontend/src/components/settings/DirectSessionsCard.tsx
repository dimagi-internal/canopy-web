import { useEffect, useState } from 'react'

import {
  listMyDirectSessions,
  setMyDirectSessionIncluded,
  type DirectSession,
  type DirectSessions,
} from '@/api/learningMode'
import { Td, Th, Tr } from '@/components/DataTable'

function label(s: DirectSession): string {
  const parts = [s.title || s.folder]
  if (s.parts > 1) parts.push(`part ${s.part} of ${s.parts}`)
  return parts.filter(Boolean).join(' · ')
}

/** Settings → Learning: the sessions you opened with an agent in your own Claude Code, and the one switch per
 *  session that lets your coach read it. None is included until you include it; turning one off stops the
 *  coach's next read. */
export function DirectSessionsCard() {
  const [data, setData] = useState<DirectSessions | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    listMyDirectSessions()
      .then(setData)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load'))
  }, [])

  if (!data) return error ? <p className="text-sm text-destructive">{error}</p> : null

  const change = async (turnId: string, included: boolean) => {
    setBusy(turnId)
    setError('')
    try {
      setData(await setMyDirectSessionIncluded(turnId, included))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change')
    } finally {
      setBusy('')
    }
  }

  return (
    <section className="rounded-xl border border-border bg-card p-5 space-y-3" aria-label="Direct sessions with your agents">
      <h2 className="text-sm font-semibold text-foreground">Direct sessions with your agents</h2>
      <p className="text-xs text-muted-foreground">
        Sessions you open with an agent in your own Claude Code. Your coach reads only the ones you include, and
        nothing else of your local Claude Code. An included session contains what the agent read in it, such as its
        email. Turning one off stops your coach&apos;s next read.
      </p>
      {!data.learning_mode && (
        <p role="note" className="text-xs text-foreground" data-testid="direct-sessions-learning-off">
          Learning mode is off, so your coach reads none of these now. It reads the ones you include only while
          learning mode is on.
        </p>
      )}
      {data.sessions.length === 0 ? (
        <p className="text-xs text-muted-foreground">You have no direct sessions with an agent yet.</p>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <Tr head="label">
              <Th>Include in coaching</Th>
              <Th>Agent</Th>
              <Th>Date</Th>
              <Th>Session</Th>
            </Tr>
          </thead>
          <tbody>
            {data.sessions.map((s) => (
              <Tr key={s.turn_id}>
                <Td>
                  <input
                    type="checkbox"
                    aria-label={`Include in coaching: ${s.agent_name}, ${new Date(s.started_at).toLocaleString()}`}
                    checked={s.included}
                    disabled={busy !== ''}
                    onChange={(e) => void change(s.turn_id, e.target.checked)}
                    className="h-4 w-4 rounded border-input text-primary"
                  />
                </Td>
                <Td>{s.agent_name}</Td>
                <Td nowrap tone="muted">
                  {new Date(s.started_at).toLocaleDateString()}
                </Td>
                <Td>{label(s)}</Td>
              </Tr>
            ))}
          </tbody>
        </table>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </section>
  )
}
