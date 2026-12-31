// A project's Learning tab: what Canopy Brain found in the conversations about it. What to take on or let go comes
// first, best first, and one tap puts it on the project's task list; then what was taken up, the updates it drafted and
// what is settled. Under them, what it reads: turning it on, running it now, the words that mark a conversation as this
// project's, and the ones canopy was not sure about. The server decides who may do each (`apps/brain/api_project.py`).
import { useState, type FormEvent, type JSX } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Button, Input, Loading, Switch, buttonVariants } from 'canopy-ui/ui'

import {
  addOutputTask, addTarget, listProjectFindings, listUnsureSessions, runTargetNow, setOutputHome, setOutputStatus,
  setProjectLearningAudience, setProjectNames, type BrainOutput, type BrainOutputStatus, type ProjectLearning,
} from '@/api/brain'
import { declareMySessionProject } from '@/api/learning'
import { errorText } from '@/api/problem'
import { SettingRow } from '@/components/objectPage/SettingRow'
import { Section } from '@/components/objectPage/settingsLayout'
import { ViewTabs } from '@/components/objectPage/ObjectTabs'
import { useAgentName } from '@/components/people/ActorChip'
import { UndoBar } from '@/components/UndoBar'
import { useLoad } from '@/hooks/useLoad'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'
import { FindingRow, FindingsHead, statusOf, str, type Facts } from '@/pages/BrainFinding'
import { PostUpdateDialog } from './ProjectUpdates'
import { projectPath, useProject } from './projectContext'
import { handledIn, isReading, isUnsure } from './useProjectLearning'

const LEARNER = 'project-learning'
const JUDGE = 'project-link-judge'
/** When each runs, once a day: which conversations are the project's is settled first, then those are read. */
const DAILY = { [JUDGE]: '0 5 * * *', [LEARNER]: '0 6 * * *' }
const TOP = 3
const SHOWN = 10

type Group = 'open' | 'elsewhere' | 'unsure' | 'taken' | 'updates' | 'settled'
const GROUPS: { id: Group; label: string; means: string; none: string; facts: Facts }[] = [
  { id: 'open', label: 'To decide', facts: { rated: false, when: 'happened' }, none: 'Nothing is waiting for a decision.',
    means: 'Next steps, risks and ideas from the conversations about this project, best first. Add one to the tasks, where everyone who sees the project reads its title, or open it to let it go.' },
  { id: 'elsewhere', label: 'Handled elsewhere', facts: { rated: false, when: 'happened' }, none: 'Nothing that affects this project is waiting on another one.',
    means: 'These affect this project, but the fix belongs to another one, whose people decide. Nothing to do here.' },
  { id: 'unsure', label: 'Not sure yet', facts: { rated: false, when: 'happened' }, none: 'Nothing is waiting for more evidence.',
    means: 'Seen too little, or too long ago, to ask anyone about. Nothing to do: one comes back to To decide when it is seen again.' },
  { id: 'taken', label: 'Taken up', facts: { rated: false, when: 'happened' }, none: 'Nothing has been taken up yet.',
    means: 'On the task list, or with an agent. When its task ends, say here what came of it.' },
  { id: 'updates', label: 'Updates', facts: { rated: false, when: 'happened' }, none: 'No updates drafted yet.',
    means: 'Updates and people’s pages it drafted. Nobody else has been sent these.' },
  { id: 'settled', label: 'Settled', facts: { rated: false, when: 'closed' }, none: 'Nothing is settled yet.',
    means: 'Done, or let go.' },
]
const groupIn = (o: BrainOutput, workspace: string, handle: string): Group => {
  const status = statusOf(o)
  if (status !== 'open' && status !== 'accepted') return 'settled'
  if (isReading(o)) return 'updates'
  if (handledIn(o, workspace, handle)) return 'elsewhere'
  return status === 'accepted' ? 'taken' : isUnsure(o) ? 'unsure' : 'open'
}

const many = (n: number, one: string) => `${n} ${one}${n === 1 ? '' : 's'}`

export function ProjectLearningTab(): JSX.Element {
  const { learning } = useProject()
  if (learning.loading) return <Loading rows={5} />
  return (
    <>
      {learning.error && <p role="alert" className="mb-4 text-[13px] text-destructive">{learning.error}</p>}
      {learning.setup && <Reader setup={learning.setup} />}
      <Found />
      {learning.setup && <Reads setup={learning.setup} />}
    </>
  )
}

/** Its own reader: the target that reads this one project. */
const ownReader = (setup: ProjectLearning) => setup.targets.find((t) => t.learner === LEARNER && t.project === setup.project)

/** Whether it is being read, by whom and when; or the one button that starts it. */
function Reader({ setup }: { setup: ProjectLearning }): JSX.Element {
  const { workspace, handle, lead, learning } = useProject()
  const nameOf = useAgentName(workspace)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const [failed, setFailed] = useState('')
  const reader = ownReader(setup)
  const operators = setup.learners.find((l) => l.slug === LEARNER && l.enabled)?.operators ?? []
  const [chosen, setChosen] = useState('')
  const operator = chosen || (operators.includes(lead) ? lead : operators[0] ?? '')
  const act = async (what: () => Promise<string>) => {
    setBusy(true)
    setNote('')
    setFailed('')
    try {
      setNote(await what())
    } catch (e) {
      setFailed(errorText(e, 'Could not do that'))
    } finally {
      setBusy(false)
      learning.reload()
    }
  }
  const turnOn = () => act(async () => {
    const judge = setup.learners.find((l) => l.slug === JUDGE && l.enabled)
    if (judge?.operators.includes(operator) && !setup.targets.some((t) => t.learner === JUDGE && t.project === setup.project)) {
      await addTarget(workspace, targetIn(workspace, handle, JUDGE, operator))
    }
    await addTarget(workspace, targetIn(workspace, handle, LEARNER, operator))
    return `${nameOf(operator)} will read this project every morning.`
      + (setup.sessions.eligible === 0 ? ` There is nothing it may read yet: ${whyNothing(setup)}` : '')
  })
  const said = (
    <>
      {note && <p role="status" className="mt-2 text-[12px] text-muted-foreground">{note}</p>}
      {failed && <p role="alert" className="mt-2 text-[12px] text-destructive">{failed}</p>}
    </>
  )

  if (reader) {
    const last = reader.last_run
    const { eligible, core } = setup.sessions
    return (
      <div className="mb-6" data-testid="learning-reader">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-[13px] text-muted-foreground">
          <p className="min-w-0 flex-1">
            {nameOf(reader.agent)} reads the conversations about this project{reader.enabled ? '' : ' (paused)'}: {eligible} of {many(core, 'conversation')} so far.
            {' '}{last ? `Last read ${relativeAge(last.created_at, new Date(), { seconds: false })}.` : 'Not read yet.'}
            {' '}{reader.due > 0 ? `${many(reader.due, 'conversation')} to read next.` : last && 'Nothing new since.'}
          </p>
          {reader.can_manage && reader.due > 0 && (
            <Button size="sm" variant="outline" disabled={busy || Boolean(reader.why_not)}
                    onClick={() => void act(async () => {
                      await runTargetNow(workspace, reader.id)
                      return 'Reading now. What it finds shows here in a few minutes.'
                    })}>
              Read now
            </Button>
          )}
        </div>
        {reader.why_not && <p className="mt-1 text-[12px] text-warning">It cannot run now: {reader.why_not}.</p>}
        {said}
      </div>
    )
  }
  const cannot = !setup.learning_reads ? 'Learning is off in this workspace. Its owners and admins turn it on.'
    : operators.length === 0 ? 'No agent here can read projects yet. The workspace’s owners and admins choose one.'
      : !setup.can_manage ? 'The project’s lead and admins can turn it on.' : ''
  return (
    <div className="mb-8 rounded-xl border border-border bg-card p-4" data-testid="learning-off">
      <h2 className="text-[15px] font-semibold text-foreground">Canopy Brain is not reading this project</h2>
      <p className="mt-1 max-w-2xl text-[13px] text-muted-foreground">
        Turned on, an agent reads the conversations about this project each morning and lists next steps, risks, ideas and a
        draft update here. It reads only conversations where everyone agreed to it, and it sends nothing to anyone.
      </p>
      {cannot ? <p className="mt-3 text-[13px] text-foreground">{cannot}</p> : (
        <div className="mt-3 flex flex-wrap items-center gap-2 text-[13px]">
          <Button size="sm" disabled={busy} onClick={() => void turnOn()}>{busy ? 'Turning on…' : 'Turn on'}</Button>
          {operators.length > 1 && (
            <label className="flex items-center gap-2 text-muted-foreground">
              read by
              <select aria-label="Agent that reads it" value={operator} disabled={busy} onChange={(e) => setChosen(e.target.value)}>
                {operators.map((a) => <option key={a} value={a}>{nameOf(a)}</option>)}
              </select>
            </label>
          )}
        </div>
      )}
      {said}
    </div>
  )
}

const targetIn = (workspace: string, project: string, learner: typeof JUDGE | typeof LEARNER, operator: string) => ({
  learner, workspace, project, operator, cron: DAILY[learner], timezone: 'UTC', group: '', about_agent: '', about_person: '',
})

/** What it found, by what is left to do with it. */
function Found(): JSX.Element | null {
  const { detail, workspace, handle, learning, reload } = useProject()
  const groupOf = (o: BrainOutput) => groupIn(o, workspace, handle)
  const [params, setParams] = useSearchParams()
  const asked = Number(params.get('finding')) || 0
  const wanted = GROUPS.find((g) => g.id === params.get('group'))?.id
  // What was changed here since the page read it, so a row moves at once.
  const [changed, setChanged] = useState<Map<number, BrainOutput>>(new Map())
  const [undo, setUndo] = useState<{ was: BrainOutput; now: BrainOutput } | null>(null)
  const [openId, setOpenId] = useState(asked)
  const [all, setAll] = useState(false)
  const [busy, setBusy] = useState(0)
  const [error, setError] = useState('')
  const [posting, setPosting] = useState<BrainOutput | null>(null)
  const linked = learning.live.find((o) => o.id === asked)
  const group = wanted ?? (linked ? groupOf(linked) : 'open')
  const settled = useLoad(() => (group === 'settled' ? listProjectFindings(workspace, handle, 'closed') : Promise.resolve([])),
    [workspace, handle, group === 'settled'], { keepData: true })

  const byId = new Map<number, BrainOutput>()
  for (const o of [...learning.live, ...(settled.data ?? [])]) byId.set(o.id, o)
  for (const [id, o] of changed) byId.set(id, o)
  const rows = [...byId.values()]
  if (rows.length === 0 && group === 'open' && !(learning.setup && ownReader(learning.setup))) return null

  const change = (now: BrainOutput) => {
    const was = byId.get(now.id)
    setChanged((m) => new Map(m).set(now.id, now))
    if (was && groupOf(was) !== groupOf(now)) {
      setOpenId(0)
      setUndo(groupOf(now) === 'settled' ? { was, now } : null)
    }
    if (now.task && !was?.task) reload()                       // the task counts of the page moved
    learning.reload()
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
  const whole = all || list.findIndex((o) => o.id === asked) >= SHOWN
  const shown = whole ? list : list.slice(0, SHOWN)
  const action = (o: BrainOutput) => {
    const other = handledIn(o, workspace, handle)
    if (group === 'elsewhere' && other) {
      return (
        <span className="flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
          <Link to={`${projectPath(other.workspace, other.handle, 'learning')}?finding=${o.id}`} className="underline">{other.name}</Link>
          {o.may_set_status && (
            <Button size="sm" variant="ghost" disabled={busy === o.id} aria-label={`Decide it here: ${o.title}`}
                    onClick={() => void act(o.id, () => setOutputHome(workspace, o.id, ''))}>
              Decide it here
            </Button>
          )}
        </span>
      )
    }
    if (o.may_add_task) {
      return (
        <Button size="sm" variant="outline" disabled={busy === o.id} aria-label={`Add to tasks: ${o.title}`}
                onClick={() => void act(o.id, () => addOutputTask(workspace, o.id))}>
          Add to tasks
        </Button>
      )
    }
    if (group === 'taken' && o.may_set_status && (o.task?.category === 'completed' || o.task?.category === 'canceled')) {
      const to = o.task.category === 'completed' ? 'done' : 'dismissed'
      return (
        <Button size="sm" variant="outline" disabled={busy === o.id} aria-label={`${to === 'done' ? 'Mark done' : 'Let go'}: ${o.title}`}
                onClick={() => void act(o.id, () => setOutputStatus(workspace, o.id, to, `Its task ${o.task?.key} ended`))}>
          {to === 'done' ? 'Mark done' : 'Let go'}
        </Button>
      )
    }
    if (group === 'updates' && o.kind === 'update_draft' && o.may_set_status && detail.may_edit && str(o.body?.summary)) {
      return <Button size="sm" variant="outline" aria-label={`Post: ${o.title}`} onClick={() => setPosting(o)}>Edit and post</Button>
    }
    return undefined
  }
  return (
    <section aria-label="What it found" className="mb-10 space-y-3">
      <ViewTabs
        label="What it found"
        tabs={GROUPS.map((g) => ({ id: g.id, label: g.label,
          count: g.id === 'settled' ? undefined : rows.filter((o) => groupOf(o) === g.id).length || undefined }))}
        value={group}
        onChange={(next: Group) => {
          setAll(false)
          setParams({ group: next })
        }}
      />
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {group === 'settled' && settled.error && <p role="alert" className="text-[12px] text-destructive">{settled.error.message}</p>}
      {group === 'settled' && !settled.data ? <Loading rows={2} /> : list.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">{of.none}</p>
      ) : (
        <>
          <p className="text-[13px] text-muted-foreground">
            {detail.kind === 'specialty' && group === 'open'
              ? 'Problems and ideas from conversations that used this specialty, best first. Open one to decide what happens to it.'
              : of.means}
          </p>
          <div className="overflow-hidden rounded-xl border border-border bg-card">
            <FindingsHead facts={of.facts} choosing={false} />
            <ul className="divide-y divide-border">
              {shown.map((o) => (
                <FindingRow key={o.id} ws={workspace} o={o} open={openId === o.id} facts={of.facts} choosing={false}
                            onError={setError} onChange={change} onToggle={() => setOpenId(openId === o.id ? 0 : o.id)}
                            action={action(o)} />
              ))}
            </ul>
          </div>
          {shown.length < list.length && (
            <Button size="sm" variant="ghost" onClick={() => setAll(true)}>Show all {list.length}</Button>
          )}
        </>
      )}
      {undo && (
        <UndoBar busy={busy !== 0} onClose={() => setUndo(null)}
                 onUndo={() => void act(undo.was.id, () => setOutputStatus(workspace, undo.was.id, statusOf(undo.was) as BrainOutputStatus))}>
          {`${statusOf(undo.now) === 'done' ? 'Done' : 'Let go'}: ${undo.now.title}`}
        </UndoBar>
      )}
      {posting && (
        <PostUpdateDialog key={posting.id} open onOpenChange={(on) => { if (!on) setPosting(null) }} workspace={workspace}
                          handle={handle} draft={str(posting.body?.summary)}
                          onPosted={() => {
                            void act(posting.id, () => setOutputStatus(workspace, posting.id, 'done', 'Posted as an update'))
                            reload()
                          }} />
      )}
    </section>
  )
}

/** What it reads and why not more, and what its people may change about that. */
function Reads({ setup }: { setup: ProjectLearning }): JSX.Element {
  const { workspace, handle, learning } = useProject()
  const { core, adjacent, candidate, eligible, blocked } = setup.sessions
  const saved = setup.names ?? []
  const [names, setNames] = useState(saved.join(', '))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const save = async (what: () => Promise<unknown>) => {
    setBusy(true)
    setError('')
    try {
      await what()
      learning.reload()
    } catch (e) {
      setError(errorText(e, 'Could not save'))
    } finally {
      setBusy(false)
    }
  }
  const wanted = names.split(',').map((n) => n.trim()).filter(Boolean)
  const same = wanted.join(',').toLowerCase() === saved.join(',').toLowerCase()
  return (
    <Section id="project-reads" title="What it reads"
             description={`${eligible} of the ${many(core, 'conversation')} about this project.${adjacent ? ` ${adjacent} more only touch it and are not read.` : ''}`}>
      {blocked.length > 0 && (
        <ul className="mb-4 space-y-0.5 text-[13px] text-muted-foreground">
          {blocked.map((b) => <li key={b.reason}>{many(b.sessions, 'conversation')} not read: {b.explanation}.</li>)}
        </ul>
      )}
      {candidate > 0 && <Unsure count={candidate} />}
      {setup.can_manage && (
        <div className="divide-y divide-border">
          <form className="flex flex-col gap-1.5 pb-3" onSubmit={(e: FormEvent) => {
            e.preventDefault()
            void save(() => setProjectNames(workspace, handle, wanted))
          }}>
            <label htmlFor="learning-names" className="text-[13px] font-medium text-foreground">What people call it</label>
            <span id="learning-names-help" className="text-[12px] text-muted-foreground">
              A conversation with one of these in its title may be about this project. Separate them with commas.
            </span>
            <span className="flex gap-2">
              <Input id="learning-names" aria-describedby="learning-names-help" value={names} disabled={busy}
                     onChange={(e) => setNames(e.target.value)} className="max-w-md" />
              <Button type="submit" size="sm" variant="outline" disabled={busy || same}>Save</Button>
            </span>
          </form>
          <SettingRow label="Only its people see what is learned"
                      help={setup.people_only ? 'Its lead, the people on it and its agents.' : 'Everyone who can see the project.'}
                      control={<Switch label="Only its people see what is learned" checked={setup.people_only ?? false} disabled={busy}
                                       onCheckedChange={(on) => void save(() => setProjectLearningAudience(workspace, workspace, handle, on))} />} />
        </div>
      )}
      {error && <p role="alert" className="mt-2 text-[12px] text-destructive">{error}</p>}
    </Section>
  )
}

/** The conversations canopy guessed may be about it: whoever was in one says whether it is. */
function Unsure({ count }: { count: number }): JSX.Element {
  const { workspace, handle, learning } = useProject()
  const [open, setOpen] = useState(false)
  const [sorted, setSorted] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState('')
  const { data, error: failed } = useLoad(() => (open ? listUnsureSessions(workspace, handle) : Promise.resolve(null)), [open, workspace, handle])
  const yours = (data ?? []).filter((s) => s.yours && !sorted.has(s.session_id))
  const say = async (id: string, tier: 'core' | 'rejected') => {
    setError('')
    setSorted((s) => new Set(s).add(id))
    try {
      await declareMySessionProject(id, handle, tier)
      learning.reload()
    } catch (e) {
      setSorted((s) => new Set([...s].filter((x) => x !== id)))
      setError(errorText(e, 'Could not save that'))
    }
  }
  return (
    <div className="mb-4 text-[13px]">
      <p className="flex flex-wrap items-center gap-2 text-muted-foreground">
        {many(count, 'conversation')} might be about it. An agent sorts them, or you can sort yours.
        <Button size="xs" variant="outline" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? 'Hide' : 'Sort yours'}</Button>
      </p>
      {(error || failed) && <p role="alert" className="mt-1 text-[12px] text-destructive">{error || failed?.message}</p>}
      {open && !failed && (data === null ? <Loading rows={2} /> : yours.length === 0 ? (
        <p className="mt-2 text-muted-foreground">None of them is yours to sort.</p>
      ) : (
        <ul className="mt-2 divide-y divide-border rounded-lg border border-border bg-card">
          {yours.map((s) => (
            <li key={s.session_id} className="flex flex-wrap items-center gap-2 px-3 py-2">
              <Link to={scopedPath(s.workspace, `/sessions/${s.session_id}`)} className="min-w-0 flex-1 truncate text-foreground hover:underline">
                {s.title || 'Untitled conversation'}
              </Link>
              <Button size="xs" variant="outline" aria-label={`About this project: ${s.title}`} onClick={() => void say(s.session_id, 'core')}>
                About this project
              </Button>
              <Button size="xs" variant="ghost" aria-label={`Not about it: ${s.title}`} onClick={() => void say(s.session_id, 'rejected')}>
                Not about it
              </Button>
            </li>
          ))}
        </ul>
      ))}
    </div>
  )
}

/** Why none of a project's conversations may be read, as the end of a sentence: the server's counts, by reason. */
function whyNothing({ sessions: { core, candidate, blocked } }: ProjectLearning): string {
  if (blocked.length > 0) return `${blocked.map((b) => `${many(b.sessions, 'conversation')} not read: ${b.explanation}`).join('; ')}.`
  if (core > 0) return `none of the ${many(core, 'conversation')} about this project.`
  return candidate > 0 ? `${many(candidate, 'conversation')} might be about this project, and nobody has said so yet.`
    : 'no conversation is known to be about this project.'
}

/** How long its reader may go without a run before the overview says what stops it. */
const QUIET_FOR = 7 * 24 * 3600 * 1000

/** On the overview, for those who can change it: it is switched on, and has read nothing for a week because it cannot
 * run or there is nothing it may read. Nothing new since its last run is no trouble, and says nothing. */
export function ReadsNothing(): JSX.Element | null {
  const { workspace, handle, learning: { setup } } = useProject()
  const reader = setup && ownReader(setup)
  if (!reader?.enabled || !setup?.can_manage) return null
  if (!reader.why_not && (setup.sessions.eligible > 0 || reader.due > 0)) return null
  if (Date.now() - Date.parse(reader.last_run?.created_at ?? reader.created_at) < QUIET_FOR) return null
  return (
    <p className="mb-6 rounded-md border border-warning/30 bg-warning/10 p-3 text-[13px] text-foreground" data-testid="reads-nothing">
      Canopy Brain is switched on for this project but {reader.why_not ? `cannot run: ${reader.why_not}.` : `has nothing it may read: ${whyNothing(setup)}`}{' '}
      <Link to={projectPath(workspace, handle, 'learning')} className="underline">See what would change it</Link>
    </p>
  )
}

/** On the overview: the few best things waiting for a decision, with the way to the rest. */
export function LearnedSection(): JSX.Element | null {
  const { workspace, handle, learning } = useProject()
  if (learning.open.length === 0) return null
  const all = projectPath(workspace, handle, 'learning')
  return (
    <Section id="project-learned" title="Found by Canopy Brain"
             description="From the conversations about this project. Nobody has decided on these yet."
             action={<Link to={all} className={buttonVariants({ size: 'sm', variant: 'ghost' })}>All {learning.open.length}</Link>}>
      <ul className="divide-y divide-border rounded-lg border border-border bg-card">
        {learning.open.slice(0, TOP).map((o) => (
          <li key={o.id}>
            <Link to={`${all}?finding=${o.id}`} className="flex min-h-11 items-center gap-3 px-3 py-2 text-[13px] hover:bg-muted/50 sm:min-h-0">
              <span className="w-14 shrink-0 text-[12px] text-muted-foreground">{KIND[o.kind] ?? 'Finding'}</span>
              <span className="line-clamp-2 min-w-0 flex-1 text-foreground">{o.title}</span>
            </Link>
          </li>
        ))}
      </ul>
    </Section>
  )
}

const KIND: Record<string, string> = { task: 'Next step', idea: 'Idea', risk: 'Risk', pattern: 'Pattern', practice: 'Practice' }
