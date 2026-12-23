import { Fragment, useState, type JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'

import { listAgents } from '@/api/agents'
import {
  decideProblem, getProductProblems, setProductAgent,
  type ProblemStatus, type ProductProblemOut, type ProductProblemsOut,
} from '@/api/products'
import { Td, Th } from '@/components/DataTable'
import { EmptyState, EMPTY_VALUE } from '@/components/EmptyState'
import { PageHeader } from '@/components/PageHeader'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'
import { ProductConnection } from '@/pages/pulse/ProductConnection'
import { Sparkline } from '@/pages/pulse/PulseLens'

// ONE PRODUCT'S PROBLEMS: the kinds of error it reports, one row each however often they happen, who has each, and
// whether canopy hears from the product at all. Never what an error said: canopy is not told.
// `docs/architecture/product-problems.md`.

const TREND_DAYS = 14
const TABS: { status: ProblemStatus; label: string }[] = [
  { status: 'open', label: 'Open' }, { status: 'fixed', label: 'Fixed' }, { status: 'ignored', label: 'Ignored' },
]
const WHY: Record<ProductProblemOut['why'], string> = {
  new: '', returned: 'Came back after it was fixed', jumped: 'Ignored, but now far more than usual',
}

const PART: Record<'web' | 'worker', string> = { web: 'website', worker: 'background worker' }

/** The parts that stopped while the rest of the product still reports. */
function stoppedParts(d: ProductProblemsOut): ProductProblemsOut['parts'][number][] {
  return d.state === 'reporting' ? Array.from(d.parts).filter((p) => p.state === 'stopped') : []
}

const when = (at?: string | null): string => (at ? new Date(at).toLocaleString() : EMPTY_VALUE)

/** How often it happened on each of the last `n` days (UTC), oldest first. */
export function trend(days: Readonly<Record<string, number>>, now: Date, n = TREND_DAYS): number[] {
  return Array.from({ length: n }, (_, i) => {
    const day = new Date(now.getTime() - (n - 1 - i) * 86_400_000).toISOString().slice(0, 10)
    return days[day] ?? 0
  })
}

/** `anthropic.AuthenticationError` → `AuthenticationError`; the module stays in the details. */
export function shortType(type: string): string {
  return type.split('.').pop() ?? type
}

export function ProductPage(): JSX.Element | null {
  const { workspace, slug } = useParams()
  return workspace && slug ? <ProblemsOf key={slug} slug={slug} /> : null
}

function ProblemsOf({ slug }: { slug: string }): JSX.Element {
  const [tab, setTab] = useState<ProblemStatus>('open')
  const { data, error, reload } = useLoad(() => getProductProblems(slug, tab), [slug, tab], { keepData: true })
  if (!data) {
    return error ? <p className="text-[13px] text-destructive">{error.message}</p>
      : <p className="text-[13px] text-muted-foreground">Loading…</p>
  }
  const problems = Array.from(data.problems)
  return (
    <div className="space-y-5" data-testid="product-page">
      <PageHeader title={data.name} subtitle="What is going wrong in this product, and who has it."
                  status={<Reporting d={data} />} />
      <StateLine d={data} />
      <Responsible d={data} onChanged={reload} />
      <section aria-label="Problems" className="space-y-3">
        <div role="tablist" aria-label="Which problems" className="flex gap-1">
          {TABS.map((t) => (
            <Button key={t.status} role="tab" size="sm" variant={tab === t.status ? 'secondary' : 'ghost'}
                    aria-selected={tab === t.status} onClick={() => setTab(t.status)}>
              {t.label} {data[t.status]}
            </Button>
          ))}
        </div>
        {error && <p role="alert" className="text-[13px] text-destructive">{error.message}</p>}
        {problems.length > 0 ? <ProblemTable d={data} problems={problems} tab={tab} onChanged={reload} />
          : <Nothing d={data} tab={tab} />}
      </section>
      <ConnectSteps d={data} />
    </div>
  )
}

function Reporting({ d }: { d: ProductProblemsOut }): JSX.Element {
  const [gone] = stoppedParts(d)
  if (gone) return <StatusBadge tone="destructive">{`The ${PART[gone.source]} stopped reporting`}</StatusBadge>
  if (d.state === 'reporting') return <StatusBadge tone="success">Reporting</StatusBadge>
  if (d.state === 'stopped') return <StatusBadge tone="destructive">Stopped reporting</StatusBadge>
  return <StatusBadge tone="neutral">Not connected</StatusBadge>
}

function StateLine({ d }: { d: ProductProblemsOut }): JSX.Element {
  const test = d.last_test_at ? ` A test error arrived ${when(d.last_test_at)}.` : ''
  return (
    <p className="text-[13px] text-muted-foreground" data-testid="product-state">
      {d.state === 'never' && `This product has never reported its errors, so an empty list says nothing about it.${test}`}
      {d.state === 'stopped' && `Canopy has heard nothing since ${when(d.last_report_at)}. What is listed may be out of date.`}
      {d.state === 'reporting' && `Last report ${when(d.last_report_at)}${d.release ? `, from release ${d.release.slice(0, 12)}` : ''}.`}
      {stoppedParts(d).map((p) => ` Canopy has heard nothing from the ${PART[p.source]} since ${when(p.last_report_at)}.`)}
    </p>
  )
}

function Nothing({ d, tab }: { d: ProductProblemsOut; tab: ProblemStatus }): JSX.Element {
  if (tab !== 'open') return <EmptyState title={tab === 'fixed' ? 'Nothing has been fixed yet.' : 'Nothing is ignored.'} />
  const [gone] = stoppedParts(d)
  if (gone) return <EmptyState title={`Nothing listed, but the ${PART[gone.source]} has stopped reporting.`} />
  if (d.state === 'reporting') return <EmptyState title="No open problems." />
  return (
    <EmptyState title={d.state === 'never' ? 'Not connected yet.' : 'Nothing listed, but the product has stopped reporting.'}>
      {d.state === 'never' && !d.built_in ? 'Follow the steps below, and its errors appear here.' : null}
    </EmptyState>
  )
}

function ProblemTable({ d, problems, tab, onChanged }: {
  d: ProductProblemsOut; problems: ProductProblemOut[]; tab: ProblemStatus; onChanged: () => void
}): JSX.Element {
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[820px] text-[12px]">
        <thead className="text-left text-muted-foreground">
          <tr>
            <Th density="cozy-gap">Problem</Th><Th density="cozy-gap">{tab === 'open' ? 'Who has it' : 'Decided'}</Th>
            <Th density="cozy-gap" align="right">Times</Th><Th density="cozy-gap">Last {TREND_DAYS} days</Th>
            <Th density="cozy-gap">Last seen</Th><Th density="cozy-gap"><span className="sr-only">Actions</span></Th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {problems.map((p) => <ProblemRow key={p.id} d={d} p={p} onChanged={onChanged} />)}
        </tbody>
      </table>
    </div>
  )
}

function ProblemRow({ d, p, onChanged }: { d: ProductProblemsOut; p: ProductProblemOut; onChanged: () => void }): JSX.Element {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const decide = async (status: ProblemStatus, nextRelease = false) => {
    setBusy(true); setErr('')
    try { await decideProblem(d.product, p.id, status, nextRelease); onChanged() }
    catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const silence = p.kind === 'silence'
  const part = p.source ? PART[p.source] : ''
  const name = !silence ? shortType(p.type) : part ? `The ${part} stopped reporting` : 'Stopped reporting'
  return (
    <Fragment>
      <tr data-testid={`problem-${p.id}`}>
        <Td density="cozy-gap" tone="foreground">
          <button type="button" className="text-left font-medium hover:underline" aria-expanded={open}
                  onClick={() => setOpen(!open)}>{name}</button>
          <div className="break-all text-[11px] text-muted-foreground">
            {silence ? 'No report has arrived for half an hour or more' : `${p.file}, ${p.function}`}{p.area ? ` · ${p.area}` : ''}{!silence && part ? ` · ${part}` : ''}
          </div>
          {p.status === 'open' && WHY[p.why] && <div className="text-[11px] text-warning">{WHY[p.why]}</div>}
          {err && <div role="alert" className="text-[11px] text-destructive">{err}</div>}
        </Td>
        <Td density="cozy-gap"><Holder d={d} p={p} /></Td>
        <Td density="cozy-gap" numeric align="right">{silence ? EMPTY_VALUE : p.count.toLocaleString()}</Td>
        <Td density="cozy-gap">
          {silence ? EMPTY_VALUE : <Sparkline values={trend(p.days, new Date())} label={name} unit="days" />}
        </Td>
        <Td density="cozy-gap">{when(p.last_seen_at)}</Td>
        <Td density="cozy-gap">
          {d.may_manage && (
            <div className="flex flex-wrap justify-end gap-1">
              {p.status === 'open' ? (<>
                <Button size="xs" variant="outline" disabled={busy} onClick={() => void decide('fixed')}>Fixed</Button>
                {!silence && d.release && (
                  <Button size="xs" variant="ghost" disabled={busy} title="Only count it until the product runs a new release"
                          onClick={() => void decide('fixed', true)}>Fixed in next release</Button>
                )}
                <Button size="xs" variant="ghost" disabled={busy} onClick={() => void decide('ignored')}>Ignore</Button>
              </>) : (
                <Button size="xs" variant="outline" disabled={busy} onClick={() => void decide('open')}>Reopen</Button>
              )}
            </div>
          )}
        </Td>
      </tr>
      {open && <tr><td colSpan={6} className="pb-3"><Details p={p} workspace={d.workspace} manage={d.may_manage} /></td></tr>}
    </Fragment>
  )
}

function Holder({ d, p }: { d: ProductProblemsOut; p: ProductProblemOut }): JSX.Element {
  if (p.status !== 'open') {
    return (
      <span>{p.decided_by || 'Canopy'}, {when(p.decided_at)}
        {p.waits_for_release && <span className="block text-[11px]">Waiting for a new release</span>}</span>
    )
  }
  const waiting = p.investigation_status === 'held' || p.investigation_status === 'debugger_failed'
  return (
    <span>
      {p.held_by || (d.responder ? d.responder.name : 'Nobody')}
      {p.with_person && p.asked_for && <span className="block text-[11px]">{p.asked_for}</span>}
      {waiting && p.held_by && <span className="block text-[11px]">Waiting to start</span>}
    </span>
  )
}

function Details({ p, workspace, manage }: { p: ProductProblemOut; workspace: string; manage: boolean }): JSX.Element {
  const frames = Array.from(p.frames)
  return (
    <div className="space-y-2 rounded-md border border-border bg-card p-3 text-[12px] text-muted-foreground"
         data-testid={`problem-details-${p.id}`}>
      {p.type && <p className="break-all text-foreground">{p.type}</p>}
      <p>
        First seen {when(p.first_seen_at)}{p.first_release ? ` in ${p.first_release.slice(0, 12)}` : ''}.
        {p.last_release ? ` Latest release ${p.last_release.slice(0, 12)}.` : ''}
        {p.request_id ? ` Request id of the latest: ${p.request_id}.` : ''}
        {p.returns > 0 ? ` Came back ${p.returns === 1 ? 'once' : `${p.returns} times`}.` : ''}
      </p>
      {frames.length > 0 && (<>
        <p>Where the latest one happened, innermost last. Canopy is never told what an error said.</p>
        <ol className="overflow-x-auto font-mono text-[11px] text-foreground">
          {frames.map((f, i) => <li key={i} className="whitespace-nowrap">{f.file}:{f.line} {f.function}</li>)}
        </ol>
      </>)}
      {p.decided_note && <p className="whitespace-pre-wrap">Notes: {p.decided_note}</p>}
      {manage && p.investigation && (
        <Link to={scopedPath(workspace, `/investigations/${p.investigation}`)} className="text-primary hover:underline">
          The investigation</Link>
      )}
    </div>
  )
}

function Responsible({ d, onChanged }: { d: ProductProblemsOut; onChanged: () => void }): JSX.Element {
  const [editing, setEditing] = useState(false)
  return (
    <div className="flex flex-wrap items-center gap-2 text-[13px]" data-testid="product-responsible">
      <span className="text-muted-foreground">Responsible agent</span>
      {editing ? <ChooseAgent d={d} onDone={() => { setEditing(false); onChanged() }} /> : (<>
        <span className={d.responder ? 'text-foreground' : 'text-warning'}>
          {d.responder ? d.responder.name : 'None: new problems wait here'}</span>
        {d.may_manage && <Button size="xs" variant="ghost" onClick={() => setEditing(true)}>Change</Button>}
      </>)}
    </div>
  )
}

function ChooseAgent({ d, onDone }: { d: ProductProblemsOut; onDone: () => void }): JSX.Element {
  const [err, setErr] = useState('')
  const { data, error } = useLoad(() => listAgents({ limit: 200 }), [])
  const choose = async (slug: string) => {
    setErr('')
    try { await setProductAgent(d.product, slug); onDone() } catch (e) { setErr((e as Error).message) }
  }
  if (!data) return <span className="text-muted-foreground">{error ? error.message : 'Loading…'}</span>
  return (<>
    <select aria-label="Responsible agent" value={d.responder_chosen ? d.responder?.slug : ''}
            className="h-7 rounded-md border border-border bg-background px-2 text-foreground"
            onChange={(e) => void choose(e.target.value)}>
      <option value="">Canopy’s default</option>
      {data.items.map((a) => <option key={a.slug} value={a.slug}>{a.name || a.slug}</option>)}
    </select>
    {err && <span role="alert" className="text-destructive">{err}</span>}
  </>)
}

const INSTALL = (slug: string): string => `# in your AppConfig.ready()
from canopy_sdk.django import errors
errors.install("${slug}", release=settings.APP_RELEASE)`

function ConnectSteps({ d }: { d: ProductProblemsOut }): JSX.Element | null {
  if (!d.may_manage || d.built_in) return null
  return (
    <details open={d.state === 'never'} className="rounded-lg border border-border bg-card p-4 text-[13px]"
             data-testid="product-connect">
      <summary className="cursor-pointer font-semibold text-foreground">Connect this product</summary>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-muted-foreground">
        <li>Choose how it proves who it is: its host site, or a product key.
          <ProductConnection product={d.product} workspace={d.workspace} /></li>
        <li>Install <code>dimagi-canopy</code> 0.47 or newer and start it with the product. It covers web requests and
          background jobs, and errors your code catches and logs.
          <pre className="mt-1 overflow-x-auto rounded-md bg-muted p-2 text-[12px] text-foreground">{INSTALL(d.product)}</pre></li>
        <li>Send a test error: <code>python manage.py canopy_test_error</code>. This page then says when it arrived. It does
          not count as a problem.{d.last_test_at ? ` Last one: ${when(d.last_test_at)}.` : ''}</li>
      </ol>
      <p className="mt-3 text-[12px] text-muted-foreground">
        It sends the kind of each error, where in the code it happened, how often, the release, a request id and
        whether the website or the background worker had it. Never the message, the data, or who was using it.</p>
    </details>
  )
}
