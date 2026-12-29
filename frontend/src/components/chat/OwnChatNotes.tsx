import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { listOwnChatNotes, type OwnChatNotes as Notes } from '@/api/chat'

const STATE: Record<Notes['notes'][number]['state'], string> = {
  waiting: 'not read by the agent yet',
  shown: 'given to the agent',
  expired: 'too old, not given to the agent',
}

/** Notes from the agent's other chats with you: the ones you passed on, and a link to each that waits for you, whose
 *  words are on its approval's page alone. Never drawn as a message: you did not type them. Open while the agent has
 *  not read one. `refresh`: read again when it changes. */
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
  const { notes = [], waiting_for_you: waiting = [] } = held.read
  if (notes.length === 0 && waiting.length === 0) return null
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
