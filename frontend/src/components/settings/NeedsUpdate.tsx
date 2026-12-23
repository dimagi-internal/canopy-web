import type { JSX } from 'react'

import { NEEDS_UPDATE_HELP, needsUpdateLead, needsUpdateNote, type NeedsUpdate as Row } from '@/connections/reachWords'

/** The runners that keep a connection but need a newer canopy to use it: one folded line, however many there are,
 *  on the connection's page and in Settings alike. */
export function NeedsUpdate({ runners }: { runners: readonly Row[] }): JSX.Element | null {
  if (runners.length === 0) return null
  return (
    <details data-testid="needs-update" className="text-[12px] text-muted-foreground">
      <summary className="cursor-pointer">{needsUpdateLead(runners.length)}</summary>
      <p className="mt-1">{NEEDS_UPDATE_HELP}</p>
      <ul className="list-disc pl-5">
        {runners.map((m) => <li key={m.runner}>{needsUpdateNote(m)}</li>)}
      </ul>
    </details>
  )
}
