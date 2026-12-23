import type { JSX, ReactNode } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { Segmented } from 'canopy-ui/ui'

import { getWorkspacePulse, type WorkspacePulseOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { HealthViews } from '@/pages/health/HealthViews'
import { BusyAreas } from './BusyAreas'
import { ProductsView } from './ProductsView'
import { PulseOverview } from './PulseOverview'
import { PulseLens } from './PulseLens'
import { weekLabel } from './pulseMath'

// PULSE: this workspace week by week — what Canopy is doing for it, and whether that is getting better.
// The server decides which lenses come back (`apps/pulse/service.py`): every member gets adoption and
// their own numbers, whoever runs the workspace the platform lens and its tables too. This page draws
// whatever lenses it is sent, in order, and never names a measure itself (`apps/pulse/measures.py`).

const RANGES = [
  { value: '4', label: '4 weeks' },
  { value: '8', label: '8 weeks' },
  { value: '13', label: 'Quarter' },
  { value: '26', label: 'Half year' },
] as const

const DEFAULT_WEEKS = '8'

/** The overview first: how it is going and what to do next; every measure is one tap away. */
const VIEWS = [
  { value: 'overview', label: 'Overview' },
  { value: 'all', label: 'All measures' },
  { value: 'products', label: 'Products' },
] as const

/** The view as its address says it: `view`, `weeks`, one `<lens>=<measure>` per measure picked, and `repo`. */
export function PulsePage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const [search, setSearch] = useSearchParams()
  const asked = (key: string, options: readonly { value: string }[], otherwise: string) =>
    options.find((o) => o.value === search.get(key))?.value ?? otherwise
  const weeks = asked('weeks', RANGES, DEFAULT_WEEKS)
  const view = asked('view', VIEWS, VIEWS[0].value)
  const put = (key: string, value: string | null) => setSearch((was) => {
    const next = new URLSearchParams(was)
    if (value === null) next.delete(key)
    else next.set(key, value)
    return next
  }, { replace: true })

  return (
    <div className="space-y-6">
      <div>
        <HealthViews title="Pulse" />
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Segmented label="View" value={view} onChange={(v) => put('view', v === VIEWS[0].value ? null : v)} options={VIEWS} />
          <Segmented label="Weeks shown" value={weeks} onChange={(v) => put('weeks', v === DEFAULT_WEEKS ? null : v)} options={RANGES} />
        </div>
      </div>
      {view === 'products' ? <ProductsView key={slug} slug={slug} weeks={Number(weeks)} />
        : <Counted slug={slug} weeks={Number(weeks)} view={view} search={search} put={put} />}
    </div>
  )
}

/** The two views drawn from the pulse itself; Products reads its own. */
function Counted({ slug, weeks, view, search, put }: {
  slug: string; weeks: number; view: string; search: URLSearchParams; put: (key: string, value: string | null) => void
}): JSX.Element {
  const { data, error } = useLoad(() => getWorkspacePulse(slug, weeks), [slug, weeks])
  if (error) return <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return <p className="text-[13px] text-muted-foreground">Loading…</p>
  if (view === 'all') return <Pulse p={data} />
  return (
    <PulseOverview p={data} picked={Object.fromEntries(data.lenses.map((l) => [l.key, search.get(l.key) ?? '']))}
                   onPick={(lens, measure) => put(lens, measure === data.lenses.find((l) => l.key === lens)?.lead ? null : measure)}
                   repo={search.get('repo')} onRepo={(repo) => put('repo', repo)} />
  )
}

function Pulse({ p }: { p: WorkspacePulseOut }): JSX.Element {
  return (
    <>
      <p className="text-[12px] text-muted-foreground" data-testid="pulse-scope">
        Counting {p.scope.workspaces === 1 ? 'this workspace' : `${p.scope.workspaces} workspaces in this tree`}
        {p.scope.admin_workspaces > 0 ? ` (you run ${p.scope.admin_workspaces})` : ''}.
        {' '}Change compares the newest whole weeks, up to three, with as many before them.
      </p>
      {p.lenses.map((lens) => <PulseLens key={lens.key} lens={lens} weeks={p.weeks} workspace={p.workspace} />)}
      {p.areas && <BusyAreas areas={p.areas} weeks={p.weeks} />}
      {p.tables && <Tables t={p.tables} />}
    </>
  )
}

function Tables({ t }: { t: NonNullable<WorkspacePulseOut['tables']> }): JSX.Element {
  const week = weekLabel({ start: t.week, end: t.week, partial: false })
  return (
    <section aria-label="Agents and people" className="space-y-4">
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">Who did the work, {week}</h2>
        <p className="text-[12px] text-muted-foreground">The newest week that is over, heaviest first.</p>
      </header>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="pulse-agents">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Agent</Th><NumHead>Runs</NumHead><NumHead>Failed or lost</NumHead>
              <NumHead>Tasks done</NumHead><NumHead>People</NumHead><NumHead>Active days</NumHead></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {t.agents.map((a) => (
              <tr key={a.agent}>
                <Td density="cozy" tone="foreground" mono>{a.agent}</Td>
                <Num>{a.turns}</Num><Num>{a.failed}</Num><Num>{a.tasks_done}</Num><Num>{a.people}</Num>
                <Num>{a.active_days}</Num>
              </tr>
            ))}
          </tbody>
        </table>
        {t.agents.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">No agent ran that week.</p>}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="pulse-people">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Person</Th><NumHead>Active days</NumHead><NumHead>Messages</NumHead><NumHead>Runs</NumHead>
              <NumHead>Tasks done</NumHead><Th density="none">Works with most</Th></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {t.people.map((u) => (
              <tr key={u.user_id}>
                <Td density="cozy" tone="foreground">{u.email}</Td>
                <Num>{u.active_days}</Num><Num>{u.messages}</Num><Num>{u.turns}</Num><Num>{u.tasks_done}</Num>
                <Td density="none" tone="secondary" mono>{u.top.join(', ') || '—'}</Td>
              </tr>
            ))}
          </tbody>
        </table>
        {t.people.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">Nobody did anything that week.</p>}
      </div>
    </section>
  )
}

function Num({ children }: { children: ReactNode }): JSX.Element {
  return <Td density="none" numeric align="right">{children}</Td>
}

function NumHead({ children }: { children: ReactNode }): JSX.Element {
  return <Th density="none" align="right">{children}</Th>
}
