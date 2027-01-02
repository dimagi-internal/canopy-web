import { Fragment, useEffect, useRef, useState, type JSX, type ReactNode } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'
import type { StatusTone } from 'canopy-ui/lib'

import {
  addOutputTask, askFix, getFixPlan, keepOutputsApart, mergeOutputs, recordOutputOpened, setOutputStatus, type BrainFixPlan, type BrainOutput, type BrainOutputStatus,
} from '@/api/brain'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { Ago } from '@/components/Ago'
import { relativeAge } from '@/lib/relativeAge'
import { sessionHref } from './brain/parts'
import { LineageStrip, Sightings } from './BrainFindingViz'

// ONE FINDING, in the list of them (`BrainFindings.tsx`): its row, and what opening it shows: the question it
// asks if it asks one, what is wrong, the fix, how to tell it is fixed and the quoted evidence, beside what to do with it.
// A question is answered yes, which starts an agent with that answer, or no, which closes it. Anything else is handed to
// an agent, the learner's operator or another of yours, to fix, to check or only to talk about (`brain.fixes`: what each
// starts and the message it sends are one tap away), or closed by hand, with what they wrote kept as the reason. An update
// is read or talked about. Which of these it is comes from the server (`needs`, `apps/brain/needs.py`), never worked out here.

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
  quiet: { word: 'Stopped', tone: 'success', says: 'It has not come back in the two weeks or more since the fix.' },
  came_back: { word: 'Came back', tone: 'warning', says: 'It was still happening after the fix: the fix did not hold.' },
}
/** How many quotes show before "Show N more". */
const QUOTES_SHOWN = 2
/** The body fields drawn on purpose; every other one is under "More about this finding". */
const KNOWN = new Set(['severity', 'type', 'signal', 'fix_belongs', 'what_happened', 'suggested_fix', 'evidence', 'proof',
  'not_checked', 'success_measure', 'next_steps', 'done_when', 'merged_from', 'summary', 'first_step', 'worth_knowing',
  'uncounted', 'facts'])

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
/** How sure to be of it today, 0 to 1 (a closed one: as sure as it was stated); null when nobody rated it. */
export const surenessOf = (o: BrainOutput): number | null => {
  const c = judgmentOf(o).confidence
  return o.sure_now ?? (typeof c === 'number' ? c : null)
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

export function FindingRow({ ws, o, open, facts, choosing, onToggle, onChange, onError, pick, action }: {
  ws: string; o: BrainOutput; open: boolean; facts: Facts
  /** Whether the list has a column of boxes to choose rows with. */
  choosing: boolean
  onToggle: () => void; onChange: (o: BrainOutput) => void; onError: (e: string) => void
  /** Whether this one is chosen to be handed over with others, where it can be. */
  pick?: { on: boolean; set: (on: boolean) => void }
  /** The one thing to do with it without opening it. */
  action?: ReactNode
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
              {o.question_out_of_date && <StatusBadge tone="neutral">Question out of date</StatusBadge>}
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
        {action && <span className="hidden shrink-0 py-2.5 pr-4 sm:block">{action}</span>}
      </div>
      <FixConversation o={o} className={`px-4 pb-3 ${choosing ? 'sm:pl-14' : ''}`} />
      {open && (
        <div id={detailId} className="grid gap-5 border-t border-border bg-background/40 px-4 py-4 md:grid-cols-[minmax(0,1fr)_17rem]">
          <div className="min-w-0 space-y-4">
            <LooksLike ws={ws} o={o} onChange={onChange} onError={onError} />
            <FindingDetail ws={ws} o={o} />
          </div>
          <Decide ws={ws} o={o} onChange={onChange} onError={onError} />
        </div>
      )}
    </li>
  )
}

/** Who has it, and the way to the conversation where the work is: nothing for one no agent was asked about. */
export function FixConversation({ o, className = '' }: { o: BrainOutput; className?: string }): JSX.Element | null {
  const status = statusOf(o)
  if (o.task) {
    return (
      <p className={`flex flex-wrap items-center gap-x-2 text-[13px] text-foreground ${className}`}>
        On the task list: <Link className="font-medium text-primary underline" to={o.task.url}>{o.task.key}</Link>
        {plain(o.task.status)}
      </p>
    )
  }
  if (status !== 'accepted' && !(status === 'open' && o.fix_session)) return null
  const who = o.fix_agent?.name
  return (
    <p className={`flex flex-wrap items-center gap-x-2 text-[13px] text-foreground ${className}`}>
      {status === 'accepted' ? `${who ?? 'Someone'} is fixing this.` : `${who ?? 'An agent'} was asked about this.`}
      {o.fix_session && <Link className="font-medium text-primary underline" to={o.fix_session}>Open the conversation</Link>}
    </p>
  )
}

/** The same problem found twice (`apps/brain/alike.py`): what was merged into this one, which somebody who may set both
 *  can take out again, and the few that could not merge by themselves, for them to merge or say are different. */
function LooksLike({ ws, o, onChange, onError }: {
  ws: string; o: BrainOutput; onChange: (o: BrainOutput) => void; onError: (e: string) => void
}): JSX.Element | null {
  const [busy, setBusy] = useState(false)
  const act = async (what: () => Promise<BrainOutput>) => {
    setBusy(true)
    onError('')
    try {
      onChange(await what())
    } catch (e) {
      onError(e instanceof Error ? e.message : 'Could not do that')
    } finally {
      setBusy(false)
    }
  }
  const twins = o.looks_like ?? []
  const took = o.took_in ?? []
  if (twins.length === 0 && took.length === 0) return null
  return (
    <section aria-label="Same problem found again" className="space-y-3 rounded-lg border border-border bg-card p-3">
      {took.map((t) => (
        <div key={t.id} className="flex flex-wrap items-center gap-2">
          <p className="min-w-0 flex-1 break-words text-foreground">
            {t.by_itself ? 'Merged by canopy as the same problem' : 'Merged as the same problem'}: <q>{t.title}</q>
          </p>
          {t.may_split && (
            <Button size="sm" variant="ghost" disabled={busy} aria-label={`Not the same: ${t.title}`}
                    onClick={() => void act(() => keepOutputsApart(ws, o.id, t.id))}>
              Not the same
            </Button>
          )}
        </div>
      ))}
      {twins.map((t) => (
        <div key={t.id} className="space-y-2">
          <p className="break-words text-foreground">Looks like the same problem as <q>{t.title}</q></p>
          {t.may_merge && (
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" disabled={busy} aria-label={`Merge into this one: ${t.title}`}
                      onClick={() => void act(() => mergeOutputs(ws, o.id, t.id))}>
                Merge into this one
              </Button>
              <Button size="sm" variant="ghost" disabled={busy} aria-label={`Not the same: ${t.title}`}
                      onClick={() => void act(() => keepOutputsApart(ws, o.id, t.id))}>
                Not the same
              </Button>
            </div>
          )}
        </div>
      ))}
    </section>
  )
}

function FindingDetail({ ws, o }: { ws: string; o: BrainOutput }): JSX.Element {
  useEffect(() => {
    void recordOutputOpened(ws, o.id).catch(() => undefined)
  }, [ws, o.id])
  const body = (o.body ?? {}) as Record<string, unknown>
  const bySource = new Map<number, Session>((o.source_sessions ?? []).map((s) => [s.source, s]))
  const evidence = Array.isArray(body.evidence) ? body.evidence : []
  const steps = (Array.isArray(body.next_steps) ? body.next_steps : [body.next_steps]).map(str).filter(Boolean)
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
  const uncounted = uncountedWhy(body.uncounted)
  const where = whereOf(o)
  const j = judgmentOf(o)
  const live = status === 'open' || status === 'accepted'
  const refs = (live ? o.tried : o.fix_refs) ?? []
  return (
    <div className="min-w-0 space-y-4">
      {!questionOf(o) && str(j.question) && (
        <Field label="The question it asked">
          {str(j.question)}
          {o.question_out_of_date && (
            <span className="mt-1 block text-xs text-muted-foreground">
              Out of date: it was asked before the finding below last changed. Nobody is asked it until learning asks again.
            </span>
          )}
        </Field>
      )}
      {str(body.summary) && <Field label="What learning saw">{str(body.summary)}</Field>}
      {str(body.what_happened) && <Field label="What's wrong">{str(body.what_happened)}</Field>}
      {(str(body.suggested_fix) || where) && (
        <Field label="The fix">
          {str(body.suggested_fix)}
          {where && <span className="mt-1 block text-xs text-muted-foreground">Belongs in {where}</span>}
        </Field>
      )}
      {o.fix_in && (
        <Field label="Where the fix belongs">
          {o.fix_in.url ? <Link className="underline" to={o.fix_in.url}>{o.fix_in.name}</Link> : o.fix_in.name}
          {o.fix_in.list && o.fix_in.list.url !== o.fix_in.url && (
            <> (handled in <Link className="underline" to={o.fix_in.list.url}>{o.fix_in.list.name}</Link>)</>
          )}
        </Field>
      )}
      {(o.also_found ?? []).length > 0 && (
        <Field label="Looks like the same problem in">
          <ul className="space-y-0.5">
            {(o.also_found ?? []).map((a) => <li key={a.id}>{a.about}: {a.title}</li>)}
          </ul>
        </Field>
      )}
      {(o.concerns ?? []).length > 0 && (
        <Field label="Also about">
          {(o.concerns ?? []).map((c, i) => (
            <Fragment key={c.object}>
              {i > 0 && ', '}
              {c.url ? <Link className="underline" to={c.url}>{c.name}</Link> : c.name}
            </Fragment>
          ))}
        </Field>
      )}
      {steps.length > 0 && (
        <Field label={steps.length === 1 ? 'Next step' : 'Next steps'}>
          <ol className="list-decimal space-y-0.5 pl-4">{steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
        </Field>
      )}
      {str(body.done_when) && <Field label="Done when">{str(body.done_when)}</Field>}
      {str(body.first_step) && <Field label="First step">{str(body.first_step)}</Field>}
      {str(body.success_measure) && <Field label="Fixed when">{str(body.success_measure)}</Field>}
      {typeof j.confidence === 'number' && (
        <Field label="How sure">
          {percent(j.confidence)} sure{typeof o.sure_now === 'number' && percent(o.sure_now) !== percent(j.confidence)
            ? ` when learning saw it, ${percent(o.sure_now)} now: it halves every 10 days until it happens again or someone checks it`
            : ''}. {str(j.basis)}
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
      {refs.length > 0 && (
        <Field label={live ? 'Fixed before by' : 'What fixed it'}>
          <ul className="space-y-0.5">
            {refs.map((r) => (
              <li key={r.url}>
                {r.url.startsWith('/')
                  ? <Link className="underline" to={r.url}>{fixRefText(r)}</Link>
                  : <a className="underline" href={r.url} target="_blank" rel="noreferrer">{fixRefText(r)}</a>}
              </li>
            ))}
          </ul>
        </Field>
      )}
      {live && o.reopened_why && <Field label="Why an earlier fix did not hold"><q>{o.reopened_why}</q></Field>}
      {!live && o.fix_proof && <Field label={HOW_FIXED[o.fix_proof.how]}>{o.fix_proof.checked}</Field>}
      {statusOf(o) === 'done' && o.reason_before && <Field label="Said before it was fixed"><q>{o.reason_before}</q></Field>}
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
          {uncounted.map((why, i) => <p key={i}>A session no longer counted: {why}</p>)}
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

const HOW_FIXED: Record<NonNullable<BrainOutput['fix_proof']>['how'], string> = {
  prevents: 'Can no longer happen. What was tried', catches: 'Is caught when it happens. What was tried',
  corrects: 'What it said was corrected. What was tried', stopped: 'It had already stopped. What was looked at',
}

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

/** What to do with a finding: one box to write in and what can be done with what you wrote. Talk about it or have it
 *  fixed; or close it, and what you wrote is kept as the reason, which learning is told. */
function Decide({ ws, o, onChange, onError }: {
  ws: string; o: BrainOutput; onChange: (o: BrainOutput) => void; onError: (e: string) => void
}): JSX.Element {
  const status = statusOf(o)
  const navigate = useNavigate()
  const [plan, setPlan] = useState<BrainFixPlan | null>(null)
  const [planError, setPlanError] = useState('')
  const [note, setNote] = useState('')
  const [agent, setAgent] = useState('')                  // '' asks the learner's operator, the plan's own choice
  const [busy, setBusy] = useState(false)
  const may = Boolean(o.may_set_status)
  const reading = o.needs === 'read'                       // an update or a page: read or talked about, never fixed
  const mayAsk = Boolean(o.may_request_fix)
  useEffect(() => {
    if (!mayAsk || status !== 'open') return
    let live = true
    setPlanError('')
    getFixPlan(ws, o.id, agent).then(
      (p) => { if (live) setPlan(p) },
      (e: unknown) => { if (live) setPlanError(e instanceof Error ? e.message : 'Could not load who you can ask') })
    return () => { live = false }
  }, [ws, o.id, mayAsk, status, agent])
  // A plan for the agent chosen before this one says what THAT one would do: nothing is asked until the new one is in.
  const current = plan && (agent === '' || plan.agent?.slug === agent) ? plan : null
  const run = async (work: () => Promise<void>) => {
    setBusy(true)
    onError('')
    try {
      await work()
    } catch (e) {
      onError(e instanceof Error ? e.message : 'Could not do that')
    } finally {
      setBusy(false)
    }
  }
  const move = (to: BrainOutputStatus) => void run(async () => onChange(await setOutputStatus(ws, o.id, to, note.trim())))
  const ask = (what: 'fix' | 'check' | 'talk') => void run(async () => {
    const got = (await askFix(ws, o.id, {
      agent: current?.agent?.slug ?? '', purpose: what, note: note.trim(),
      answers: what === 'fix' ? current?.question ?? '' : '',
    })).output as BrainOutput
    onChange(got)
    if (what === 'talk' && got.fix_session) navigate(got.fix_session)
  })
  const add = () => void run(async () => onChange(await addOutputTask(ws, o.id)))
  const aboutProject = o.subject_type === 'project' || o.subject_type === 'group'
  const question = questionOf(o)
  const name = current?.agent?.name
  const cannot = busy || !name

  if (status !== 'open') {
    return (
      <Aside>
        {status === 'done' && <p className="text-foreground">Done{o.status_by ? `, marked by ${o.status_by}` : ''}.</p>}
        {status === 'done' && AFTER[o.after ?? ''] && <p className="text-xs text-muted-foreground">{AFTER[o.after ?? ''].says}</p>}
        {status === 'done' && o.outcome && !o.outcome.derived && <p className="text-xs text-muted-foreground">{outcomeText(o.outcome)}</p>}
        {status === 'dismissed' && <p className="text-foreground">Dismissed{o.status_by ? ` by ${o.status_by}` : ''}.</p>}
        <Why o={o} />
        {may && status === 'accepted' && (
          <>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={busy} onClick={() => move('done')}>Mark done</Button>
              {!o.task && <Button size="sm" variant="outline" disabled={busy} onClick={() => move('open')}>Stop fixing</Button>}
            </div>
            <p className="text-xs text-muted-foreground">
              {o.task ? `Mark it done once ${o.task.key} is.`
                : 'Stop fixing puts it back to open. Tell the agent in the conversation too.'}
            </p>
          </>
        )}
        {may && status !== 'accepted' && (
          <Button size="sm" variant="outline" disabled={busy} onClick={() => move('open')}>Reopen</Button>
        )}
      </Aside>
    )
  }
  if (!may) {
    return (
      <Aside>
        <Why o={o} />
        {!reading && (
          <p className="text-xs text-muted-foreground">
            {aboutProject ? 'The members of its workspace decide what happens to it.' : 'Its workspace’s owners and admins decide what happens to it.'}
          </p>
        )}
      </Aside>
    )
  }
  const closing = reading
    ? <Button size="sm" variant="outline" disabled={busy} onClick={() => move('done')}>Mark as read</Button>
    : (
      <>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => move('dismissed')}>
          {question ? 'No, leave it as it is' : aboutProject ? 'Not needed' : 'Not worth fixing'}
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => move('done')}>{aboutProject ? 'Already done' : 'Already fixed'}</Button>
        {isFaded(o) && <Button size="sm" variant="outline" disabled={busy} onClick={() => move('open')}>Keep</Button>}
      </>
    )
  return (
    <Aside>
      <Why o={o} />
      {o.may_add_task && (
        <Button size="sm" className="w-full" disabled={busy} onClick={add}>Add to the project&apos;s tasks</Button>
      )}
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        {reading ? 'Your question or comment' : 'Your question, instruction or reason (optional)'}
        <textarea rows={3} maxLength={2000} value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
      </label>
      {mayAsk && (
        <>
          <div className="grid grid-cols-1 gap-2">
            {!reading && (
              <Button size="sm" variant={o.may_add_task ? 'outline' : 'default'} disabled={cannot} onClick={() => ask('fix')}>{current?.label || 'Ask an agent to fix this'}</Button>
            )}
            <Button size="sm" variant="outline" disabled={cannot} onClick={() => ask('talk')}>
              {current?.talk?.label || 'Talk to an agent'}
            </Button>
          </div>
          {planError && <p className="text-xs text-destructive" role="alert">{planError}</p>}
          {plan && !plan.agent && <p className="text-xs text-muted-foreground">{plan.what_happens}</p>}
        </>
      )}
      <div className="space-y-1.5 border-t border-border pt-3">
        <div className="flex flex-wrap gap-2">{closing}</div>
        {!reading && (
          <p className="text-xs text-muted-foreground">Closes it. What you wrote is kept as the reason, and learning uses it next time.</p>
        )}
      </div>
      {!mayAsk && (
        <p className="text-xs text-muted-foreground">
          Asking an agent about it is for a person who decides on it, signed in as themselves.
        </p>
      )}
      {mayAsk && plan && (
        <details className="text-xs text-muted-foreground">
          <summary className="cursor-pointer py-1">Choose another agent, or see what each button does</summary>
          <div className="mt-2 space-y-3">
            <label className="flex flex-col gap-1">
              Agent to ask
              <AgentPicker agents={plan.agents ?? []} value={agent || plan.agent?.slug || ''} onChange={setAgent}
                           disabled={busy} empty="No agent here answers you." label="Agent to ask" className="w-full" />
            </label>
            {!reading && current?.agent && <Says label={current.label ?? ''} what={current.what_happens} brief={withNote(current.brief, note)} name={name} />}
            {current?.talk && <Says label={current.talk.label} what={current.talk.what_happens} brief={withNote(current.talk.brief, note)} name={name} />}
            {!reading && current?.check && (
              <>
                <Says label={current.check.label} what={current.check.what_happens} brief={withNote(current.check.brief, note)} name={name} />
                <Button size="sm" variant="outline" disabled={cannot} onClick={() => ask('check')}>{current.check.label}</Button>
              </>
            )}
          </div>
        </details>
      )}
    </Aside>
  )
}

function Aside({ children }: { children: ReactNode }): JSX.Element {
  return (
    <aside aria-label="What to do with it" className="min-w-0 space-y-3 md:border-l md:border-border md:pl-5">{children}</aside>
  )
}

/** The reason somebody gave for where it stands. */
function Why({ o }: { o: BrainOutput }): JSX.Element | null {
  if (!o.status_why) return null
  return <p className="whitespace-pre-wrap break-words text-foreground">Reason given: <q>{o.status_why}</q></p>
}

/** The brief as it will be sent, the person's own note at its end (`brain.fixes.brief`). */
const withNote = (brief: string | undefined, note: string) =>
  (brief && note.trim() ? `${brief}\n\nYour note is added here: ${note.trim()}` : brief)

/** What one button starts, and the message it sends, word for word, behind a disclosure. */
function Says({ label, what, brief, name }: { label: string; what: string; brief?: string; name?: string }): JSX.Element {
  return (
    <div className="space-y-1">
      <p><span className="font-medium text-foreground">{label}.</span> {what}</p>
      {brief && (
        <details>
          <summary className="cursor-pointer">Read the message {name} gets</summary>
          <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-background p-2 text-[11px] text-foreground">
            {brief}
          </pre>
        </details>
      )}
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

/** Why each session taken out of this finding's count was (`uncounted`, notes `uncount_output` wrote). */
function uncountedWhy(v: unknown): string[] {
  return Array.isArray(v) ? v.map((n) => str((n as { why?: unknown } | null)?.why)).filter(Boolean) : []
}

/** The titles of the findings merged into this one (`merged_from`, notes the merge wrote), in words. */
function mergedTitles(v: unknown): string[] {
  const notes = Array.isArray(v) ? v : v && typeof v === 'object' ? [v] : []
  return notes.map((n) => (n && typeof n === 'object' ? str((n as Record<string, unknown>).title) : str(n)))
    .filter(Boolean)
}

/** The ids of the findings that were merged into one (`merged_from`). */
export function mergedIds(v: unknown): number[] {
  return (Array.isArray(v) ? v : []).map((n) => (n && typeof n === 'object' ? Number((n as Record<string, unknown>).id) : 0))
    .filter((id) => id > 0)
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
