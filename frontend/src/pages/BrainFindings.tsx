import { useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Button, Loading, confirmAction } from 'canopy-ui/ui'

import { askFix, getBrainOutput, getFixPlan, listBrainOutputs, OUTPUTS_READ, type BrainOutput } from '@/api/brain'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { ViewTabs } from '@/components/objectPage/ObjectTabs'
import { useLoad } from '@/hooks/useLoad'
import { FindingRow, lastHappened, plain, repoOf, severityOf, str, whereOf } from './BrainFinding'

// The Findings tab of the brain page: everything learning found, in one group per thing it needs next. The group is the
// server's word (`needs`, `apps/brain/needs.py`) and so is the order (`rank`: how much it matters times how sure learning
// is); this file only says what each group means and lets you narrow it. One finding is `BrainFinding.tsx`. The open ones
// are all read; the closed ones, which only grow, are read when their group is opened. A link to one finding
// (`?finding=<id>`) opens it in the group it is in, however old it is.

type Need = 'answer' | 'start' | 'working' | 'wait' | 'read' | 'closed'
const GROUPS: { id: Need; label: string; means: string; none: string }[] = [
  { id: 'answer', label: 'Questions for you', none: 'No questions are waiting.',
    means: 'What happens next depends on a choice only a person should make, such as who gets access or what a report '
      + 'shows. Each asks one yes-or-no question. Yes starts an agent with your answer; no closes it.' },
  { id: 'start', label: 'Ready to hand off', none: 'Nothing is ready to hand off.',
    means: 'There is nothing to choose: the problem is clear enough for an agent to take on without asking you '
      + 'anything. Pick the ones worth doing and hand them over.' },
  { id: 'working', label: 'Being fixed', none: 'Nothing is being fixed.',
    means: 'Someone took these up. Each links to the conversation where the work is, when you can read it.' },
  { id: 'wait', label: 'Not sure yet', none: 'Nothing is waiting for more evidence.',
    means: 'Learning is less than 50% sure, has not rated it, or has not seen it lately. You can leave these: one moves '
      + 'up when it happens again and learning is surer.' },
  { id: 'read', label: 'Updates', none: 'No updates to read.',
    means: 'Project updates and people’s pages that learning drafted. There is nothing to fix.' },
  { id: 'closed', label: 'Closed', none: 'Nothing is closed yet.', means: 'Fixed, or judged not worth fixing. The newest first.' },
]
/** How many a group shows before "Show all". */
const TOP = 10
/** How many are handed over at once: each is a conversation of its own to follow. */
const HAND_OVER_MOST = 10

const needOf = (o: BrainOutput): Need => (o.needs || 'wait') as Need
const at = (when: string | null | undefined) => (when ? Date.parse(when) : 0)
/** A group's order: the server's rank, except where what is newest matters more. */
const ORDER: Partial<Record<Need, (a: BrainOutput, b: BrainOutput) => number>> = {
  read: (a, b) => at(b.created_at) - at(a.created_at),
  closed: (a, b) => at(b.status_at ?? b.created_at) - at(a.status_at ?? a.created_at),
}
const byRank = (a: BrainOutput, b: BrainOutput) => (b.rank ?? 0) - (a.rank ?? 0) || at(lastHappened(b)) - at(lastHappened(a))

type Filters = { about: string; severity: string; repo: string; q: string }
const ANY = ''
/** The "About" choice for what is about canopy as a whole, which has no name of its own. */
const CANOPY = 'Canopy itself'
const aboutOf = (o: BrainOutput) => o.about || CANOPY

function matches(o: BrainOutput, f: Filters, skip?: keyof Filters): boolean {
  if (skip !== 'about' && f.about !== ANY && aboutOf(o) !== f.about) return false
  if (skip !== 'severity' && f.severity !== ANY && severityOf(o) !== f.severity) return false
  if (skip !== 'repo' && f.repo !== ANY && repoOf(o) !== f.repo) return false
  const words = f.q.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const said = [o.title, o.judgment?.question, o.body?.what_happened, o.body?.summary, o.body?.suggested_fix].map(str)
  const text = [...said, whereOf(o), aboutOf(o)].join(' ').toLowerCase()
  return words.every((w) => text.includes(w))
}

export function Findings({ ws }: { ws: string }): JSX.Element {
  const [search, setSearch] = useSearchParams()
  const asked = Number(search.get('finding')) || 0
  const live = useLoad(() => listBrainOutputs(ws, 'live'), [ws])
  // The one a link names, read by itself: it may be closed, or older than any list goes back.
  const linked = useLoad(() => (asked ? getBrainOutput(ws, asked).catch(() => null) : Promise.resolve(null)), [ws, asked])
  const named = GROUPS.find((g) => g.id === search.get('group'))?.id
  const group: Need = named ?? (linked.data ? needOf(linked.data) : 'answer')
  const closed = useLoad(() => (group === 'closed' ? listBrainOutputs(ws, 'closed') : Promise.resolve(null)), [ws, group === 'closed'],
    { keepData: true })
  // What was changed here since it was read. One stays in the group it was changed in until another group is opened, so
  // what happened to it is there to see.
  const [changed, setChanged] = useState<Map<number, { now: BrainOutput; stays: Need }>>(new Map())
  const rows = useMemo(() => {
    const byId = new Map<number, BrainOutput>()
    for (const o of [...(live.data ?? []), ...(closed.data ?? []), ...(linked.data ? [linked.data] : [])]) byId.set(o.id, o)
    for (const [id, c] of changed) byId.set(id, c.now)
    return [...byId.values()].filter((o) => o.status !== 'duplicate')
  }, [live.data, closed.data, linked.data, changed])
  const choose = (next: Need) => {
    setChanged((m) => new Map([...m].map(([id, c]) => [id, { ...c, stays: needOf(c.now) }])))
    setSearch({ tab: 'findings', group: next })
  }

  if (!live.data) return live.error ? <Failed words={live.error.message} /> : <Loading rows={2} />
  if (asked && linked.loading) return <Loading rows={2} />
  const tabs = GROUPS.map((g) => ({ id: g.id, label: g.label,
    count: g.id === 'closed' ? undefined : rows.filter((o) => needOf(o) === g.id).length }))
  return (
    <section className="space-y-3" aria-label="Findings">
      {asked > 0 && !linked.data && (
        <p className="text-xs text-muted-foreground" role="status">The finding this link names is not one you can see here.</p>
      )}
      <ViewTabs label="What it needs" tabs={tabs} value={group} onChange={choose} className="mb-3" />
      {group === 'closed' && !closed.data ? (closed.error ? <Failed words={closed.error.message} /> : <Loading rows={2} />) : (
        <Group key={group} ws={ws} group={GROUPS.find((g) => g.id === group)!} asked={asked}
               rows={rows.filter((o) => (changed.get(o.id)?.stays ?? needOf(o)) === group)}
               cut={group === 'closed' && (closed.data?.length ?? 0) >= OUTPUTS_READ}
               onChange={(now) => setChanged((m) => new Map(m).set(now.id, { now, stays: group }))} />
      )}
    </section>
  )
}

const Failed = ({ words }: { words: string }) => <p className="text-xs text-destructive" role="alert">{words}</p>

/** One group: what it means, the filters over it, its best first, and handing several over where that makes sense. */
function Group({ ws, group, rows, asked, cut, onChange }: {
  ws: string; group: (typeof GROUPS)[number]; rows: BrainOutput[]; asked: number; cut: boolean
  onChange: (o: BrainOutput) => void
}): JSX.Element {
  const [filters, setFilters] = useState<Filters>({ about: ANY, severity: ANY, repo: ANY, q: '' })
  const [openId, setOpenId] = useState(asked)
  const [all, setAll] = useState(false)
  const [picked, setPicked] = useState<ReadonlySet<number>>(new Set())
  const [error, setError] = useState('')
  // The one a link names is brought into view, once: it can be far down its group.
  const top = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (asked) top.current?.querySelector('[aria-expanded="true"]')?.scrollIntoView?.({ block: 'center' })
  }, [asked])
  const shown = rows.filter((o) => matches(o, filters)).sort(ORDER[group.id] ?? byRank)
  const whole = all || shown.findIndex((o) => o.id === asked) >= TOP
  const list = whole ? shown : shown.slice(0, TOP)
  const mayPick = (o: BrainOutput) => group.id === 'start' && o.status === 'open' && Boolean(o.may_request_fix)
  // Only what is on screen is handed over: a filter that hides a chosen one takes it out.
  const chosen = list.filter((o) => picked.has(o.id) && mayPick(o))
  const pick = (id: number, on: boolean) => setPicked((p) => {
    const next = new Set(p)
    if (on) next.add(id)
    else next.delete(id)
    return next
  })
  const set = (k: keyof Filters) => (v: string) => setFilters((f) => ({ ...f, [k]: v }))
  /** The choices of one filter, each counted under the others; none when there is nothing to choose between. */
  const choices = (k: 'about' | 'severity' | 'repo', of: (o: BrainOutput) => string, any: string, word = (v: string) => v) => {
    const counts = new Map<string, number>()
    for (const o of rows) if (of(o)) counts.set(of(o), counts.get(of(o)) ?? 0)
    const under = rows.filter((o) => matches(o, filters, k))
    for (const o of under) if (of(o)) counts.set(of(o), (counts.get(of(o)) ?? 0) + 1)
    if (counts.size < 2 && filters[k] === ANY) return null
    return [[ANY, `${any} (${under.length})`],
      ...[...counts].sort(([a], [b]) => a.localeCompare(b)).map(([v, n]) => [v, `${word(v)} (${n})`])] as [string, string][]
  }
  const [about, severity, repo] = [choices('about', aboutOf, 'Anything'), choices('severity', severityOf, 'Any', plain),
    choices('repo', repoOf, 'Anywhere')]

  return (
    <div ref={top} className="space-y-3">
      <p className="max-w-3xl text-[13px] text-foreground-secondary">{group.means}</p>
      {error && <Failed words={error} />}
      {rows.length === 0 ? <p className="text-[13px] text-muted-foreground">{group.none}</p> : (
        <>
          <div role="search" aria-label="Filter findings" className="flex flex-wrap items-end gap-2">
            <label className="flex w-full flex-col gap-0.5 text-xs text-muted-foreground sm:w-auto sm:min-w-[12rem] sm:flex-1">
              Search
              <input type="search" value={filters.q} onChange={(e) => set('q')(e.target.value)} placeholder="Words in a finding" />
            </label>
            {about && <Select label="About" value={filters.about} onChange={set('about')} options={about} />}
            {severity && <Select label="Severity" value={filters.severity} onChange={set('severity')} options={severity} />}
            {repo && <Select label="Fix belongs in" value={filters.repo} onChange={set('repo')} options={repo} />}
          </div>
          {chosen.length > 0 && (
            <HandOver ws={ws} chosen={chosen} onChange={onChange} onError={setError} onDone={() => setPicked(new Set())} />
          )}
          {list.length === 0 ? <p className="text-[13px] text-muted-foreground">None match these filters.</p> : (
            <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
              {list.map((o) => (
                <FindingRow key={o.id} ws={ws} o={o} open={openId === o.id} onError={setError} onChange={onChange}
                            onToggle={() => setOpenId(openId === o.id ? 0 : o.id)}
                            pick={mayPick(o) ? { on: picked.has(o.id), set: (on) => pick(o.id, on) } : undefined} />
              ))}
            </ul>
          )}
          <p className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground" role="status">
            {!whole && shown.length > TOP && `The top ${TOP} of ${shown.length}, by how much each matters and how sure learning is.`}
            {!whole && shown.length > TOP && (
              <Button variant="link" size="inline" onClick={() => setAll(true)}>Show all {shown.length}</Button>
            )}
            {cut && `Only the newest ${OUTPUTS_READ} are listed.`}
          </p>
        </>
      )}
    </div>
  )
}

/** Handing the chosen findings to one agent: a conversation for each, after saying so. */
function HandOver({ ws, chosen, onChange, onError, onDone }: {
  ws: string; chosen: BrainOutput[]; onChange: (o: BrainOutput) => void; onError: (e: string) => void; onDone: () => void
}): JSX.Element {
  const [agent, setAgent] = useState('')
  const [busy, setBusy] = useState(false)
  // Who may be asked, read from the first: every finding of a page is of one organisation, and the server checks each.
  const plan = useLoad(() => getFixPlan(ws, chosen[0].id), [ws, chosen[0].id], { keepData: true })
  const slug = agent || plan.data?.agent?.slug || ''
  const name = plan.data?.agents?.find((a) => a.slug === slug)?.name ?? ''
  const n = chosen.length
  const go = async () => {
    const yes = await confirmAction({
      title: `Hand ${n === 1 ? 'this finding' : `these ${n} findings`} to ${name}?`, action: 'Hand over',
      body: `Starts ${n === 1 ? 'a conversation' : `${n} conversations, one for each`}. ${name} fixes it where it belongs, opens a `
        + 'pull request and merges it by that repo’s rules. Each shows as Being fixed.',
    })
    if (!yes) return
    setBusy(true)
    onError('')
    const failed: string[] = []
    for (const o of chosen) {
      try {
        onChange((await askFix(ws, o.id, { agent: slug })).output as BrainOutput)
      } catch (e) {
        failed.push(`${o.title}: ${e instanceof Error ? e.message : 'could not be handed over'}`)
      }
    }
    setBusy(false)
    if (failed.length > 0) onError(`${n - failed.length} handed over. Not handed over: ${failed.join('; ')}`)
    onDone()
  }
  return (
    <div role="group" aria-label="Hand over the chosen findings"
         className="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card px-4 py-3 text-[13px]">
      <span className="text-foreground">{n} chosen</span>
      <AgentPicker agents={plan.data?.agents ?? []} value={slug} onChange={setAgent} disabled={busy} label="Agent to hand them to"
                   empty={plan.loading ? 'Finding who you can ask…' : plan.error?.message ?? 'No agent here answers you.'} />
      <Button size="sm" disabled={busy || !name || n > HAND_OVER_MOST} onClick={() => void go()}>
        {busy ? 'Handing over…' : `Hand over ${n}`}
      </Button>
      <Button size="sm" variant="outline" disabled={busy} onClick={onDone}>Clear</Button>
      {n > HAND_OVER_MOST && <span className="text-xs text-muted-foreground">At most {HAND_OVER_MOST} at a time.</span>}
    </div>
  )
}

function Select({ label, value, onChange, options }: {
  label: string; value: string; onChange: (v: string) => void; options: [string, string][]
}): JSX.Element {
  return (
    <label className="flex min-w-0 flex-[1_1_40%] flex-col gap-0.5 text-xs text-muted-foreground sm:flex-none">
      {label}
      <select value={value} onChange={(e) => onChange(e.target.value)} className="sm:max-w-44">
        {options.map(([v, text]) => <option key={v || '-'} value={v}>{text}</option>)}
      </select>
    </label>
  )
}
