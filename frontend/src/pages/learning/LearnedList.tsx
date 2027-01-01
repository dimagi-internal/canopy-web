// What Canopy Brain found about one thing, by what is left to do with it: the list a project, a product and an agent share.
// What to decide comes first, best first. A finding whose fix belongs to another thing is that thing's to decide and says
// so here. Nobody has to own the thing for it to have a list. The server decides who may do what with each.
import { useState, type JSX, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Button, Loading } from 'canopy-ui/ui'

import { addOutputTask, setOutputHome, setOutputStatus, type BrainOutput, type BrainOutputStatus } from '@/api/brain'
import { errorText } from '@/api/problem'
import { ViewTabs } from '@/components/objectPage/ObjectTabs'
import { UndoBar } from '@/components/UndoBar'
import { useLoad } from '@/hooks/useLoad'
import { FindingRow, FindingsHead, statusOf, type Facts } from '@/pages/BrainFinding'
import { handledIn, isReading, isUnsure } from './findingState'

const SHOWN = 10
/** How many of one part show before the rest are asked for. */
const SHOWN_OF_A_PART = 5

export type Group = 'open' | 'elsewhere' | 'unsure' | 'taken' | 'updates' | 'settled'
const GROUPS: { id: Group; label: string; means: (it: string) => string; none: (it: string) => string; facts: Facts }[] = [
  { id: 'open', label: 'To decide', facts: { rated: false, when: 'happened' }, none: () => 'Nothing is waiting for a decision.',
    means: (it) => `What was found about ${it}, best first. Open one to decide what happens to it.` },
  { id: 'elsewhere', label: 'Handled elsewhere', facts: { rated: false, when: 'happened' }, none: (it) => `Nothing that affects ${it} has to change somewhere else.`,
    means: (it) => `These affect ${it}, but something else has to change, and they are on its list. Nothing to do here.` },
  { id: 'unsure', label: 'Not sure yet', facts: { rated: false, when: 'happened' }, none: () => 'Nothing is waiting for more evidence.',
    means: () => 'Seen too little, or too long ago, to ask anyone about. Nothing to do: one comes back to To decide when it is seen again.' },
  { id: 'taken', label: 'Taken up', facts: { rated: false, when: 'happened' }, none: () => 'Nothing has been taken up yet.',
    means: () => 'On the task list, or with an agent. When its task ends, say here what came of it.' },
  { id: 'updates', label: 'Updates', facts: { rated: false, when: 'happened' }, none: () => 'No updates drafted yet.',
    means: () => 'Updates and people’s pages it drafted. Nobody else has been sent these.' },
  { id: 'settled', label: 'Settled', facts: { rated: false, when: 'closed' }, none: () => 'Nothing is settled yet.',
    means: () => 'Done, or let go.' },
]
const groupIn = (o: BrainOutput, here: string): Group => {
  const status = statusOf(o)
  if (status !== 'open' && status !== 'accepted') return 'settled'
  if (isReading(o)) return 'updates'
  if (handledIn(o, here)) return 'elsewhere'
  return status === 'accepted' ? 'taken' : isUnsure(o) ? 'unsure' : 'open'
}

/** Whether `here` is what the finding was seen on, so that taking it back puts it on this list. */
const isAbout = (o: BrainOutput, here: string) =>
  `${o.subject_type}:${o.subject}` === here || (o.subject_type === 'group' && here.startsWith('project:'))

export function LearnedList({ here, it, live, loadClosed, reload, hideWhenEmpty = false, openMeans, updateAction, onTask, partOf }: {
  /** The thing, as a finding names it: `project:<id>`, `product:<slug>`, `agent:<slug>`. */
  here: string
  /** What the page calls it: "this project". */
  it: string
  live: BrainOutput[]
  loadClosed: () => Promise<BrainOutput[]>
  reload: () => void
  /** Show nothing at all while there is nothing to decide and nothing else either. */
  hideWhenEmpty?: boolean
  openMeans?: string
  updateAction?: (o: BrainOutput, settle: (why: string) => void) => ReactNode
  /** One of them became a task. */
  onTask?: () => void
  /** The part of the thing a finding is about; the list is then split by it. */
  partOf?: (o: BrainOutput) => string
}): JSX.Element | null {
  const groupOf = (o: BrainOutput) => groupIn(o, here)
  const [params, setParams] = useSearchParams()
  const asked = Number(params.get('finding')) || 0
  const wanted = GROUPS.find((g) => g.id === params.get('group'))?.id
  // What was changed here since the page read it, so a row moves at once.
  const [changed, setChanged] = useState<Map<number, BrainOutput>>(new Map())
  const [undo, setUndo] = useState<{ was: BrainOutput; now: BrainOutput } | null>(null)
  const [openId, setOpenId] = useState(asked)
  const [busy, setBusy] = useState(0)
  const [error, setError] = useState('')
  const [whole, setWhole] = useState<ReadonlySet<string>>(new Set())
  const linked = live.find((o) => o.id === asked)
  const group = wanted ?? (linked ? groupOf(linked) : 'open')
  const settled = useLoad(() => (group === 'settled' ? loadClosed() : Promise.resolve([])),
    [here, group === 'settled'], { keepData: true })

  const byId = new Map<number, BrainOutput>()
  for (const o of [...live, ...(settled.data ?? [])]) byId.set(o.id, o)
  for (const [id, o] of changed) byId.set(id, o)
  const rows = [...byId.values()]
  if (rows.length === 0 && group === 'open' && hideWhenEmpty) return null

  const change = (now: BrainOutput) => {
    const was = byId.get(now.id)
    setChanged((m) => new Map(m).set(now.id, now))
    if (was && groupOf(was) !== groupOf(now)) {
      setOpenId(0)
      setUndo(groupOf(now) === 'settled' ? { was, now } : null)
    }
    if (now.task && !was?.task) onTask?.()
    reload()
  }
  const act = async (id: number, what: () => Promise<BrainOutput>) => {
    setBusy(id)
    setError('')
    try {
      change(await what())
    } catch (e) {
      setError(errorText(e, 'Could not do that'))
    } finally {
      setBusy(0)
    }
  }
  const of = GROUPS.find((g) => g.id === group)!
  const list = rows.filter((o) => groupOf(o) === group)
  if (group === 'updates' || group === 'settled') {
    const at = (o: BrainOutput) => (group === 'settled' && o.status_at) || o.created_at
    list.sort((a, b) => at(b).localeCompare(at(a)))
  }
  const parts = new Map<string, BrainOutput[]>()
  for (const o of list) {
    const part = partOf?.(o) ?? ''
    parts.set(part, [...(parts.get(part) ?? []), o])
  }
  const most = partOf ? SHOWN_OF_A_PART : SHOWN
  const action = (o: BrainOutput) => {
    const other = handledIn(o, here)
    if (group === 'elsewhere' && other) {
      return (
        <span className="flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
          <Link to={`${other.url}/learning?finding=${o.id}`} className="underline">{other.name}</Link>
          {o.may_set_status && isAbout(o, here) && (
            <Button size="sm" variant="ghost" disabled={busy === o.id} aria-label={`Decide it here: ${o.title}`}
                    onClick={() => void act(o.id, () => setOutputHome(o.workspace, o.id, ''))}>
              Decide it here
            </Button>
          )}
        </span>
      )
    }
    if (o.may_add_task) {
      return (
        <Button size="sm" variant="outline" disabled={busy === o.id} aria-label={`Add to tasks: ${o.title}`}
                onClick={() => void act(o.id, () => addOutputTask(o.workspace, o.id))}>
          Add to tasks
        </Button>
      )
    }
    if (group === 'taken' && o.may_set_status && (o.task?.category === 'completed' || o.task?.category === 'canceled')) {
      const to = o.task.category === 'completed' ? 'done' : 'dismissed'
      return (
        <Button size="sm" variant="outline" disabled={busy === o.id} aria-label={`${to === 'done' ? 'Mark done' : 'Let go'}: ${o.title}`}
                onClick={() => void act(o.id, () => setOutputStatus(o.workspace, o.id, to, `Its task ${o.task?.key} ended`))}>
          {to === 'done' ? 'Mark done' : 'Let go'}
        </Button>
      )
    }
    if (group === 'updates') return updateAction?.(o, (why) => void act(o.id, () => setOutputStatus(o.workspace, o.id, 'done', why)))
    return undefined
  }
  return (
    <section aria-label="What it found" className="mb-10 space-y-3">
      <ViewTabs
        label="What it found"
        tabs={GROUPS.filter((g) => g.id !== 'updates' || updateAction || group === 'updates' || rows.some((o) => groupOf(o) === 'updates')).map((g) => ({ id: g.id, label: g.label,
          count: g.id === 'settled' ? undefined : rows.filter((o) => groupOf(o) === g.id).length || undefined }))}
        value={group}
        onChange={(next: Group) => {
          setWhole(new Set())
          setParams({ group: next })
        }}
      />
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {group === 'settled' && settled.error && <p role="alert" className="text-[12px] text-destructive">{settled.error.message}</p>}
      {group === 'settled' && !settled.data ? <Loading rows={2} /> : list.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">{of.none(it)}</p>
      ) : (
        <>
          <p className="text-[13px] text-muted-foreground">
            {(group === 'open' && openMeans) || of.means(it)}
          </p>
          {[...parts].map(([part, found]) => {
            const shown = whole.has(part) || found.findIndex((o) => o.id === asked) >= most ? found : found.slice(0, most)
            return (
              <section key={part} aria-label={part || undefined} className="space-y-2">
                {part && <h3 className="pt-2 text-[13px] font-semibold text-foreground">{part} <span className="font-normal text-muted-foreground">{found.length}</span></h3>}
                <div className="overflow-hidden rounded-xl border border-border bg-card">
                  <FindingsHead facts={of.facts} choosing={false} />
                  <ul className="divide-y divide-border">
                    {shown.map((o) => (
                      <FindingRow key={o.id} ws={o.workspace} o={o} open={openId === o.id} facts={of.facts} choosing={false}
                                  onError={setError} onChange={change} onToggle={() => setOpenId(openId === o.id ? 0 : o.id)}
                                  action={action(o)} />
                    ))}
                  </ul>
                </div>
                {shown.length < found.length && (
                  <Button size="sm" variant="ghost" aria-label={part ? `Show all ${found.length} in ${part}` : undefined}
                          onClick={() => setWhole(new Set(whole).add(part))}>Show all {found.length}</Button>
                )}
              </section>
            )
          })}
        </>
      )}
      {undo && (
        <UndoBar busy={busy !== 0} onClose={() => setUndo(null)}
                 onUndo={() => void act(undo.was.id, () => setOutputStatus(undo.was.workspace, undo.was.id, statusOf(undo.was) as BrainOutputStatus))}>
          {`${statusOf(undo.now) === 'done' ? 'Done' : 'Let go'}: ${undo.now.title}`}
        </UndoBar>
      )}
    </section>
  )
}

