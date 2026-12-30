import { useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Button, Loading, confirmAction } from 'canopy-ui/ui'

import {
  askFix, getBrainOutput, getFixPlan, listBrainOutputs, OUTPUTS_READ, setOutputStatus, type BrainOutput,
  type BrainOutputStatus,
} from '@/api/brain'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { FilterBar, FilterSelect } from '@/components/FilterBar'
import { ViewTabs } from '@/components/objectPage/ObjectTabs'
import { UndoBar } from '@/components/UndoBar'
import { useLoad } from '@/hooks/useLoad'
import {
  FindingRow, FindingsHead, lastHappened, mergedIds, plain, repoOf, statusOf, str, surenessOf, whereOf, type Facts,
} from './BrainFinding'

// The findings of the brain page. "Your answer" is what only a person can decide, and "Ready to hand off" what an agent
// can do once asked: apart, so the few that wait for a person are not lost among the many that do not. The order is the server's (`rank`, `apps/brain/review.py`: impact, times how sure
// learning is, times how recently it happened), and each row shows those three. The groups after them are what can be
// left alone; which group one is in comes from the server too (`needs`, `apps/brain/needs.py`). Deciding one takes it off the
// list, with an Undo; handing one over leaves it, with the link to its conversation. One finding is `BrainFinding.tsx`.
// The open ones are all read; the fixed and closed ones, which only grow, are read when a group of them is opened. A link to one
// finding (`?finding=<id>`) opens it in the group it is in, however old it is.

type Need = 'answer' | 'start' | 'working' | 'watch' | 'wait' | 'read' | 'closed'
const BY_IMPACT: Facts = { rated: true, when: 'happened' }
const GROUPS: { id: Need; label: string; means: string; none: string; facts: Facts }[] = [
  { id: 'answer', label: 'Your answer', none: 'Nothing needs your answer.', facts: BY_IMPACT,
    means: 'Only a person can decide these. Best first: by impact, how sure learning is, and how recently it happened.' },
  { id: 'start', label: 'Ready to hand off', none: 'Nothing is ready to hand off.', facts: BY_IMPACT,
    means: 'Nothing left to choose: ask an agent to fix them. Best first.' },
  { id: 'working', label: 'Being fixed', none: 'Nothing is being fixed.', facts: BY_IMPACT,
    means: 'An agent or a person has these.' },
  { id: 'watch', label: 'Fixed, watching', none: 'No fix is waiting to be proven.', facts: { rated: true, when: 'closed' },
    means: 'A fix went out in the last two weeks. One that comes back opens again; one that does not is done.' },
  { id: 'wait', label: 'Not sure yet', none: 'Nothing is waiting for more evidence.', facts: BY_IMPACT,
    means: 'You can leave these. One moves up when it happens again and learning is surer.' },
  { id: 'read', label: 'Updates', none: 'No updates to read.', facts: { rated: false, when: 'happened' },
    means: 'Drafts learning wrote. There is nothing to fix.' },
  { id: 'closed', label: 'Closed', none: 'Nothing is closed yet.', facts: { rated: true, when: 'closed' },
    means: 'Stopped or dismissed, the newest first.' },
]
/** The groups of what is no longer open, which only grow and are read when one of them is opened. */
const PAST: Need[] = ['watch', 'closed']
/** How many a group shows before "Show all". */
const TOP = 10
/** How many are handed over at once: each is a conversation of its own to follow. */
const HAND_OVER_MOST = 10

const groupOf = (o: BrainOutput): Need => ((o.needs || 'wait') as Need)
const at = (when: string | null | undefined) => (when ? Date.parse(when) : 0)

type Order = (a: BrainOutput, b: BrainOutput) => number
const newest: Order = (a, b) => at(lastHappened(b)) - at(lastHappened(a))
const best: Order = (a, b) => (b.rank ?? 0) - (a.rank ?? 0) || newest(a, b)
const SORTS: { value: string; label: string; order: Order }[] = [
  { value: '', label: 'Best first', order: best },
  { value: 'newest', label: 'Newest first', order: newest },
  { value: 'surest', label: 'Most sure first', order: (a, b) => (surenessOf(b) ?? -1) - (surenessOf(a) ?? -1) || best(a, b) },
]
/** The groups where what is newest is all that orders them, which offer no other order. */
const BY_DATE: Partial<Record<Need, Order>> = {
  watch: (a, b) => at(b.status_at) - at(a.status_at),
  read: (a, b) => at(b.created_at) - at(a.created_at),
  closed: (a, b) => at(b.status_at ?? b.created_at) - at(a.status_at ?? a.created_at),
}

type Filters = { about: string; impact: string; repo: string; q: string }
const ANY = ''
/** The "About" choice for what is about canopy as a whole, which has no name of its own. */
const CANOPY = 'Canopy itself'
const aboutOf = (o: BrainOutput) => o.about || CANOPY
/** What each choice reads of a finding, and what it is called. */
const CHOICES: { key: Exclude<keyof Filters, 'q'>; label: string; any: string; of: (o: BrainOutput) => string; word?: (v: string) => string }[] = [
  { key: 'about', label: 'About', any: 'Anything', of: aboutOf },
  { key: 'impact', label: 'Impact', any: 'Any', of: (o) => o.impact ?? '', word: plain },
  { key: 'repo', label: 'Fix belongs in', any: 'Anywhere', of: repoOf },
]

function matches(o: BrainOutput, f: Filters, skip?: keyof Filters): boolean {
  if (CHOICES.some(({ key, of }) => key !== skip && f[key] !== ANY && of(o) !== f[key])) return false
  const words = f.q.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const said = [o.title, o.judgment?.question, o.body?.what_happened, o.body?.summary, o.body?.suggested_fix].map(str)
  const text = [...said, whereOf(o), aboutOf(o)].join(' ').toLowerCase()
  return words.every((w) => text.includes(w))
}

/** What was just done to a finding, in a word. */
const DID: Record<string, string> = { dismissed: 'Dismissed', done: 'Closed', open: 'Back to open', accepted: 'Taken up' }

export function Findings({ ws }: { ws: string }): JSX.Element {
  const [search, setSearch] = useSearchParams()
  const asked = Number(search.get('finding')) || 0
  const live = useLoad(() => listBrainOutputs(ws, 'live'), [ws])
  // The one a link names, read by itself: it may be closed, or older than any list goes back.
  const linked = useLoad(() => (asked ? getBrainOutput(ws, asked).catch(() => null) : Promise.resolve(null)), [ws, asked])
  const wanted = search.get('group') ?? ''
  const named = GROUPS.find((g) => g.id === wanted)?.id
  const opens: Need = (live.data ?? []).some((o) => groupOf(o) === 'answer') ? 'answer' : 'start'
  const group: Need = named ?? (linked.data ? groupOf(linked.data) : opens)
  const closed = useLoad(() => (PAST.includes(group) ? listBrainOutputs(ws, 'closed') : Promise.resolve(null)), [ws, PAST.includes(group)],
    { keepData: true })
  // What was changed here since it was read. One handed over stays in the group it was in until another is opened, so its
  // conversation is there to follow; one decided goes to its own group at once.
  const [changed, setChanged] = useState<Map<number, { now: BrainOutput; stays?: Need }>>(new Map())
  const [undo, setUndo] = useState<{ was: BrainOutput; now: BrainOutput } | null>(null)
  const [undoing, setUndoing] = useState(false)
  const [error, setError] = useState('')
  const rows = useMemo(() => {
    const byId = new Map<number, BrainOutput>()
    for (const o of [...(live.data ?? []), ...(closed.data ?? []), ...(linked.data ? [linked.data] : [])]) byId.set(o.id, o)
    for (const [id, c] of changed) byId.set(id, c.now)
    // One merged into another here is still among what was read: it is that other one now.
    const gone = new Set([...byId.values()].flatMap((o) => mergedIds(o.body?.merged_from)))
    return [...byId.values()].filter((o) => o.status !== 'duplicate' && !gone.has(o.id))
  }, [live.data, closed.data, linked.data, changed])
  const choose = (next: Need) => {
    setChanged((m) => new Map([...m].map(([id, c]) => [id, { now: c.now }])))
    setSearch({ group: next })
  }
  const change = (now: BrainOutput) => {
    const was = rows.find((o) => o.id === now.id)
    const stays = statusOf(now) === 'open' && was && statusOf(was) === 'open' || statusOf(now) === 'accepted'
    setChanged((m) => new Map(m).set(now.id, { now, stays: stays ? group : undefined }))
    setUndo(!stays && was ? { was, now } : null)
  }
  const putBack = async () => {
    if (!undo) return
    setUndoing(true)
    setError('')
    try {
      const now = await setOutputStatus(ws, undo.was.id, statusOf(undo.was) as BrainOutputStatus)
      setChanged((m) => new Map(m).set(now.id, { now }))
      setUndo(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not undo that')
    } finally {
      setUndoing(false)
    }
  }

  if (!live.data) return live.error ? <Failed words={live.error.message} /> : <Loading rows={2} />
  if (asked && linked.loading) return <Loading rows={2} />
  const tabs = GROUPS.map((g) => ({ id: g.id, label: g.label,
    count: (!PAST.includes(g.id) && rows.filter((o) => groupOf(o) === g.id).length) || undefined }))
  return (
    <section className="space-y-3" aria-label="Findings">
      {asked > 0 && !linked.data && (
        <p className="text-xs text-muted-foreground" role="status">The finding this link names is not one you can see here.</p>
      )}
      <ViewTabs label="What it needs" tabs={tabs} value={group} onChange={choose} />
      {error && <Failed words={error} />}
      {PAST.includes(group) && !closed.data ? (closed.error ? <Failed words={closed.error.message} /> : <Loading rows={2} />) : (
        <Group key={group} ws={ws} group={GROUPS.find((g) => g.id === group)!} asked={asked}
               rows={rows.filter((o) => (changed.get(o.id)?.stays ?? groupOf(o)) === group)}
               cut={PAST.includes(group) && (closed.data?.length ?? 0) >= OUTPUTS_READ} onChange={change} onError={setError} />
      )}
      {undo && (
        <UndoBar busy={undoing} onUndo={() => void putBack()} onClose={() => setUndo(null)}>
          {`${DID[statusOf(undo.now)] ?? 'Changed'}: ${undo.now.title || plain(undo.now.kind)}`}
        </UndoBar>
      )}
    </section>
  )
}

const Failed = ({ words }: { words: string }) => <p className="text-xs text-destructive" role="alert">{words}</p>

/** One group: its best first, the filters over it, and handing several over where that makes sense. */
function Group({ ws, group, rows, asked, cut, onChange, onError }: {
  ws: string; group: (typeof GROUPS)[number]; rows: BrainOutput[]; asked: number; cut: boolean
  onChange: (o: BrainOutput) => void; onError: (e: string) => void
}): JSX.Element {
  const none: Filters = { about: ANY, impact: ANY, repo: ANY, q: '' }
  const [filters, setFilters] = useState<Filters>(none)
  const [sort, setSort] = useState('')
  const [openId, setOpenId] = useState(asked)
  const [all, setAll] = useState(false)
  const [picked, setPicked] = useState<ReadonlySet<number>>(new Set())
  const top = useRef<HTMLDivElement>(null)
  // The one a link names is brought into view, once: it can be far down its group.
  useEffect(() => {
    if (asked) top.current?.querySelector('[aria-expanded="true"]')?.scrollIntoView?.({ block: 'center' })
  }, [asked])
  const byDate = BY_DATE[group.id]
  const shown = rows.filter((o) => matches(o, filters)).sort(byDate ?? SORTS.find((s) => s.value === sort)!.order)
  const whole = all || shown.findIndex((o) => o.id === asked) >= TOP
  const list = whole ? shown : shown.slice(0, TOP)
  const mayPick = (o: BrainOutput) => o.needs === 'start' && statusOf(o) === 'open' && Boolean(o.may_request_fix)
  const choosing = list.some(mayPick)
  // Only what is on screen is handed over: a filter that hides a chosen one takes it out.
  const chosen = list.filter((o) => picked.has(o.id) && mayPick(o))
  const pick = (id: number, on: boolean) => setPicked((p) => {
    const next = new Set(p)
    if (on) next.add(id)
    else next.delete(id)
    return next
  })
  // Deciding one takes its row away, and the keyboard goes to the row that takes its place, closed, to be read next.
  const [focus, setFocus] = useState(0)
  useEffect(() => {
    if (!focus) return
    top.current?.querySelector<HTMLElement>(`[data-finding="${focus}"] button[aria-expanded]`)?.focus()
    setFocus(0)
  }, [focus])
  const changeOne = (now: BrainOutput) => {
    const i = list.findIndex((o) => o.id === now.id)
    const goes = statusOf(now) !== 'accepted' && i >= 0 && statusOf(now) !== statusOf(list[i])
    if (goes) setFocus((list[i + 1] ?? list[i - 1])?.id ?? 0)
    if (goes || statusOf(now) === 'accepted') setOpenId(0)
    onChange(now)
  }
  /** The choices of one filter, each counted under the others; none when there is nothing to choose between. */
  const options = ({ key, any, of, word = (v) => v }: (typeof CHOICES)[number]): [string, string][] | null => {
    const counts = new Map<string, number>()
    for (const o of rows) if (of(o)) counts.set(of(o), 0)
    const under = rows.filter((o) => matches(o, filters, key))
    for (const o of under) if (of(o)) counts.set(of(o), (counts.get(of(o)) ?? 0) + 1)
    if (filters[key] !== ANY && !counts.has(filters[key])) counts.set(filters[key], 0)
    if (counts.size < 2 && filters[key] === ANY) return null
    return [[ANY, `${any} (${under.length})`],
      ...[...counts].sort(([a], [b]) => a.localeCompare(b)).map(([v, n]): [string, string] => [v, `${word(v)} (${n})`])]
  }
  const active = CHOICES.filter(({ key }) => filters[key] !== ANY).length + (sort ? 1 : 0)
  if (rows.length === 0) return <p className="text-[13px] text-muted-foreground">{group.none}</p>

  return (
    <div ref={top} className="space-y-3">
      <FilterBar search={{ label: 'Search findings', value: filters.q, onChange: (q) => setFilters((f) => ({ ...f, q })) }}
                 active={active} onClear={() => { setFilters({ ...none, q: filters.q }); setSort('') }}
                 trailing={<p className="w-full text-[13px] text-muted-foreground sm:order-first sm:w-auto sm:flex-1">{group.means}</p>}>
        {CHOICES.map((c) => {
          const list = options(c)
          return list && (
            <FilterSelect key={c.key} label={c.label} value={filters[c.key]} onChange={(v) => setFilters((f) => ({ ...f, [c.key]: v }))}>
              {list.map(([v, words]) => <option key={v || '-'} value={v}>{words}</option>)}
            </FilterSelect>
          )
        })}
        {!byDate && (
          <FilterSelect label="Sort" value={sort} onChange={setSort}>
            {SORTS.map((s) => <option key={s.value || '-'} value={s.value}>{s.label}</option>)}
          </FilterSelect>
        )}
      </FilterBar>
      {chosen.length > 0 && (
        <HandOver ws={ws} chosen={chosen} onChange={changeOne} onError={onError} onDone={() => setPicked(new Set())} />
      )}
      {list.length === 0 ? <p className="text-[13px] text-muted-foreground">None match these filters.</p> : (
        <div className="overflow-hidden rounded-xl border border-border bg-card">
          <FindingsHead facts={group.facts} choosing={choosing} />
          <ul className="divide-y divide-border">
            {list.map((o) => (
              <FindingRow key={o.id} ws={ws} o={o} open={openId === o.id} facts={group.facts} choosing={choosing}
                          onError={onError} onChange={changeOne} onToggle={() => setOpenId(openId === o.id ? 0 : o.id)}
                          pick={mayPick(o) ? { on: picked.has(o.id), set: (on) => pick(o.id, on) } : undefined} />
            ))}
          </ul>
        </div>
      )}
      {((!whole && shown.length > TOP) || cut) && (
        <p className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground" role="status">
          {!whole && shown.length > TOP && <>
            The first {TOP} of {shown.length}.
            <Button variant="link" size="inline" onClick={() => setAll(true)}>Show all {shown.length}</Button>
          </>}
          {cut && `Only the newest ${OUTPUTS_READ} are listed.`}
        </p>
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
