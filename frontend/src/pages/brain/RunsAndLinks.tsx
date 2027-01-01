import { Fragment, useEffect, useRef, useState, type DependencyList, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'

import { getBrainLinks, getBrainRuns, type BrainRun, type BrainState, type BrainStoredLink } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'
import { Empty, messageOf, Section, sessionHref, Table } from './parts'

// The runs a viewer can see and the project links stored on their sessions, each read a page at a time.

/** A list the server pages by `before`: as many pages as were asked for, all read again on every refresh, so a list a
 *  person has opened further stays as long as it was. `pollMs` names the wait before the next refresh (null: none). */
function usePaged<T>(load: (before: number) => Promise<{ rows: readonly T[]; next: number; done: boolean }>, deps: DependencyList,
                     pollMs: (rows: readonly T[]) => number | null = () => null) {
  const [pages, setPages] = useState(1)
  const { data, error } = usePolled(async () => {
    const rows: T[] = []
    let next = 0
    let done = false
    for (let i = 0; i < pages && !done; i++) {
      const page = await load(next)
      rows.push(...page.rows)
      next = page.next
      done = page.done
    }
    return { rows, done }
  }, { ms: ({ data: last }) => (last ? pollMs(last.rows) : null), deps: [...deps, pages] })
  return { rows: data?.rows ?? [], done: data?.done ?? true, error: error && messageOf(error, 'Could not load'),
    loadMore: () => setPages((n) => n + 1) }
}

export function StoredLinks({ ws, state }: { ws: string; state: BrainState }): JSX.Element {
  const { rows, error, done, loadMore } = usePaged<BrainStoredLink>(async (before) => {
    const page = await getBrainLinks(ws, before)
    return { rows: page.links, next: page.next_before, done: page.done }
  }, [ws])
  return (
    <Section title="Stored links" note="Which project each session you can read is tied to, and how sure canopy is.">
      {state.links.length === 0 ? (
        <Empty>No stored links on sessions you read.</Empty>
      ) : (
        <>
          <ul className="flex flex-wrap gap-2 text-xs">
            {state.links.map((g) => (
              <li key={`${g.workspace}/${g.project}/${g.tier}`} className="rounded-md border border-border px-2 py-1">
                <span className="text-foreground">{g.name}</span>{' '}
                <span className="text-muted-foreground">{g.tier}</span>{' '}
                <span className="tabular-nums text-foreground">{g.count}</span>
              </li>
            ))}
          </ul>
          <Table>
            <thead>
              <Tr head="label">
                <Th>Project</Th>
                <Th>Tier</Th>
                <Th>Session</Th>
                <Th hideBelow="sm">How</Th>
                <Th hideBelow="md">Evidence</Th>
              </Tr>
            </thead>
            <tbody>
              {rows.map((l) => (
                <Tr key={l.id} rule="bottom-last" top>
                  <Td>{l.name}</Td>
                  <Td>{l.tier}</Td>
                  <Td>
                    <Link className="underline" to={sessionHref(l.workspace, l.session_id)}>{l.title || l.session_id}</Link>
                  </Td>
                  <Td hideBelow="sm" tone="muted">
                    {l.how}
                    {l.confidence != null && ` · ${Math.round(l.confidence * 100)}%`}
                  </Td>
                  <Td hideBelow="md" tone="muted">{l.evidence.join(', ') || '—'}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
          {!done && (
            <Button variant="link" size="inline" className="text-xs" onClick={loadMore}>Load more links</Button>
          )}
        </>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </Section>
  )
}

/** How often the runs list reads again while a run is still open. */
const RUN_POLL_MS = 15_000

/** `version` changes with every change made on the tab; `onFinished` fires when the last open run shown has ended. */
export function Runs({ ws, state, version, onFinished }: {
  ws: string; state: BrainState; version: number; onFinished: () => void
}): JSX.Element {
  const anyOpen = (runs: readonly BrainRun[]) => runs.some((r) => r.state === 'open')
  const { rows, error, done, loadMore } = usePaged<BrainRun>(async (before) => {
    const page = await getBrainRuns(ws, before)
    return { rows: page.runs, next: page.next_before, done: page.done }
  }, [ws, version], (runs) => (anyOpen(runs) ? RUN_POLL_MS : null))
  const running = anyOpen(rows)
  const wasRunning = useRef(false)
  const tell = useRef(onFinished)
  tell.current = onFinished
  useEffect(() => {
    if (wasRunning.current && !running) tell.current()
    wasRunning.current = running
  }, [running])
  const { open, done: finished, failed } = state.runs
  return (
    <Section
      title="Runs"
      note={`${open} open, ${finished} done, ${failed} failed. A run's reads name only sessions you read yourself.`}
    >
      {rows.length === 0 ? (
        <Empty>No runs you can see.</Empty>
      ) : (
        <Table>
          <thead>
            <Tr head="label">
              <Th>Learner</Th>
              <Th>About</Th>
              <Th>State</Th>
              <Th hideBelow="sm">Started</Th>
              <Th>Read</Th>
            </Tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <Tr key={r.id} rule="bottom-last" top>
                <Td>
                  {r.learner} <span className="text-muted-foreground">{r.purpose}</span>
                  {r.context && <RunContext context={r.context} />}
                </Td>
                <Td>{r.subject || r.subject_type}</Td>
                <Td>
                  <StatusBadge tone={r.state === 'failed' ? 'destructive' : r.state === 'open' ? 'info' : 'neutral'}>
                    {r.state}
                  </StatusBadge>
                </Td>
                <Td hideBelow="sm" tone="muted" nowrap>{relativeAge(r.created_at, undefined, { seconds: false })}</Td>
                <Td>
                  <span className="tabular-nums">{r.reads}</span>
                  {r.sessions.length > 0 && ': '}
                  {r.sessions.map((s, i) => (
                    <Fragment key={s.session_id}>
                      {i > 0 && ', '}
                      <Link className="underline" to={sessionHref(s.workspace, s.session_id)}>{s.title || 'untitled'}</Link>
                      {s.triage_score != null && (
                        <span className="text-muted-foreground tabular-nums" title={s.triage_reason}> ({s.triage_score})</span>
                      )}
                    </Fragment>
                  ))}
                  {r.hidden > 0 && <span className="text-muted-foreground"> (+{r.hidden} you do not read)</span>}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
      {!done && (
        <Button variant="link" size="inline" className="text-xs" onClick={loadMore}>Load more runs</Button>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </Section>
  )
}

/** What a run was told when it started (its context document, `version` and all), without the ids of the
 *  sessions due: the server leaves those out, since you may not read them. */
function RunContext({ context }: { context: NonNullable<BrainRun['context']> }): JSX.Element {
  const t = context.target
  const rows: [string, string][] = [
    ['version', String(context.version)],
    ['class', context.purpose_class],
    ['target', t ? (t.kind === 'project' ? `${t.workspace}/${t.project}` : t.workspace) : context.scope || 'none'],
    ['accountable', context.accountable?.email ?? 'nobody'],
    ['sessions due', `${context.sessions_due}${context.lookback_days ? ` (active in the last ${context.lookback_days} days)` : ''}`],
    ['open findings told', String(context.open_findings_total ?? 0)],
    ['budget', `${context.budget.max_sources_per_run} sessions, ${context.budget.max_outputs_per_run} outputs a run`],
    ['entry', context.entry || '-'],
    ['emits', context.lanes?.length ? `in ${context.lanes.map((l) => l.lane).join(', ')}` : (context.output_kinds ?? []).join(', ') || 'nothing'],
  ]
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-muted-foreground">context</summary>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5">
        {rows.map(([k, v]) => (
          <Fragment key={k}>
            <dt className="text-muted-foreground">{k}</dt>
            <dd className="text-foreground">{v}</dd>
          </Fragment>
        ))}
      </dl>
    </details>
  )
}
