import { useEffect, useRef, useState, type JSX } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { scopedPath } from '@/lib/scopedLinks'
import { SentButUndelivered, startSessionWith } from '@/lib/startSession'

export { SentButUndelivered }

/** What starting a session from the box does — injectable for tests. */
export interface AskStarter {
  start(agent: { slug: string; workspace?: string | null }, text: string): Promise<{ id: string; workspace: string }>
}

/** A new session with the agent, the words its first message (`startSessionWith`). */
export const browserStarter: AskStarter = {
  start: (agent, text) => startSessionWith({ agent, text }),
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
  label,
  placeholder,
  action,
  note,
  compose = (words) => words,
  bare = false,
}: {
  agent: { slug: string; name: string; workspace?: string | null }
  autoFocus?: boolean
  starter?: AskStarter
  /** What the box asks for, when it is not just "Ask <agent>". */
  label?: string
  placeholder?: string
  /** The button's words. */
  action?: string
  /** What sending does. */
  note?: string
  /** The message sent, from the words typed: a page adds what they are about. */
  compose?: (words: string) => string
  /** Inside a dialog, which is already a card. */
  bare?: boolean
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
      .start(agent, compose(words))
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
      className={bare ? undefined : 'rounded-lg border border-border bg-card p-3'}
    >
      <label htmlFor={`ask-${agent.slug}`} className="text-sm font-semibold text-foreground">
        {label ?? `Ask ${name}`}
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
        placeholder={placeholder ?? `What do you want ${name} to do?`}
        disabled={busy}
        className="mt-2 w-full resize-y"
      />
      <div className="mt-2 flex items-center justify-between gap-3">
        <span className="text-[12px] text-muted-foreground">{note ?? `Starts a session with ${name} and opens it.`}</span>
        <Button type="submit" size="sm" disabled={busy || !text.trim()}>
          {busy ? 'Starting…' : (action ?? `Ask ${name}`)}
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
