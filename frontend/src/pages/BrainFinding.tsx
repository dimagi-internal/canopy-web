import { Fragment, useEffect, useRef, useState, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'
import type { StatusTone } from 'canopy-ui/lib'

import {
  askFix, getFixPlan, sayOutputUseful, setOutputStatus, type BrainFixPlan, type BrainOutput, type BrainOutputStatus,
} from '@/api/brain'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { Ago } from '@/components/Ago'
import { relativeAge } from '@/lib/relativeAge'
import { sessionHref } from './brain/parts'
import { LineageStrip, Sightings } from './BrainFindingViz'

// ONE FINDING, in the list of them (`BrainFindings.tsx`): its row, and what opening it shows: the question it
// asks if it asks one, what is wrong, the fix, how to tell it is fixed and the quoted evidence, beside what to do with it.
// A question is answered yes, which starts an agent with that answer, or no, which closes it. Anything else is handed to
// an agent, the learner's operator or another of yours, to fix or to check whether it is already fixed (`brain.fixes`:
// every button says exactly what it starts and the message it sends), or closed by hand. An update is only read. Which of
// these it is comes from the server (`needs`, `apps/brain/needs.py`), never worked out here.

/** "over_claim" → "Over claim": a key or enum value in plain words. */
export function plain(key: string): string {
  const s = key.replace(/[_-]+/g, ' ').trim()
  return s ? s[0].toUpperCase() + s.slice(1) : s
}

export const str = (v: unknown): string => (typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : '')

const IMPACT_DOT: Record<string, string> = { high: 'bg-destructive', medium: 'bg-warning', low: 'bg-muted-foreground' }
/** How a closed one ended. */
const STATUS_WORD: Record<string, string> = { done: 'Done', dismissed: 'Dismissed' }
const STATUS_TONE: Record<string, StatusTone> = { done: 'success', dismissed: 'neutral' }
/** What has happened since one was done (the server's `after`): a fix that went out is not yet a problem that stopped. */
const AFTER: Record<string, { word: string; tone: StatusTone; says: string }> = {
  watching: { word: 'Fixed, watching', tone: 'info', says: 'Done less than two weeks ago: too soon to say it held.' },
  quiet: { word: 'Not seen since', tone: 'success', says: 'Learning has not seen it again since it was done.' },
  came_back: { word: 'Came back', tone: 'warning', says: 'Learning saw it again after it was done: the fix did not hold.' },
}
/** How many quotes show before "Show N more". */
const QUOTES_SHOWN = 2
/** The body fields drawn on purpose; every other one is under "More about this finding". */
const KNOWN = new Set(['severity', 'type', 'signal', 'fix_belongs', 'what_happened', 'suggested_fix', 'evidence', 'proof',
  'not_checked', 'success_measure', 'merged_from', 'summary', 'first_step', 'worth_knowing'])

export const statusOf = (o: BrainOutput) => o.status || 'open'
const fixBelongs = (o: BrainOutput): Record<string, unknown> => {
  const fb = o.body?.fix_belongs
  return fb && typeof fb === 'object' && !Array.isArray(fb) ? (fb as Record<string, unknown>) : {}
}
export const repoOf = (o: BrainOutput) => str(fixBelongs(o).repo)
export const whereOf = (o: BrainOutput) => {
  const fb = fixBelongs(o)
  return [str(fb.repo), str(fb.agent), str(fb.skill)].filter((v, i, all) => v && !all.slice(0, i).includes(v)).join(' · ')
}
type Judgment = {
  confidence?: number; basis?: string; stakes?: string; route?: string; question?: string; link?: string
  prediction?: { claim?: string; check_by?: string } | null
  scored?: { claim?: string; held?: boolean; why?: string }[]
}
const judgmentOf = (o: BrainOutput) => (o.judgment ?? {}) as Judgment
/** The yes-or-no question an open finding puts to a person. */
const questionOf = (o: BrainOutput) => (o.needs === 'answer' ? str(judgmentOf(o).question) : '')
/** How sure learning is, 0 to 1; null when nobody rated it. */
export const surenessOf = (o: BrainOutput): number | null => {
  const c = judgmentOf(o).confidence
  return typeof c === 'number' ? c : null
}
const percent = (c: number) => `${Math.round(c * 100)}%`
/** When a run last read of it, which may be a day or more after it happened. */
const lastRead = (o: BrainOutput) => o.last_seen_at || o.created_at
/** When it last happened: the time of what its evidence quotes, or when it was read if it quotes nothing. */
export const lastHappened = (o: BrainOutput) => o.happened_at || lastRead(o)
const age = (at: string) => relativeAge(at, undefined, { seconds: false })

// A faded finding is open or accepted but no run re-saw it within its target's fade window (the server's `faded`); it
// waits with the unsure ones, and Keep holds it open.
export const isFaded = (o: BrainOutput) => Boolean(o.faded)
type Session = NonNullable<BrainOutput['sessions']>[number]

/** The kinds whose own name is longer than a row's first column. */
const KIND_WORD: Record<string, string> = { update_draft: 'update', contributor_page: 'page' }

/** The columns of the list, shared by its header and its rows. A phone has none: the same facts are one line there. */
const COLUMN = { choose: 'w-10 shrink-0', impact: 'w-20 shrink-0', sure: 'w-24 shrink-0', when: 'w-28 shrink-0' }

/** What a row of this list says beside the finding: when it `happened` (or, once closed, when it was `closed`), and,
 *  unless it is something only to read, its impact and how sure learning is. */
export type Facts = { rated: boolean; when: 'happened' | 'closed' }

export function FindingsHead({ facts, choosing }: { facts: Facts; choosing: boolean }): JSX.Element {
  return (
    <div aria-hidden="true" className="hidden border-b border-border text-xs font-medium text-muted-foreground sm:flex">
      {choosing && <span className={COLUMN.choose} />}
      <span className="flex flex-1 gap-4 px-4 py-2">
        <span className="flex-1">Finding</span>
        {facts.rated && <span className={COLUMN.impact}>Impact</span>}
        {facts.rated && <span className={COLUMN.sure}>How sure</span>}
        <span className={COLUMN.when}>{facts.when === 'closed' ? 'Closed' : 'Last happened'}</span>
      </span>
    </div>
  )
}

/** The date a row shows. One whose evidence has no time says it is the reading that was then, not the event. */
function When({ o, facts }: { o: BrainOutput; facts: Facts }): JSX.Element {
  if (facts.when === 'closed') return <Ago at={o.status_at ?? o.created_at} />
  if (o.happened_at) return <Ago at={o.happened_at} />
  return <span title="When learning last read it. What it quotes has no time of its own.">read <Ago at={lastRead(o)} /></span>
}

export function FindingRow({ ws, o, open, facts, choosing, onToggle, onChange, onError, pick }: {
  ws: string; o: BrainOutput; open: boolean; facts: Facts
  /** Whether the list has a column of boxes to choose rows with. */
  choosing: boolean
  onToggle: () => void; onChange: (o: BrainOutput) => void; onError: (e: string) => void
  /** Whether this one is chosen to be handed over with others, where it can be. */
  pick?: { on: boolean; set: (on: boolean) => void }
}): JSX.Element {
  const status = statusOf(o)
  const title = o.title || plain(o.kind)
  const question = questionOf(o)
  const sessions = o.sessions_seen ?? 0
  const people = o.people_seen ?? 0
  const meta = [
    o.kind === 'finding' ? '' : plain(KIND_WORD[o.kind] ?? o.kind),
    o.about,
    repoOf(o),
    sessions > 0 ? `${sessions} session${sessions === 1 ? '' : 's'}` : '',
    people > 0 ? `${people} ${people === 1 ? 'person' : 'people'}` : '',
  ].filter(Boolean).join(' · ')
  const detailId = `finding-${o.id}`
  const impact = o.impact ?? ''
  const after = AFTER[o.after ?? '']
  const c = surenessOf(o)
  const dot = <span aria-hidden className={`size-2 shrink-0 rounded-full ${IMPACT_DOT[impact] ?? 'bg-muted-foreground'}`} />
  return (
    <li aria-label={title} data-finding={o.id} className="text-[13px]">
      <div className="flex items-start">
        {choosing && (pick ? (
          <label className={`${COLUMN.choose} flex min-h-11 items-start pl-4 pt-[0.95rem]`}>
            <input type="checkbox" checked={pick.on} onChange={(e) => pick.set(e.target.checked)} aria-label={`Choose: ${title}`} />
          </label>
        ) : <span className={COLUMN.choose} />)}
        <button type="button" aria-expanded={open} aria-controls={detailId} onClick={onToggle}
                className="flex min-w-0 flex-1 scroll-mb-20 items-start gap-4 px-4 py-3 text-left hover:bg-muted/40">
          <span className="min-w-0 flex-1 space-y-1">
            <h3 className={`text-sm font-medium text-foreground ${open ? '' : 'line-clamp-3 sm:line-clamp-2'}`}>{question || title}</h3>
            {question && <span className={`text-xs text-foreground-secondary ${open ? 'block' : 'line-clamp-1'}`}>{title}</span>}
            <span className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-foreground-secondary sm:hidden">
              {facts.rated && <>{dot} {plain(impact)} impact · {c === null ? 'Not rated' : `${percent(c)} sure`} · </>}
              <When o={o} facts={facts} />
            </span>
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
              {question && <StatusBadge tone="info">Needs your answer</StatusBadge>}
              {(status === 'done' || status === 'dismissed') && (
                <StatusBadge tone={after?.tone ?? STATUS_TONE[status]}>{after?.word ?? STATUS_WORD[status]}</StatusBadge>
              )}
              {o.came_back && <StatusBadge tone="warning">{after ? 'Was a repeat' : 'Came back'}</StatusBadge>}
              <span>{meta}</span>
            </span>
          </span>
          {facts.rated && (
            <span className={`${COLUMN.impact} hidden h-5 items-center gap-1.5 text-foreground sm:flex`}>
              {dot}<span className="sr-only">Impact: </span>{plain(impact)}
            </span>
          )}
          {facts.rated && (
            <span className={`${COLUMN.sure} hidden h-5 items-center gap-2 tabular-nums text-foreground sm:flex`}>
              <span className="sr-only">How sure: </span>
              {c === null ? <span className="text-muted-foreground">Not rated</span> : (
                <>
                  <span aria-hidden className="h-1.5 w-10 overflow-hidden rounded-full bg-muted">
                    <span className="block h-full rounded-full bg-primary" style={{ width: percent(c) }} />
                  </span>
                  {percent(c)}
                </>
              )}
            </span>
          )}
          <span className={`${COLUMN.when} hidden h-5 items-center text-foreground sm:flex`}>
            <span className="sr-only">{facts.when === 'closed' ? 'Closed: ' : 'Last happened: '}</span>
            <span><When o={o} facts={facts} /></span>
          </span>
        </button>
      </div>
      <FixConversation o={o} className={`px-4 pb-3 ${choosing ? 'sm:pl-14' : ''}`} />
      {open && (
        <div id={detailId} className="grid gap-5 border-t border-border bg-background/40 px-4 py-4 md:grid-cols-[minmax(0,1fr)_17rem]">
          <FindingDetail o={o} />
          <div className="space-y-5">
            <Decide ws={ws} o={o} onChange={onChange} onError={onError} />
            {o.may_say_useful && <Useful ws={ws} o={o} onChange={onChange} onError={onError} />}
          </div>
        </div>
      )}
    </li>
  )
}

/** Who has it, and the way to the conversation where the work is: nothing for one no agent was asked about. */
export function FixConversation({ o, className = '' }: { o: BrainOutput; className?: string }): JSX.Element | null {
  const status = statusOf(o)
  if (status !== 'accepted' && !(status === 'open' && o.fix_session)) return null
  const who = o.fix_agent?.name
  return (
    <p className={`flex flex-wrap items-center gap-x-2 text-[13px] text-foreground ${className}`}>
      {status === 'accepted' ? `${who ?? 'Someone'} is fixing this.` : `${who ?? 'An agent'} was asked about this.`}
      {o.fix_session && <Link className="font-medium text-primary underline" to={o.fix_session}>Open the conversation</Link>}
    </p>
  )
}

function FindingDetail({ o }: { o: BrainOutput }): JSX.Element {
  const body = (o.body ?? {}) as Record<string, unknown>
  const bySource = new Map<number, Session>((o.source_sessions ?? []).map((s) => [s.source, s]))
  const evidence = Array.isArray(body.evidence) ? body.evidence : []
  const [allQuotes, setAllQuotes] = useState(false)
  const evidenceRef = useRef<HTMLDivElement>(null)
  const showEvidence = () => {
    setAllQuotes(true)
    evidenceRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
  }
  const status = statusOf(o)
  const seenSinceDismissed = status === 'dismissed' && !!o.status_at && !!o.last_seen_at &&
    Date.parse(o.last_seen_at) > Date.parse(o.status_at)
  const rest = Object.entries(body).filter(([k, v]) => !KNOWN.has(k) && v !== null && v !== '' &&
    !(Array.isArray(v) && v.length === 0))
  const merged = mergedTitles(body.merged_from)
  const where = whereOf(o)
  const j = judgmentOf(o)
  return (
    <div className="min-w-0 space-y-4">
      {!questionOf(o) && str(j.question) && <Field label="The question it asked">{str(j.question)}</Field>}
      {str(body.summary) && <Field label="What learning saw">{str(body.summary)}</Field>}
      {str(body.what_happened) && <Field label="What's wrong">{str(body.what_happened)}</Field>}
      {(str(body.suggested_fix) || where) && (
        <Field label="The fix">
          {str(body.suggested_fix)}
          {where && <span className="mt-1 block text-xs text-muted-foreground">Belongs in {where}</span>}
        </Field>
      )}
      {str(body.first_step) && <Field label="First step">{str(body.first_step)}</Field>}
      {str(body.success_measure) && <Field label="Fixed when">{str(body.success_measure)}</Field>}
      {typeof j.confidence === 'number' && (
        <Field label="How sure">
          {percent(j.confidence)} sure. {str(j.basis)}
          {o.record && (
            <span className="mt-1 block text-xs text-muted-foreground">
              When it was about this sure before, it was right {o.record.held} of {o.record.checked} times.
            </span>
          )}
          {j.stakes === 'high' && ' The stakes are high.'}
          {j.prediction?.claim && (
            <span className="mt-1 block text-xs text-muted-foreground">
              To be checked by {str(j.prediction.check_by)}: {str(j.prediction.claim)}
            </span>
          )}
          {(j.scored ?? []).map((s, i) => (
            <span key={i} className="mt-1 block text-xs text-muted-foreground">
              {s.held ? 'Held' : 'Did not hold'}: {str(s.claim)} ({str(s.why)})
            </span>
          ))}
        </Field>
      )}
      {str(j.link) && (
        <p><a className="underline" href={str(j.link)} target="_blank" rel="noreferrer">The work on it</a></p>
      )}
      {(o.fix_refs ?? []).length > 0 && (
        <Field label="What fixed it">
          <ul className="space-y-0.5">
            {(o.fix_refs ?? []).map((r) => (
              <li key={r.url}>
                {r.url.startsWith('/')
                  ? <Link className="underline" to={r.url}>{fixRefText(r)}</Link>
                  : <a className="underline" href={r.url} target="_blank" rel="noreferrer">{fixRefText(r)}</a>}
              </li>
            ))}
          </ul>
        </Field>
      )}
      {str(body.worth_knowing) && <Field label="Worth knowing">{str(body.worth_knowing)}</Field>}
      {evidence.length > 0 && (
        <div ref={evidenceRef}>
          <Evidence items={evidence} bySource={bySource} open={allQuotes} setOpen={setAllQuotes} />
        </div>
      )}
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">More about this finding</summary>
        <div className="mt-2 space-y-2">
          {((o.sessions_seen ?? 0) > 0 || (o.sightings ?? []).length > 0) && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
              <LineageStrip o={o} onEvidence={evidence.length > 0 ? showEvidence : undefined} />
              <Sightings times={o.sightings ?? []} />
            </div>
          )}
          <p>
            {(o.seen ?? 1) > 1 ? `Seen ${o.seen} times` : 'Seen once'}
            {`, last read by learning ${age(lastRead(o))}`}
            {str(body.type) && ` · ${plain(str(body.type))}`}
            {str(body.signal) && ` · ${plain(str(body.signal))}`}
            {o.kind !== 'finding' && ` · ${plain(o.kind)}`}
            {o.came_back && ' · came back after it was done'}
            {seenSinceDismissed && ' · seen again since it was dismissed'}
          </p>
          {str(body.proof) && <p>How sure: {str(body.proof)}</p>}
          {str(body.not_checked) && <p>Not checked: {str(body.not_checked)}</p>}
          {merged.length > 0 && <p className="whitespace-pre-wrap">Merged from: {merged.join('\n')}</p>}
          {rest.length > 0 && (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5">
              {rest.map(([k, v]) => (
                <Fragment key={k}>
                  <dt>{plain(k)}</dt>
                  <dd className="whitespace-pre-wrap break-words text-foreground">{shown(v)}</dd>
                </Fragment>
              ))}
            </dl>
          )}
          <Sources o={o} />
        </div>
      </details>
    </div>
  )
}

const FIX_REF_WORD: Record<string, string> = { pr: 'Pull request', commit: 'Commit', task: 'Task', test: 'Test', link: 'Link' }

/** A reference to what fixed a finding, in words: a pull request, a task, a regression test, or the link. */
export function fixRefText(r: { kind: string; url: string }): string {
  if (r.kind === 'test') {
    const t = /^https:\/\/github\.com\/([^/]+\/[^/]+)\/blob\/[^/]+\/([^#]+)(?:#(.+))?$/.exec(r.url)
    if (t) return `Test ${t[1]} ${t[2]}${t[3] ? `::${decodeURIComponent(t[3])}` : ''}`
  }
  const gh = /^https:\/\/github\.com\/([^/]+\/[^/]+)\/(pull|commit)\/([^/?#]+)/.exec(r.url)
  if (gh) return r.kind === 'pr' ? `Pull request ${gh[1]}#${gh[3]}` : `Commit ${gh[1]}@${gh[3].slice(0, 7)}`
  if (r.kind === 'task') return `Task ${r.url.split('/').pop() ?? ''}`
  return `${FIX_REF_WORD[r.kind] ?? 'Link'}: ${r.url}`
}

const OUTCOME_WORD: Record<string, string> = {
  improved: 'improved', no_change: 'did not move', worse: 'got worse',
  too_few: 'too few to tell', waiting: 'still being measured',
}

/** An area's weekly number either side of a fix: its mean per week, or its errors as a share of its requests. */
function areaMetricText(oc: NonNullable<BrainOutput['outcome']>, area: string, metric: string): string {
  // `total` is the requests they are a share of, or else the window's whole weeks: never more than two.
  const share = metric === 'errors' && oc.before.total > 2
  const side = (r: number | null | undefined) =>
    r == null ? 'none' : share ? `${Math.round(r * 1000) / 10}%` : String(Math.round(r))
  const what = metric === 'p95_ms' ? 'response time in ms' : share ? metric : `${metric} a week`
  return `${area} ${what}: ${side(oc.before.rate)} before, ${side(oc.after.rate)} after`
}

/** Whether the number a done finding names moved after its fix, in words. */
export function outcomeText(oc: NonNullable<BrainOutput['outcome']>): string {
  const [name, arg, metric] = oc.signal.split(':')
  if (name === 'area_metric') return `${areaMetricText(oc, arg, metric)} — ${OUTCOME_WORD[oc.verdict] ?? oc.verdict}.`
  const what = name === 'agent_failed_runs' ? `${arg}'s failed runs` : `errors from ${arg}`
  const pct = (r: number | null | undefined) => (r == null ? 'none' : `${Math.round(r * 1000) / 10}%`)
  return `${what[0].toUpperCase()}${what.slice(1)}: ${pct(oc.before.rate)} of ${oc.before.total} before, ` +
    `${pct(oc.after.rate)} of ${oc.after.total} after — ${OUTCOME_WORD[oc.verdict] ?? oc.verdict}` +
    (oc.derived ? ' (read from the agent it belongs to)' : '') + '.'
}

/** The viewer's own yes or no: whether learning works for them, which no agent and no status can say. */
function Useful({ ws, o, onChange, onError }: {
  ws: string; o: BrainOutput; onChange: (o: BrainOutput) => void; onError: (e: string) => void
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const said = o.useful ?? null
  const say = async (useful: boolean) => {
    setBusy(true)
    onError('')
    try {
      onChange(await sayOutputUseful(ws, o.id, said === useful ? null : useful))
    } catch (e) {
      onError(e instanceof Error ? e.message : 'Could not save that')
    } finally {
      setBusy(false)
    }
  }
  return (
    <div role="group" aria-label="Was this useful to you?" className="space-y-1 md:border-l md:border-border md:pl-5">
      <p className="text-foreground">Was this useful to you?</p>
      <div className="flex gap-2">
        {([[true, 'Yes'], [false, 'No']] as const).map(([v, word]) => (
          <Button key={word} size="sm" variant={said === v ? 'default' : 'outline'} aria-pressed={said === v} disabled={busy}
                  onClick={() => void say(v)}>{word}</Button>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">It changes nothing here. It is how we tell whether learning works for you.</p>
    </div>
  )
}

/** The one decision a finding asks for, each choice saying what it does. */
function Decide({ ws, o, onChange, onError }: {
  ws: string; o: BrainOutput; onChange: (o: BrainOutput) => void; onError: (e: string) => void
}): JSX.Element {
  const status = statusOf(o)
  const [plan, setPlan] = useState<BrainFixPlan | null>(null)
  const [planError, setPlanError] = useState('')
  const [note, setNote] = useState('')
  const [agent, setAgent] = useState('')                  // '' asks the learner's operator, the plan's own choice
  const [busy, setBusy] = useState(false)
  const may = Boolean(o.may_set_status)
  const reading = o.needs === 'read'                       // an update or a page: nothing to ask an agent for
  const mayAsk = Boolean(o.may_request_fix) && !reading
  useEffect(() => {
    if (!mayAsk || status !== 'open') return
    let live = true
    setPlanError('')
    getFixPlan(ws, o.id, agent).then(
      (p) => { if (live) setPlan(p) },
      (e: unknown) => { if (live) setPlanError(e instanceof Error ? e.message : 'Could not load what it starts') })
    return () => { live = false }
  }, [ws, o.id, mayAsk, status, agent])
  // A plan for the agent chosen before this one says what THAT one would do: nothing is asked until the new one is in.
  const current = plan && (agent === '' || plan.agent?.slug === agent) ? plan : null
  const run = async (work: () => Promise<BrainOutput>) => {
    setBusy(true)
    onError('')
    try {
      onChange(await work())
    } catch (e) {
      onError(e instanceof Error ? e.message : 'Could not do that')
    } finally {
      setBusy(false)
    }
  }
  const move = (to: BrainOutputStatus) => void run(() => setOutputStatus(ws, o.id, to))
  const ask = (what: 'fix' | 'check') => void run(async () =>
    (await askFix(ws, o.id, {
      agent: current?.agent?.slug ?? '', purpose: what, note: note.trim(),
      answers: what === 'fix' ? current?.question ?? '' : '',
    })).output as BrainOutput)
  const question = questionOf(o)
  const asking = mayAsk && !(current && !current.agent)    // the yes and no are drawn together, with the agent's choices

  return (
    <aside aria-label="What to do with it" className="space-y-3 md:border-l md:border-border md:pl-5">
      {status === 'done' && <p className="text-foreground">Done{o.status_by ? `, marked by ${o.status_by}` : ''}.</p>}
      {status === 'done' && AFTER[o.after ?? ''] && <p className="text-xs text-muted-foreground">{AFTER[o.after ?? ''].says}</p>}
      {status === 'done' && o.outcome && !o.outcome.derived && <p className="text-xs text-muted-foreground">{outcomeText(o.outcome)}</p>}
      {status === 'dismissed' && <p className="text-foreground">Dismissed{o.status_by ? ` by ${o.status_by}` : ''}.</p>}
      {!may ? (
        status === 'open' && !reading && <p className="text-xs text-muted-foreground">Its workspace's owners and admins decide what happens to it.</p>
      ) : status === 'open' && reading ? (
        <Choice label="Mark as read" disabled={busy} onClick={() => move('done')}
                note="Moves it to Closed. It publishes nothing and tells nobody." />
      ) : status === 'open' ? (
        <>
          {!mayAsk && (
            <p className="text-xs text-muted-foreground">
              Asking an agent about it is for a person who decides on it, signed in as themselves.
            </p>
          )}
          {mayAsk && (
            <>
              {plan && (
                <label className="flex flex-col gap-1 text-xs text-muted-foreground">
                  Agent to ask
                  <AgentPicker agents={plan.agents ?? []} value={agent || plan.agent?.slug || ''} onChange={setAgent}
                               disabled={busy} empty="No agent here answers you." label="Agent to ask"
                               className="w-full" />
                </label>
              )}
              <label className="flex flex-col gap-1 text-xs text-muted-foreground">
                Anything to add for the agent (optional)
                <textarea rows={2} maxLength={2000} value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
              </label>
              {current && !current.agent ? <p className="text-xs text-muted-foreground">{current.what_happens}</p> : (
                <>
                  <Choice label={current?.label || 'Ask an agent to fix this'} primary disabled={busy || !current}
                          onClick={() => ask('fix')}
                          note={planError || (current?.what_happens ?? 'Loading what this starts…')}>
                    <Brief text={withNote(current?.brief, note)} name={current?.agent?.name} />
                  </Choice>
                  {question && <No busy={busy} onClick={() => move('dismissed')} />}
                  <Choice label={current?.check?.label || 'Check if this was fixed'} disabled={busy || !current}
                          onClick={() => ask('check')} note={current?.check?.what_happens ?? ''}>
                    <Brief text={withNote(current?.check?.brief, note)} name={current?.agent?.name} />
                  </Choice>
                </>
              )}
            </>
          )}
          <Choice label="Already fixed" disabled={busy} onClick={() => move('done')}
                  note="Marks it done. If learning sees it again, it comes back flagged as a repeat." />
          {!question && (
            <Choice label="Not worth fixing" disabled={busy} onClick={() => move('dismissed')}
                    note="Dismisses it. Learning folds repeats into it for a while instead of raising it again." />
          )}
          {question && !asking && <No busy={busy} onClick={() => move('dismissed')} />}
          {isFaded(o) && (
            <Choice label="Keep" disabled={busy} onClick={() => move('open')}
                    note="No run has seen it lately. Keeps it in the list anyway." />
          )}
        </>
      ) : status === 'accepted' ? (
        <>
          <Choice label="Mark done" disabled={busy} onClick={() => move('done')}
                  note="Once the fix has shipped. An agent that manages learning here does this itself; any other tells you." />
          <Choice label="Stop fixing" disabled={busy} onClick={() => move('open')}
                  note="Back to open. It does not stop the conversation: tell the agent there." />
        </>
      ) : (
        <Choice label="Reopen" disabled={busy} onClick={() => move('open')} note="Back to open, to decide again." />
      )}
    </aside>
  )
}

/** The no to a finding's question. */
function No({ busy, onClick }: { busy: boolean; onClick: () => void }): JSX.Element {
  return (
    <Choice label="No, leave it as it is" disabled={busy} onClick={onClick}
            note="Closes it and starts nothing. Learning folds repeats into it for a while instead of asking again." />
  )
}

/** The brief as it will be sent, the person's own note at its end (`brain.fixes.brief`). */
const withNote = (brief: string | undefined, note: string) =>
  (brief && note.trim() ? `${brief}\n\nYour note is added here: ${note.trim()}` : brief)

/** The message an agent is sent, word for word, behind a disclosure. */
function Brief({ text, name }: { text?: string; name?: string }): JSX.Element | null {
  if (!text) return null
  return (
    <details className="text-xs text-muted-foreground">
      <summary className="cursor-pointer">Read the message {name} gets</summary>
      <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-background p-2 text-[11px] text-foreground">
        {text}
      </pre>
    </details>
  )
}

function Choice({ label, note, onClick, disabled, primary, children }: {
  label: string; note: string; onClick: () => void; disabled?: boolean; primary?: boolean; children?: ReactNode
}): JSX.Element {
  return (
    <div className="space-y-1">
      <Button size="sm" variant={primary ? 'default' : 'outline'} disabled={disabled} onClick={onClick}
              className="w-full justify-center">{label}</Button>
      <p className="text-xs text-muted-foreground">{note}</p>
      {children}
    </div>
  )
}

function Field({ label, children }: { label: string; children: ReactNode }): JSX.Element {
  return (
    <div className="space-y-0.5">
      <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{label}</p>
      <div className="whitespace-pre-wrap break-words leading-relaxed text-foreground">{children}</div>
    </div>
  )
}

/** Quoted lines, each with the session it is from: a link where the viewer reads that session, else said plainly. */
function Evidence({ items, bySource, open, setOpen }: {
  items: unknown[]; bySource: Map<number, Session>; open: boolean; setOpen: (v: boolean) => void
}): JSX.Element {
  const list = open ? items : items.slice(0, QUOTES_SHOWN)
  return (
    <div className="space-y-1">
      <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Evidence</p>
      <ul className="space-y-1.5">
        {list.map((e, i) => {
          if (!e || typeof e !== 'object' || Array.isArray(e)) {
            return <li key={i} className="border-l-2 border-border pl-2 text-foreground">{shown(e)}</li>
          }
          const q = e as Record<string, unknown>
          const s = typeof q.source === 'number' ? bySource.get(q.source) : undefined
          return (
            <li key={i} className="border-l-2 border-border pl-2">
              <q className="whitespace-pre-wrap break-words text-foreground">{str(q.quote) || '(no quote)'}</q>
              <span className="block text-xs text-muted-foreground">
                {s ? <Link className="underline" to={sessionHref(s.workspace, s.session_id)}>{s.title || 'untitled session'}</Link>
                  : 'a session you do not read'}
              </span>
            </li>
          )
        })}
      </ul>
      {items.length > QUOTES_SHOWN && (
        <button type="button" className="text-xs underline" onClick={() => setOpen(!open)}>
          {open ? 'Show fewer quotes' : `Show ${items.length - QUOTES_SHOWN} more quote${items.length - QUOTES_SHOWN === 1 ? '' : 's'}`}
        </button>
      )}
    </div>
  )
}

/** The learner that found it and how many sessions it came from; the sessions behind a disclosure. */
function Sources({ o }: { o: BrainOutput }): JSX.Element {
  const sessions = o.sessions ?? []
  const hidden = o.hidden_sessions ?? 0
  const total = sessions.length + hidden
  const since = <>{' · first seen '}{age(o.created_at)}</>
  if (total === 0) return <p>Found by {o.learner}{since}</p>
  return (
    <details>
      <summary className="cursor-pointer">
        Found by {o.learner} in {total} session{total === 1 ? '' : 's'}{since}
      </summary>
      <p className="mt-1">
        {sessions.map((s, i) => (
          <Fragment key={s.session_id}>
            {i > 0 && ', '}
            <Link className="underline" to={sessionHref(s.workspace, s.session_id)}>{s.title || 'untitled'}</Link>
          </Fragment>
        ))}
        {hidden > 0 && `${sessions.length > 0 ? ' and ' : ''}${hidden} session${hidden === 1 ? '' : 's'} you do not read`}
      </p>
    </details>
  )
}

/** The titles of the findings merged into this one (`merged_from`, notes the merge wrote), in words. */
function mergedTitles(v: unknown): string[] {
  const notes = Array.isArray(v) ? v : v && typeof v === 'object' ? [v] : []
  return notes.map((n) => (n && typeof n === 'object' ? str((n as Record<string, unknown>).title) : str(n)))
    .filter(Boolean)
}

/** Any body value in words: a list joined, an object as "key: value" pairs, never "[object Object]". */
export function shown(v: unknown): string {
  if (v === null || v === undefined) return ''
  if (Array.isArray(v)) return v.map(shown).filter(Boolean).join(v.some((x) => x && typeof x === 'object') ? '\n' : ', ')
  if (typeof v === 'object') {
    return Object.entries(v as Record<string, unknown>).filter(([, x]) => x !== null && x !== '')
      .map(([k, x]) => `${plain(k)}: ${shown(x)}`).join(', ')
  }
  return String(v)
}
