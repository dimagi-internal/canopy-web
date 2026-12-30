import type { JSX } from 'react'
import type { SoleHoldings } from '@/api/harness'

/** The secrets only one machine can open, one line each: whose, its name and who lent it. */
export function SoleHoldingsList({ lost }: { lost: SoleHoldings }): JSX.Element {
  const holdings = lost.holdings ?? []
  const hidden = lost.hidden ?? 0
  return (
    <ul className="list-disc space-y-0.5 pl-5 text-[12px] text-foreground" data-testid="sole-holdings">
      {holdings.map((h) => (
        <li key={`${h.vault} ${(h.agents ?? []).join(' ')} ${h.name}`}>
          {h.vault ? `Vault ${h.vault}` : (h.agents ?? []).join(', ')}: {h.name}
          {h.lent_by && <span className="text-muted-foreground"> (lent by {h.lent_by})</span>}
        </li>
      ))}
      {hidden > 0 && <li className="text-muted-foreground">{hidden} more, of agents or vaults you cannot see</li>}
    </ul>
  )
}
