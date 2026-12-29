import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { listOwnChatNotes, type OwnChatNote } from '@/api/chat'

const STATE: Record<OwnChatNote['state'], string> = {
  waiting: 'not read by the agent yet',
  shown: 'given to the agent',
  expired: 'too old, not given to the agent',
}

/** What the agent's other chats with you left here by themselves. Never drawn as a message: nobody typed them.
 *  Open while one still waits. `refresh`: read again when it changes. */
export function OwnChatNotes({ sessionId, agent, refresh }: { sessionId: string; agent: string; refresh?: unknown }) {
  const [held, setHeld] = useState<{ id: string; notes: OwnChatNote[] } | null>(null)
  useEffect(() => {
    let live = true
    listOwnChatNotes(sessionId)
      .then((notes) => { if (live) setHeld({ id: sessionId, notes }) })
      .catch(() => undefined)
    return () => { live = false }
  }, [sessionId, refresh])

  if (held?.id !== sessionId || held.notes.length === 0) return null
  const { notes } = held
  return (
    <details open={notes.some((n) => n.state === 'waiting')} data-testid="own-chat-notes"
      className="border-b border-border bg-muted/40 px-4 py-1 text-[12px] text-foreground">
      <summary className="cursor-pointer">
        {notes.length === 1 ? 'An automatic note' : `${notes.length} automatic notes`} from {agent}&rsquo;s other chats
        with you
      </summary>
      <ul className="m-0 max-h-40 list-none overflow-y-auto p-0">
        {notes.map((n) => (
          <li key={n.id} className="border-t border-border py-1">
            <span className="text-muted-foreground">
              {new Date(n.written_at).toLocaleString()} · {STATE[n.state]}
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
  )
}
