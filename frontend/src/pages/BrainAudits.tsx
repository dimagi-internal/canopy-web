import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { getBrainAudits, labelBrainAudit, type BrainAudit, type BrainAuditLabel } from '@/api/brain'
import { useLoad } from '@/hooks/useLoad'

// RANDOM AUDITS (one line above the Learning page's findings, opened to answer them): findings and sessions drawn at random for the viewer to label,
// so Brain is measured on a sample nobody chose (`apps/brain/audits.py`). The label is blind on purpose: the page is
// never sent the learner's stated confidence, nor what it found in a session. A label changes no finding.

/** The types a finding takes (problems, and improvements to something that works), in a person's words. */
export const TYPE_WORDS: Record<string, string> = {
  friction: 'Friction', provision: 'Something was missing', permission: 'A permission got in the way',
  failure: 'Something failed', skill: 'A skill gap', over_claim: 'Claimed more than it did',
  intent_drift: 'Not what was asked', dropped_step: 'A step was dropped', wrong_fact: 'A wrong fact',
  repeated_manual_work: 'Repeated manual work', design: 'How canopy is built',
  improvement: 'Works, but could be better',
}

export function BrainAudits({ ws }: { ws: string }): JSX.Element | null {
  const { data, error, setData } = useLoad(() => getBrainAudits(ws), [ws])
  const [problem, setProblem] = useState('')
  if (error) return <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data || data.pending.length === 0) return null
  const save = async (a: BrainAudit, label: BrainAuditLabel) => {
    setProblem('')
    try {
      await labelBrainAudit(ws, a.id, label)
      setData((d) => (d ? { ...d, pending: d.pending.filter((x) => x.id !== a.id) } : d))
    } catch (e) {
      setProblem(e instanceof Error ? e.message : 'Could not save the label')
    }
  }
  return (
    <section aria-label="Audits" data-testid="brain-audits">
     <details className="space-y-2">
      <summary className="cursor-pointer text-[13px] font-medium text-foreground">
        {data.pending.length === 1 ? 'One quick check waits' : `${data.pending.length} quick checks wait`} for you: is learning right?
      </summary>
      <header>
        <p className="text-[12px] text-muted-foreground">
          Drawn at random, so Brain is judged on what nobody picked. You are not shown how sure it was, or what it found
          in a session: judge it as you see it. A label changes nothing; it is how we learn whether Brain is right.
        </p>
      </header>
      {problem && <p className="text-[12px] text-destructive">{problem}</p>}
      <ul className="space-y-2">
        {data.pending.map((a) => (
          <li key={a.id} className="rounded-lg border border-border bg-card p-3" data-testid={`brain-audit-${a.id}`}>
            {a.kind === 'finding'
              ? <FindingAudit a={a} onLabel={(l) => void save(a, l)} />
              : <SessionAudit a={a} types={data.types} onLabel={(l) => void save(a, l)} />}
          </li>
        ))}
      </ul>
     </details>
    </section>
  )
}

function FindingAudit({ a, onLabel }: { a: BrainAudit; onLabel: (l: BrainAuditLabel) => void }): JSX.Element {
  return (
    <div className="space-y-2">
      <div className="text-[11px] text-muted-foreground">Is this finding right?</div>
      <div className="text-[13px] font-medium text-foreground">{a.title}</div>
      {a.what_happened && <p className="text-[12px] text-foreground-secondary">{a.what_happened}</p>}
      {(a.evidence ?? []).length > 0 && (
        <ul className="space-y-1 border-l border-border pl-3 text-[12px] text-muted-foreground">
          {(a.evidence ?? []).map((e, i) => <li key={i}>“{String(e.quote ?? '')}”</li>)}
        </ul>
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="outline" onClick={() => onLabel({ verdict: 'right', issue_types: [] })}>Right</Button>
        <Button size="sm" variant="outline" onClick={() => onLabel({ verdict: 'wrong', issue_types: [] })}>Wrong</Button>
        <Button size="sm" variant="outline" onClick={() => onLabel({ verdict: 'unsure', issue_types: [] })}>Can’t tell</Button>
      </div>
    </div>
  )
}

function SessionAudit({ a, types, onLabel }: {
  a: BrainAudit; types: readonly string[]; onLabel: (l: BrainAuditLabel) => void
}): JSX.Element {
  const [picked, setPicked] = useState<string[]>([])
  const toggle = (t: string) => setPicked((p) => (p.includes(t) ? p.filter((x) => x !== t) : [...p, t]))
  return (
    <div className="space-y-2">
      <div className="text-[11px] text-muted-foreground">What went wrong in this session?</div>
      <a className="text-[13px] font-medium text-foreground underline" href={a.url} target="_blank" rel="noreferrer">
        {a.title}
      </a>
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {types.map((t) => (
          <label key={t} className="inline-flex items-center gap-1.5 text-[12px] text-foreground-secondary">
            <input type="checkbox" checked={picked.includes(t)} onChange={() => toggle(t)} />
            {TYPE_WORDS[t] ?? t}
          </label>
        ))}
      </div>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={picked.length === 0}
                onClick={() => onLabel({ verdict: 'issues', issue_types: picked })}>Save what you saw</Button>
        <Button size="sm" variant="outline" onClick={() => onLabel({ verdict: 'none', issue_types: [] })}>Nothing went wrong</Button>
      </div>
    </div>
  )
}
