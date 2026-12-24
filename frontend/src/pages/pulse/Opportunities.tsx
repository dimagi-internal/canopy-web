import { useEffect, useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button, buttonVariants } from 'canopy-ui/ui'

import { askFix, setOutputStatus, type BrainOutput } from '@/api/brain'
import { getPulseOpportunities, type PulseOpportunityOut } from '@/api/pulse'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'

// WORTH DOING NEXT: the open findings the person may decide, best first (`apps/pulse/opportunities.py`), a few at a
// time. Each card is the whole decision: what is wrong, the fix, and a button that starts it or closes it. Everything
// else about a finding is on its own page, one link away.

/** The section's id, for the overview's link to it. */
export const NEXT = 'worth-doing-next'
const MORE = 20
const text = (o: BrainOutput, key: string): string => {
  const v = (o.body as Record<string, unknown> | undefined)?.[key]
  return typeof v === 'string' ? v.trim() : ''
}

export function Opportunities({ ws, repo, onRepo, onAny }: {
  ws: string; repo: string | null; onRepo: (repo: string | null) => void
  /** Told whether there is anything here, so the page can point at it. */
  onAny?: (any: boolean) => void
}): JSX.Element | null {
  const [all, setAll] = useState(false)
  const { data, error, setData } = useLoad(
    () => getPulseOpportunities(ws, { repo, limit: all ? MORE : undefined }), [ws, repo, all], { keepData: true })
  const any = !!data && (data.open > 0 || data.opportunities.length > 0)
  useEffect(() => onAny?.(any), [any, onAny])
  if (error && !data) {
    return <p className="text-[13px] text-destructive" role="alert">What is worth doing next did not load: {error.message}</p>
  }
  if (!data || !any) return null
  const here = repo === null ? data.open : data.places.find((p) => p.repo === repo)?.open ?? 0
  const change = (o: BrainOutput) => setData((d) => d && {
    ...d, opportunities: d.opportunities.map((x) => (x.finding.id === o.id ? { ...x, finding: o } : x)) })
  const asks = data.opportunities.some((o) => o.finding.may_request_fix && o.finding.fixer)
  return (
    <section aria-label="Worth doing next" id={NEXT} className="space-y-3" data-testid="pulse-opportunities">
      <header className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h2 className="text-[14px] font-semibold text-foreground">Worth doing next</h2>
          <p className="text-[12px] text-muted-foreground">
            The best of {data.open} problem{data.open === 1 ? '' : 's'} Learning found that you can decide.
            {asks && ' Asking for a fix starts a conversation with that agent, which opens a pull request for it.'}
          </p>
        </div>
        {data.places.length > 1 && (
          <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
            Fix belongs in
            <select value={repo === null ? '*' : repo} onChange={(e) => onRepo(e.target.value === '*' ? null : e.target.value)}
                    className="max-w-56">
              <option value="*">Anywhere ({data.open})</option>
              {data.places.map((p) => <option key={p.repo} value={p.repo}>{p.repo || 'Not named'} ({p.open})</option>)}
            </select>
          </label>
        )}
      </header>
      {error && <p className="text-[12px] text-destructive" role="alert">{error.message}</p>}
      {data.opportunities.length === 0 && <p className="text-[13px] text-muted-foreground">Nothing is waiting there.</p>}
      <ul className="grid gap-3 lg:grid-cols-2">
        {data.opportunities.map((o) => <Card key={o.finding.id} ws={ws} o={o} onChange={change} />)}
      </ul>
      <p className="flex flex-wrap gap-4 text-[13px]">
        {!all && here > data.opportunities.length && (
          <Button variant="link" size="inline" onClick={() => setAll(true)}>Show more</Button>
        )}
        <Link className={buttonVariants({ variant: 'link', size: 'inline' })} to={scopedPath(ws, '/brain?tab=findings')}>All findings</Link>
      </p>
    </section>
  )
}

function Card({ ws, o, onChange }: {
  ws: string; o: PulseOpportunityOut; onChange: (o: BrainOutput) => void
}): JSX.Element {
  const f = o.finding as BrainOutput
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const run = async (work: () => Promise<BrainOutput>) => {
    setBusy(true)
    setError('')
    try {
      onChange(await work())
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not do that')
    } finally {
      setBusy(false)
    }
  }
  const status = f.status || 'open'
  const [why, fix, fixer] = [text(f, 'what_happened'), text(f, 'suggested_fix'), f.fixer?.name ?? 'Its agent']
  return (
    <li className="flex flex-col gap-2 rounded-lg border border-border bg-card p-4 text-[13px]" aria-label={f.title}>
      <h3 className="font-medium text-foreground">{f.title}</h3>
      {o.because && <p className="text-[12px] text-warning">{o.because}</p>}
      {why && <Clamped label="Why" words={why} />}
      {fix && <Clamped label="Fix" words={fix} />}
      <div className="mt-auto flex flex-wrap items-center gap-2 pt-1">
        {status === 'open' ? <>
          {f.needs === 'answer' ? (
            <Link className={buttonVariants({ size: 'sm' })} to={scopedPath(ws, `/brain?tab=findings&finding=${f.id}`)}>Answer its question</Link>
          ) : f.may_request_fix && f.fixer && (
            <Button size="sm" disabled={busy} onClick={() => void run(async () => (await askFix(ws, f.id)).output as BrainOutput)}>
              Ask {fixer} to fix this
            </Button>
          )}
          {f.may_set_status && (
            <Button size="sm" variant="outline" disabled={busy} onClick={() => void run(() => setOutputStatus(ws, f.id, 'dismissed'))}>
              Not worth fixing
            </Button>
          )}
        </> : status === 'accepted' ? (
          <p className="text-foreground" role="status">
            {f.fix_agent?.name ?? 'Someone'} is fixing this{f.fix_session ? <>: <Link className={buttonVariants({ variant: 'link', size: 'inline' })} to={f.fix_session}>the conversation</Link></> : null}.
          </p>
        ) : (
          <p className="text-muted-foreground" role="status">
            {status === 'dismissed' ? 'Dismissed.' : 'Done.'}{' '}
            <Button variant="link" size="inline" disabled={busy}
                    onClick={() => void run(() => setOutputStatus(ws, f.id, 'open'))}>Undo</Button>
          </p>
        )}
        <Link className="ml-auto text-[12px] underline" to={scopedPath(ws, `/brain?tab=findings&finding=${f.id}`)}>Details</Link>
      </div>
      {error && <p className="text-[12px] text-destructive" role="alert">{error}</p>}
    </li>
  )
}

/** Two lines of it, and the rest on a tap. */
function Clamped({ label, words }: { label: string; words: string }): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}
            className={`text-left text-foreground-secondary ${open ? '' : 'line-clamp-2'}`}>
      <span className="font-medium text-foreground">{label}: </span>{words}
    </button>
  )
}
