import { useEffect, useState } from 'react'
import { getSessionContext } from '@/api/chat'
import type { RefusalWords } from '@/components/chat/RefusalNotice'

/** What the held composer says when the preview refuses: the notice above it holds the why and the fix. */
export const COMPOSER_REFUSED = "You can't send a message here: the note above says why and how to fix it."

/** The refusal, and whose conversation it is when it is confined to one caller ("" when unnamed). */
export type PreviewRefusal = RefusalWords & { caller: string }

/**
 * Whether you could take a turn here, before you type: the Turn Context preview
 * (`GET /api/canopy-sessions/{id}/context`), which the same rule a real turn is resolved by
 * answers. The refusal when it says no; null when it says yes, is withheld, or could not be
 * read. A failed read never blocks the composer: the server still decides on send.
 *
 * `refresh` re-asks when something that could change the answer changes (your role here,
 * the session's content, its CLI). While it re-asks, the last answer for this session stays:
 * clearing it first made the page flicker whenever the session's details landed after the
 * preview — the refusal notice and a caller's read-only label
 * went away for a round trip, leaving an open composer that sent into the conversation the
 * preview had just said you could not write in. A different session starts with no answer.
 */
export function usePreviewRefusal(sessionId: string | undefined, refresh: unknown): PreviewRefusal | null {
  const [answer, setAnswer] = useState<{ sessionId: string; refusal: PreviewRefusal | null } | null>(null)
  useEffect(() => {
    if (!sessionId) return
    let cancelled = false
    getSessionContext(sessionId)
      .then((out) => {
        if (cancelled) return
        const ctx = out.turn_context
        setAnswer({
          sessionId,
          refusal: ctx && ctx.access === 'refused' && ctx.refusal
            ? { ...ctx.refusal, caller: out.session_context?.caller ?? '' } : null,
        })
      })
      .catch(() => {
        // The server decides on send; a preview that could not be read refuses nothing.
        if (!cancelled) setAnswer({ sessionId, refusal: null })
      })
    return () => {
      cancelled = true
    }
  }, [sessionId, refresh])
  return answer && answer.sessionId === sessionId ? answer.refusal : null
}
