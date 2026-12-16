import { useEffect, useState } from 'react'

import {
  listMyDirectSessions,
  setMyDirectSessionIncluded,
  type DirectSession,
  type DirectSessions,
} from '@/api/learningMode'
import { Td, Th, Tr } from '@/components/DataTable'

const DAY = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short' })

/** What the row is called: the agent's title for it, else the folder it was opened in. */
function sessionLabel(s: DirectSession): string {
  const name = s.title || (s.folder ? `Session in ${s.folder}` : 'Session')
  const resumed = s.parts - 1
  return resumed > 0 ? `${name} (resumed ${resumed} ${resumed === 1 ? 'time' : 'times'})` : name
}

/** "25 Nov – 15 Dec", one date when it started and last ran the same day. */
function sessionDates(s: DirectSession): string {
  const from = DAY.format(new Date(s.started_at))
  const to = DAY.format(new Date(s.last_activity_at))
  return from === to ? from : `${from} – ${to}`
}

/** Settings → Learning: the conversations a person had with their agents in Claude Code on their own computer,
 *  and one switch per conversation that lets their coach read it. Every switch starts off; switching one off
 *  stops the coach's next read. */
export function DirectSessionsCard() {
  const [data, setData] = useState<DirectSessions | null>(null)
  const [saving, setSaving] = useState('')
  const [rowError, setRowError] = useState<{ id: string; message: string } | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    listMyDirectSessions()
      .then(setData)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load'))
  }, [])

  if (!data) return error ? <p className="text-sm text-destructive">{error}</p> : null

  const change = async (turnId: string, included: boolean) => {
    setSaving(turnId)
    setRowError(null)
    try {
      setData(await setMyDirectSessionIncluded(turnId, included))
    } catch (e) {
      setRowError({ id: turnId, message: e instanceof Error ? e.message : 'Could not change this session' })
    } finally {
      setSaving('')
    }
  }

  return (
    <section
      className="rounded-xl border border-border bg-card p-5 space-y-3"
      aria-label="Agent sessions from your computer"
    >
      <h2 className="text-sm font-semibold text-foreground">Agent sessions from your computer</h2>
      <p className="text-sm text-foreground">
        When you work with one of your agents in Claude Code on your own computer, the conversation shows up here.
        Your coach sees only the ones you switch on.
      </p>
      <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
        <li>Off until you switch it on.</li>
        <li>Includes what the agent read in that session, such as emails or documents.</li>
        <li>Switch it off any time; your coach stops reading it.</li>
      </ul>
      {!data.learning_mode && (
        <p role="note" className="text-xs text-foreground" data-testid="direct-sessions-learning-off">
          Learning mode is off, so your coach can&apos;t read any of these yet.{' '}
          <a
            href="#learning-mode"
            className="underline"
            onClick={(e) => {
              const card = document.getElementById('learning-mode')
              if (card) {
                e.preventDefault()
                card.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
              }
            }}
          >
            Turn on learning mode above first.
          </a>
        </p>
      )}
      {data.sessions.length === 0 ? (
        <p className="text-xs text-muted-foreground">No sessions with your agents from your computer yet.</p>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <Tr head="label">
              <Th>Session</Th>
              <Th>Agent</Th>
              <Th>Dates</Th>
              <Th>Share with coach</Th>
            </Tr>
          </thead>
          <tbody>
            {data.sessions.map((s) => {
              const label = sessionLabel(s)
              const busy = saving === s.turn_id
              const failed = rowError?.id === s.turn_id ? rowError.message : ''
              return (
                <Tr key={s.turn_id} top>
                  <Td>{label}</Td>
                  <Td>{s.agent_name}</Td>
                  <Td nowrap tone="muted">
                    {sessionDates(s)}
                    {s.status === 'running' && <span className="ml-1 text-foreground">· open now</span>}
                  </Td>
                  <Td>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        role="switch"
                        aria-checked={s.included}
                        aria-label={`Share with coach: ${label}`}
                        disabled={saving !== ''}
                        onClick={() => void change(s.turn_id, !s.included)}
                        className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border border-border transition-colors disabled:opacity-60 ${
                          s.included ? 'bg-primary' : 'bg-muted'
                        }`}
                      >
                        <span
                          className={`inline-block h-4 w-4 rounded-full bg-background shadow transition-transform ${
                            s.included ? 'translate-x-4' : 'translate-x-0.5'
                          }`}
                        />
                      </button>
                      <span className="text-xs text-foreground" data-testid={`share-state-${s.turn_id}`}>
                        {busy ? 'Saving…' : s.included ? 'Shared' : 'Not shared'}
                      </span>
                    </div>
                    {failed && (
                      <p role="alert" className="mt-1 text-xs text-destructive">
                        {failed}
                      </p>
                    )}
                  </Td>
                </Tr>
              )
            })}
          </tbody>
        </table>
      )}
    </section>
  )
}
