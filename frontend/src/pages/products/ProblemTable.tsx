import { Fragment, useState, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import { decideProblem, type ProblemStatus, type ProductProblemOut, type ProductProblemsOut } from '@/api/products'
import { Ago } from '@/components/Ago'
import { PhoneLine, Td, Th, Tr } from '@/components/DataTable'
import { EMPTY_VALUE } from '@/components/EmptyState'
import { scopedPath } from '@/lib/scopedLinks'
import { Sparkline } from '@/pages/pulse/PulseLens'
import { fullName, problemName, problemPlace, TREND_DAYS, trend } from './problem'
import { shortRelease } from './reporting'

// A product's problems of one status, a row each: what it is, who has it, how often, and what a manager may decide.

const WHY: Record<ProductProblemOut['why'], string> = {
  new: '', returned: 'Came back after it was fixed', jumped: 'Ignored, but now far more than usual',
}

export interface Decision {
  status: ProblemStatus
  /** The fix is not live yet: only count the problem until the product runs a new release. */
  nextRelease?: boolean
}

interface Decidable {
  page: ProductProblemsOut
  /** The problems already decided whose list has not been read again yet: their buttons stay shut. */
  leaving: readonly number[]
  onDecided: (problem: ProductProblemOut, decision: Decision) => void
}

/** On a phone a row is a card: these cells stack, and the columns in between are its phone line. */
const STACKED = 'max-sm:block'

export function ProblemTable({ problems, status, ...rest }: Decidable & {
  problems: readonly ProductProblemOut[]; status: ProblemStatus
}): JSX.Element {
  const { page } = rest
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full text-[12px] max-sm:table-fixed sm:min-w-[820px]" aria-label={`Problems of ${page.name}, ${status}`}>
          <thead className="text-left text-muted-foreground">
            <tr>
              <Th density="cozy-gap">Problem</Th>
              <Th density="cozy-gap" hideBelow="sm">{status === 'open' ? 'Who has it' : 'Decided'}</Th>
              <Th density="cozy-gap" hideBelow="sm" align="right">Times in all</Th>
              <Th density="cozy-gap" hideBelow="sm">{TREND_DAYS} days to yesterday</Th>
              <Th density="cozy-gap" hideBelow="sm">Last seen</Th>
              {page.may_manage && <Th density="cozy-gap" hideBelow="sm"><span className="sr-only">Decide</span></Th>}
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {problems.map((p) => <ProblemRow key={p.id} p={p} {...rest} />)}
          </tbody>
        </table>
      </div>
      <Notes page={page} listed={problems.length} status={status} />
    </div>
  )
}

/** What the table cannot say in its cells: what was left out, what a gap means, how two of its buttons differ. */
function Notes({ page, listed, status }: {
  page: ProductProblemsOut; listed: number; status: ProblemStatus
}): JSX.Element {
  const hasGap = trend({}, page.quiet_days, new Date()).includes(null)
  return (
    <div className="space-y-1 text-[12px] text-muted-foreground">
      {listed < page[status] && (
        <p>Showing the latest {listed.toLocaleString()} of {page[status].toLocaleString()}.</p>
      )}
      {hasGap && <p className="max-sm:hidden">A gap in a line is a day the product stopped reporting for a while.</p>}
      {status === 'open' && page.may_manage && page.release && (
        <p>
          A problem marked “Fixed” opens again the next time it happens. One marked “Fixed, not live yet” is only counted
          until the product runs a new release.
        </p>
      )}
    </div>
  )
}

function ProblemRow({ p, page, leaving, onDecided }: Decidable & { p: ProductProblemOut }): JSX.Element {
  const [open, setOpen] = useState(false)
  const name = problemName(p)
  const isError = p.kind === 'error'
  const details = `problem-details-${p.id}`
  return (
    <Fragment>
      <Tr top data-testid={`problem-${p.id}`}>
        <Td density="cozy-gap" tone="foreground" className={STACKED}>
          <button type="button" data-problem-toggle className="flex items-baseline gap-1 text-left font-medium hover:underline"
                  aria-expanded={open} aria-controls={open ? details : undefined} onClick={() => setOpen(!open)}>
            <span aria-hidden className="w-2 shrink-0 text-[12px] text-muted-foreground">{open ? '▾' : '▸'}</span>
            {name}
          </button>
          <div className="ml-3 break-words text-[11px] text-muted-foreground">{problemPlace(p)}</div>
          {p.status === 'open' && WHY[p.why] && <div className="ml-3 text-[11px] text-warning">{WHY[p.why]}</div>}
          <PhoneLine className="ml-3">
            <Holder page={page} p={p} />
            {isError && <span>{p.count.toLocaleString()} in all</span>}
            <span>Seen <Ago at={p.last_seen_at} /></span>
          </PhoneLine>
        </Td>
        <Td density="cozy-gap" hideBelow="sm"><Holder page={page} p={p} /></Td>
        <Td density="cozy-gap" hideBelow="sm" numeric align="right">{isError ? p.count.toLocaleString() : EMPTY_VALUE}</Td>
        <Td density="cozy-gap" hideBelow="sm">
          {isError ? <Sparkline values={trend(p.days, page.quiet_days, new Date())} label={name} unit="days" /> : EMPTY_VALUE}
        </Td>
        <Td density="cozy-gap" hideBelow="sm" nowrap><Ago at={p.last_seen_at} /></Td>
        {page.may_manage && (
          <Td density="cozy" className={STACKED}>
            <Decide p={p} product={page.product} leaving={leaving.includes(p.id)}
                    mayWait={isError && page.release !== ''} onDecided={(decision) => onDecided(p, decision)} />
          </Td>
        )}
      </Tr>
      {open && (
        <tr>
          <Td density="none" id={details} colSpan={6} className={`pb-3 ${STACKED}`}>
            <Details p={p} workspace={page.workspace} manage={page.may_manage} />
          </Td>
        </tr>
      )}
    </Fragment>
  )
}

interface Choice { label: string; decision: Decision }
const FIXED: Choice = { label: 'Fixed', decision: { status: 'fixed' } }
const FIXED_NEXT: Choice = { label: 'Fixed, not live yet', decision: { status: 'fixed', nextRelease: true } }
const IGNORE: Choice = { label: 'Ignore', decision: { status: 'ignored' } }
const REOPEN: Choice = { label: 'Reopen', decision: { status: 'open' } }

/** `mayWait`: a fix can wait for a release, because the product says which release it runs. */
function choicesFor(status: ProblemStatus, mayWait: boolean): Choice[] {
  if (status !== 'open') return [REOPEN]
  return mayWait ? [FIXED, FIXED_NEXT, IGNORE] : [FIXED, IGNORE]
}

function Decide({ p, product, leaving, mayWait, onDecided }: {
  p: ProductProblemOut; product: string; leaving: boolean; mayWait: boolean
  onDecided: (decision: Decision) => void
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const decide = async (decision: Decision) => {
    setBusy(true); setErr('')
    try {
      await decideProblem(product, p.id, decision.status, decision.nextRelease)
      onDecided(decision)
    } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  return (
    <div className="ml-3 flex flex-wrap gap-1 sm:justify-end">
      {choicesFor(p.status, mayWait).map(({ label, decision }, i) => (
        <Button key={label} size="xs" variant={i === 0 ? 'outline' : 'ghost'} disabled={busy || leaving}
                aria-label={`${label}: ${fullName(p)}`} onClick={() => void decide(decision)}>{label}</Button>
      ))}
      {err && <p role="alert" className="w-full text-[11px] sm:text-right text-destructive">{err}</p>}
    </div>
  )
}

/** Who has an open problem, or who decided a closed one. */
function Holder({ page, p }: { page: ProductProblemsOut; p: ProductProblemOut }): JSX.Element {
  if (p.status !== 'open') {
    return (
      <span>
        {p.decided_by || 'Canopy'}, <Ago at={p.decided_at} />
        {p.waits_for_release && <Under>Waiting for a new release</Under>}
      </span>
    )
  }
  if (!p.held_by) {
    return <span>Nobody yet{page.responder && <Under>Waiting for {page.responder.name} to start</Under>}</span>
  }
  const waiting = p.investigation_status === 'held' || p.investigation_status === 'debugger_failed'
  return (
    <span>
      {p.held_by}
      {p.with_person && p.asked_for && <Under>{p.asked_for}</Under>}
      {waiting && <Under>Waiting to start</Under>}
    </span>
  )
}

function Under({ children }: { children: ReactNode }): JSX.Element {
  return <span className="block text-[11px] text-muted-foreground">{children}</span>
}

function Details({ p, workspace, manage }: { p: ProductProblemOut; workspace: string; manage: boolean }): JSX.Element {
  return (
    <div className="space-y-2 rounded-md border border-border bg-card p-3 text-[12px] text-muted-foreground"
         data-testid={`problem-details-${p.id}`}>
      {p.type && <p className="break-all text-foreground">{p.type}</p>}
      <p>
        First seen <Ago at={p.first_seen_at} />{p.first_release && ` in ${shortRelease(p.first_release)}`}.
        {p.last_release && ` Latest release ${shortRelease(p.last_release)}.`}
        {p.request_id && ` Request id of the latest: ${p.request_id}.`}
        {p.returns > 0 && ` Came back ${p.returns === 1 ? 'once' : `${p.returns} times`}.`}
      </p>
      {p.frames.length > 0 && (
        <>
          <p>Where the latest one happened, innermost last. Canopy is never told what an error said.</p>
          <ol className="overflow-x-auto font-mono text-[11px] text-foreground">
            {p.frames.map((f, i) => <li key={i} className="whitespace-nowrap">{f.file}:{f.line} {f.function}</li>)}
          </ol>
        </>
      )}
      {p.decided_note && <p className="whitespace-pre-wrap">Notes: {p.decided_note}</p>}
      {manage && p.investigation && (
        <Link to={scopedPath(workspace, `/investigations/${p.investigation}`)} className="text-primary hover:underline">
          The investigation</Link>
      )}
    </div>
  )
}
