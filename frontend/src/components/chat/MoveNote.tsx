import { useState } from 'react'
import { ArrowRightLeft } from 'lucide-react'
import { Button } from 'canopy-ui/ui'

import type { SessionMove } from '@/api/chat'

/** The socket frame that says the session's `move` changed: read the session again. */
export const MOVE_EVENT = 'session.move'

/**
 * What the chat says about moving to another machine: a move waiting for this answer to end,
 * which whoever asked for it can cancel (Stop drops it too), or that the last one asked for was not made, and why.
 */
export function MoveNote({ move, onCancel }: {
  move: SessionMove | null | undefined
  /** Withdraw the waiting move, then read the session again. */
  onCancel: (requestId: string) => Promise<unknown>
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (!move) return null
  const cancel = () => {
    setBusy(true)
    setError('')
    onCancel(move.request_id)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'That did not work.'))
      .finally(() => setBusy(false))
  }
  return (
    <div data-testid="move-note" role="status"
      className="flex flex-wrap items-center gap-2 border-b border-border bg-card px-3 py-2 text-[12px]">
      <ArrowRightLeft className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
      <span className="min-w-0 flex-1 break-words text-foreground">{move.text}</span>
      {move.can_cancel && (
        <Button size="sm" variant="outline" disabled={busy} onClick={cancel}>
          {busy ? 'Cancelling…' : 'Cancel the move'}
        </Button>
      )}
      {error && <p className="m-0 w-full text-destructive">{error}</p>}
    </div>
  )
}
