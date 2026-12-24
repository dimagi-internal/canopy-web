import type { JSX } from 'react'

import { getBrainReview } from '@/api/brain'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'

// THE AUTO-DECIDER, on the Setup and audit tab: how often people have agreed with a rule that proposes a decision on some
// findings and makes none (`apps/brain/autodecide.py`). It may act only once that agreement is high enough, over enough
// decisions, for its gate to open.

export function AutoDecider({ ws }: { ws: string }): JSX.Element | null {
  const { data, error } = useLoad(() => getBrainReview(ws), [ws])
  if (error) return <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return null
  const rows = data.shadow
  return (
    <section aria-label="The auto-decider" className="space-y-2">
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">Could findings decide themselves?</h2>
        <p className="text-[12px] text-muted-foreground">
          A rule proposes accepting or dismissing some findings and changes nothing. Each time a person decides one, we see
          whether they agreed. It may act only when, over at least 100 decisions, people disagree at most 10% of the time
          (the upper bound shown).
        </p>
      </header>
      {rows.length === 0 ? <p className="text-[12px] text-muted-foreground">No decided finding had a proposal yet.</p> : (
        <div className="overflow-x-auto">
          <table className="w-full text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="brain-shadow">
            <thead className="text-left text-muted-foreground">
              <tr><Th>Proposal</Th><Th>Type</Th><Th align="right">Decided</Th><Th align="right">Agreed</Th>
                <Th align="right">Disagree at most</Th><Th>Gate</Th></tr>
            </thead>
            <tbody className="divide-y divide-border">
              {rows.map((r) => (
                <tr key={`${r.would}:${r.type}`}>
                  <Td density="cozy" tone="foreground">{r.would}</Td>
                  <Td density="cozy" tone="secondary">{r.type || '—'}</Td>
                  <Td density="none" numeric align="right">{r.decided}</Td>
                  <Td density="none" numeric align="right">{r.agreed}</Td>
                  <Td density="none" numeric align="right">{Math.round(r.disagreement_upper * 1000) / 10}%</Td>
                  <Td density="none" tone="secondary">{r.gate_open ? 'could act' : 'shadow only'}</Td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
