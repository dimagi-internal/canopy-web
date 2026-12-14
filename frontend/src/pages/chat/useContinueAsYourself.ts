import { useCallback, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ApiError } from '@/api/problem'
import { continueSession, type ChatSession } from '@/api/chat'
import { scopedPath } from '@/lib/scopedLinks'

/**
 * "Work on this myself": from a conversation confined to its caller, start your own session with the
 * same agent, carrying what you typed, and open it. If it fails, your words go back in the box (`putBack`)
 * beside why. `sessionPath` is where the new session opens (/ide keeps it in /ide).
 */
export function useContinueAsYourself(sessionId: string, sessionPath?: (s: ChatSession) => string) {
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [putBack, setPutBack] = useState<{ text: string; seq: number } | null>(null)
  const running = useRef(false)

  const returnWords = useCallback((text: string) => {
    if (text) setPutBack((p) => ({ text, seq: (p?.seq ?? 0) + 1 }))
  }, [])

  const start = async (text: string) => {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    try {
      const mine = await continueSession(sessionId, text)
      navigate(sessionPath ? sessionPath(mine) : scopedPath(mine.workspace, `/sessions/${encodeURIComponent(mine.id)}`))
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not start your session. Your words are still in the box.')
      returnWords(text)
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return { start, busy, error, putBack, returnWords }
}
