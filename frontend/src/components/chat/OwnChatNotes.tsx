import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { listOwnChatNotes, type OwnChatNotes as Notes } from '@/api/chat'

const STATE: Record<Notes['notes'][number]['state'], string> = {
  waiting: 'not read by the agent yet',
  shown: 'given to the agent',
  expired: 'too old, not given to the agent',
}

/** What the agent's other sessions left in this chat for you: the results of schedules you set up here, posted by their
 *  runs; the notes you passed on from its other chats; and a link to each note that waits for you, whose words are on
 *  its approval's page alone. Never drawn as a message: you did not type them. Open while the agent has not read one. `refresh`: read again when it changes. */
export function OwnChatNotes({ sessionId, agent, refresh }: { sessionId: string; agent: string; refresh?: unknown }) {
  const [held, setHeld] = useState<{ id: string; read: Notes } | null>(null)
  useEffect(() => {
    let live = true
    listOwnChatNotes(sessionId)
      .then((read) => { if (live) setHeld({ id: sessionId, read }) })
      .catch(() => undefined)
    return () => { live = false }
  }, [sessionId, refresh])

  if (held?.id !== sessionId) return null
  const { notes = [], waiting_for_you: waiting = [], schedule_results: results = [] } = held.read
  if (notes.length === 0 && waiting.length === 0 && results.length === 0) return null
  return (
    <div className="border-b border-border bg-muted/40 px-4 py-1 text-[12px] text-foreground">
      {waiting.map((n) => (
        <p key={n.id} className="m-0" data-testid="own-chat-note-waiting">
          {agent} has a note for this chat from another of its chats with you, and hasn&rsquo;t been given it.{' '}
          <Link to={`/approvals/${n.approval_id}`} className="underline hover:text-muted-foreground">
            Read it and decide
          </Link>
        </p>
      ))}
      {results.length > 0 && (
        <details open={results.some((r) => !r.shown_at)} data-testid="schedule-results">
          <summary className="cursor-pointer">
            {results.length === 1 ? 'An automatic result' : `${results.length} automatic results`} from schedules you set
            up in this chat
          </summary>
          <ul className="m-0 max-h-40 list-none overflow-y-auto p-0">
            {results.map((r) => (
              <li key={r.id} className="border-t border-border py-1">
                <span className="text-muted-foreground">
                  Automatic · {r.schedule_name} · posted by {agent} {new Date(r.posted_at).toLocaleString()} ·{' '}
                  {STATE[r.shown_at ? 'shown' : 'waiting']}
                </span>
                <p className="m-0 whitespace-pre-wrap break-words">{r.text}</p>
              </li>
            ))}
          </ul>
        </details>
      )}
      {notes.length > 0 && (
        <details open={notes.some((n) => n.state === 'waiting')} data-testid="own-chat-notes">
          <summary className="cursor-pointer">
            {notes.length === 1 ? 'A note' : `${notes.length} notes`} from {agent}&rsquo;s other chats with you, passed
            on by you
          </summary>
          <ul className="m-0 max-h-40 list-none overflow-y-auto p-0">
            {notes.map((n) => (
              <li key={n.id} className="border-t border-border py-1">
                <span className="text-muted-foreground">
                  Written by {agent} · you passed it on {new Date(n.passed_on_at).toLocaleString()} · {STATE[n.state]}
                  {n.from_session_id && (
                    <> · <Link to={`/ide/${n.from_session_id}`} className="underline hover:text-foreground">
                      the chat it came from</Link></>
                  )}
                </span>
                <p className="m-0 whitespace-pre-wrap break-words">{n.text}</p>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}
