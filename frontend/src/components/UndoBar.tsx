import type { JSX } from 'react'
import { Button } from 'canopy-ui/ui'

/** What was just taken off a list, and one tap to put it back. It stays at the foot of the screen, in view however far
 *  down the list is, until the next one or until it is closed. */
export function UndoBar({ children, busy, onUndo, onClose }: {
  /** What happened: "Dismissed: <its name>". */
  children: string
  busy?: boolean
  onUndo: () => void
  onClose: () => void
}): JSX.Element {
  return (
    <div role="status" className="sticky bottom-3 z-20 mx-auto flex w-full max-w-xl items-center gap-2 rounded-lg border border-border bg-popover py-2 pl-4 pr-2 text-[13px] text-popover-foreground shadow-lg">
      <span className="min-w-0 flex-1 truncate">{children}</span>
      <Button size="sm" variant="outline" disabled={busy} onClick={onUndo}>Undo</Button>
      <Button size="sm" variant="ghost" onClick={onClose}>Close</Button>
    </div>
  )
}
