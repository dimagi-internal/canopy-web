import { useState, type JSX } from 'react'
import { Loading } from 'canopy-ui/ui'

import { getBrainReview, type BrainOutput, type BrainReview as Review } from '@/api/brain'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { BrainAudits } from './BrainAudits'
import { FindingRow } from './BrainFinding'

// THIS WEEK'S REVIEW (/w/:workspace/brain, the default tab): the audits drawn for the viewer (`BrainAudits.tsx`), then
// the few open findings that need the viewer's answer or can be started now, ranked by the server
// (`apps/brain/review.py`: how much each matters times how sure learning is), never the whole inbox. Each is the
// Findings tab's own row. Below, how
// often people have agreed with the shadow auto-decider (`apps/brain/autodecide.py`): it changes nothing until that
// agreement is high enough, over enough decisions, for its gate to open.

export function BrainReview({ ws }: { ws: string }): JSX.Element {
  const { data, error, setData } = useLoad(() => getBrainReview(ws), [ws])
  const [openId, setOpenId] = useState(0)
  const [rowError, setRowError] = useState('')
  if (error) return <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return <Loading />
  const replace = (o: BrainOutput) =>
    setData((d) => (d ? { ...d, findings: d.findings.map((x) => (x.id === o.id ? o : x)) } : d))
  const decided = data.findings.filter((o) => o.status !== 'open').length
  return (
    <div className="space-y-6" data-testid="brain-review">
      <BrainAudits ws={ws} />
      <section aria-label="This week's review" className="space-y-2">
        <header>
          <h2 className="text-[14px] font-semibold text-foreground">Most worth your time this week</h2>
          <p className="text-[12px] text-muted-foreground">
            {data.open === 0 ? 'Nothing is waiting on you.'
              : `The top ${data.findings.length} of ${data.open} that need your answer or are ready to hand off, by how much each `
                + `matters and how sure learning is${decided ? ` (${decided} dealt with)` : ''}. The rest are in Findings.`}
          </p>
        </header>
        {rowError && <p className="text-[12px] text-destructive">{rowError}</p>}
        {data.findings.length > 0 && (
          <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
            {data.findings.map((o) => (
              <FindingRow key={o.id} ws={ws} o={o} open={openId === o.id}
                          onToggle={() => setOpenId(openId === o.id ? 0 : o.id)} onChange={replace} onError={setRowError} />
            ))}
          </ul>
        )}
      </section>
      <Shadow rows={data.shadow} />
    </div>
  )
}

function Shadow({ rows }: { rows: Review['shadow'] }): JSX.Element {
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
