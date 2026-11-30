import { useEffect, useRef, useState, type JSX } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { createSession, sendMessage } from '@/api/chat'
import { scopedPath } from '@/lib/scopedLinks'

/** What starting a session from the box does — injectable for tests. */
export interface AskStarter {
  start(agent: { slug: string; workspace?: string | null }, text: string): Promise<{ id: string; workspace: string }>
}

/** A new session with the agent, the words its first message — the same two calls
 *  a voice note makes (VoiceNotePage's `browserSender`). Where it runs is the
 *  agent's own runner order ("Auto"), as NewChatMenu starts it by default. */
export const browserStarter: AskStarter = {
  async start(agent, text) {
    const title = text.split(/\s+/).slice(0, 10).join(' ').slice(0, 80)
    const session = await createSession({ agentSlug: agent.slug, workspace: agent.workspace ?? undefined, title })
    try {
      await sendMessage(session.id, text)
    } catch (err) {
      throw new SentButUndelivered(session, err)
    }
    return { id: session.id, workspace: session.workspace }
  },
}

/** The session was made but the first message did not go; the person can open it and resend. */
export class SentButUndelivered extends Error {
  readonly session: { id: string; workspace: string }
  constructor(session: { id: string; workspace: string }, cause: unknown) {
    super(cause instanceof Error ? cause.message : 'could not send')
    this.session = session
  }
}

/**
 * "Ask <agent>": type what you want, and a session with the agent opens with it as
 * the first message. `autoFocus` puts the cursor in the box (the Agents list's Ask
 * opens the Overview with `?ask=1`).
 */
export function AskAgentBox({
  agent,
  autoFocus = false,
  starter = browserStarter,
}: {
  agent: { slug: string; name: string; workspace?: string | null }
  autoFocus?: boolean
  starter?: AskStarter
}): JSX.Element {
  const navigate = useNavigate()
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<{ message: string; session?: { id: string; workspace: string } } | null>(null)
  const box = useRef<HTMLTextAreaElement>(null)
  const name = agent.name || agent.slug

  useEffect(() => {
    if (autoFocus) box.current?.focus()
  }, [autoFocus])

  const ask = () => {
    const words = text.trim()
    if (!words || busy) return
    setBusy(true)
    setError(null)
    starter
      .start(agent, words)
      .then((s) => navigate(scopedPath(s.workspace, `/sessions/${s.id}`)))
      .catch((err: unknown) => {
        setBusy(false)
        if (err instanceof SentButUndelivered) setError({ message: err.message, session: err.session })
        else setError({ message: err instanceof Error ? err.message : 'could not start a session' })
      })
  }

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        ask()
      }}
      className="rounded-lg border border-border bg-card p-3"
    >
      <label htmlFor={`ask-${agent.slug}`} className="text-sm font-semibold text-foreground">
        Ask {name}
      </label>
      <textarea
        id={`ask-${agent.slug}`}
        ref={box}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          // Enter sends, Shift+Enter is a new line — as in a session.
          if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault()
            ask()
          }
        }}
        rows={3}
        placeholder={`What do you want ${name} to do?`}
        disabled={busy}
        className="mt-2 w-full resize-y rounded-md border border-input bg-input px-2.5 py-2 text-[13px] text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-1 focus:ring-primary"
      />
      <div className="mt-2 flex items-center justify-between gap-3">
        <span className="text-[12px] text-muted-foreground">Starts a session with {name} and opens it.</span>
        <Button type="submit" size="sm" disabled={busy || !text.trim()}>
          {busy ? 'Starting…' : `Ask ${name}`}
        </Button>
      </div>
      {error && (
        <p role="alert" className="mt-2 text-[12px] text-destructive">
          {error.session ? (
            <>
              The session started, but your message did not send ({error.message}).{' '}
              <Link
                to={scopedPath(error.session.workspace, `/sessions/${error.session.id}`)}
                className="font-medium text-primary hover:underline"
              >
                Open the session
              </Link>{' '}
              to send it again.
            </>
          ) : (
            <>Could not start a session: {error.message}</>
          )}
        </p>
      )}
    </form>
  )
}
