// THE project row — one dense table, the same on the workspace's Projects page
// and an agent's Projects tab: name, status, health (only when an update set
// one; how many are due an update is one chip above the list, `UpdatesDueChip`),
// lead person and lead agent, the other agents, progress, open and waiting-on-you
// counts, target date, last change. A row's name opens the project's one page
// (`url`). The filter bar beside it (status, text, sort) is shared too. An empty
// value is "—" (`EmptyValue`); an empty list is the one `EmptyState`.
import type { JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { cn } from 'canopy-ui/lib'

import type { Project } from '@/api/work'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'

import { PROJECT_STATUSES } from './meta'
import { AgentList, AgentName, HealthBadge, PersonalBadge, PersonName, ProgressBar, ProjectStatusBadge, SpecialtyBadge } from './projectBits'
import { PhoneLine, Td, Th, Tr } from '@/components/DataTable'
import { WorkspaceBadge } from '@/components/WorkspaceBadge'
import { EmptyState, EmptyValue } from '@/components/EmptyState'

/** Tasks filtered to one project: `all` (open tasks, its default categories) or
 *  `waiting` (waiting on you). The counts in a project row are these lists'
 *  (`open_task_count`, `waiting_on_you`), as an agent row's are its tabs.
 *  null when the project has no address to filter by. */
export function projectTasksPath(p: Pick<Project, 'address' | 'workspace'>, tab: 'all' | 'waiting'): string | null {
  if (!p.address || !p.workspace) return null
  return scopedPath(p.workspace, `/tasks?project=${encodeURIComponent(p.address)}&tab=${tab}`)
}

/** A count that opens the list it counts. */
function TaskCount({ n, to, label }: { n: number; to: string | null; label: string }): JSX.Element {
  if (!to) return <>{n}</>
  return (
    <Link to={to} aria-label={`${n} ${label}`} className="hover:underline">
      {n}
    </Link>
  )
}

/** Still in play: what "Open" means on the Projects page (the server's `status=open`). */
export const OPEN_PROJECT_STATUSES: readonly Project['status'][] = ['proposed', 'planned', 'active', 'paused']

export type ProjectStatusFilter = 'open' | 'all' | Project['status']
export type ProjectSort = 'updated' | 'target' | 'name'

/** The `status=` the projects list takes for a filter. */
export function statusQuery(filter: ProjectStatusFilter): string {
  return filter === 'all' ? '' : filter
}

export function filterProjects(
  rows: readonly Project[],
  { status, q, sort }: { status: ProjectStatusFilter; q: string; sort: ProjectSort },
): Project[] {
  const needle = q.trim().toLowerCase()
  const out = rows
    .filter((p) => (status === 'all' ? true : status === 'open' ? OPEN_PROJECT_STATUSES.includes(p.status) : p.status === status))
    .filter(
      (p) =>
        !needle ||
        `${p.name} ${p.outcome} ${p.use_when ?? ''} ${p.handle} ${p.agent_slug ?? ''} ${p.owner_email ?? ''} ${(p.member_agents ?? []).join(' ')}`
          .toLowerCase()
          .includes(needle),
    )
  const byUpdated = (a: Project, b: Project) => Date.parse(b.updated_at) - Date.parse(a.updated_at)
  if (sort === 'name') out.sort((a, b) => a.name.localeCompare(b.name))
  else if (sort === 'target')
    // Soonest target first; projects with no target date last.
    out.sort((a, b) =>
      a.target_date && b.target_date
        ? a.target_date.localeCompare(b.target_date)
        : a.target_date
          ? -1
          : b.target_date
            ? 1
            : byUpdated(a, b),
    )
  else out.sort(byUpdated)
  return out
}

export function ProjectFilters({
  status,
  onStatus,
  q,
  onQ,
  sort,
  onSort,
  children,
}: {
  status: ProjectStatusFilter
  onStatus: (s: ProjectStatusFilter) => void
  q: string
  onQ: (q: string) => void
  sort: ProjectSort
  onSort: (s: ProjectSort) => void
  /** Actions at the end of the bar ("New project"). */
  children?: ReactNode
}): JSX.Element {
  const quick: ProjectStatusFilter[] = ['open', 'all']
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2 text-[12px]" data-testid="project-filters">
      <div className="flex rounded border border-border" role="group" aria-label="Show">
        {quick.map((f) => (
          <button
            key={f}
            type="button"
            aria-pressed={status === f}
            onClick={() => onStatus(f)}
            className={cn('px-2 py-1', status === f ? 'bg-card font-medium text-foreground' : 'text-muted-foreground hover:text-foreground')}
          >
            {f === 'open' ? 'Open' : 'All'}
          </button>
        ))}
      </div>
      <select
        aria-label="Status"
        value={quick.includes(status) ? '' : status}
        onChange={(e) => onStatus((e.target.value || 'open') as ProjectStatusFilter)}
        className="rounded border border-input bg-background px-1.5 py-1 text-[12px] text-foreground"
      >
        <option value="">Any status</option>
        {PROJECT_STATUSES.map((s) => (
          <option key={s.value} value={s.value}>
            {s.label}
          </option>
        ))}
      </select>
      <input
        type="search"
        value={q}
        onChange={(e) => onQ(e.target.value)}
        placeholder="Filter projects"
        aria-label="Filter projects"
        className="min-w-0 rounded border border-input bg-background px-2 py-1 text-[12px] text-foreground placeholder:text-placeholder"
      />
      <label className="inline-flex items-center gap-1 text-muted-foreground">
        Sort
        <select
          aria-label="Sort"
          value={sort}
          onChange={(e) => onSort(e.target.value as ProjectSort)}
          className="rounded border border-input bg-background px-1.5 py-1 text-[12px] text-foreground"
        >
          <option value="updated">Last updated</option>
          <option value="target">Target date</option>
          <option value="name">Name</option>
        </select>
      </label>
      {children && <span className="ml-auto flex items-center gap-2">{children}</span>}
    </div>
  )
}

function shortDate(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(`${iso}T00:00:00`)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
}

export function ProjectTable({
  projects,
  empty,
  emptyAction,
  showLeadAgent = true,
}: {
  projects: readonly Project[]
  /** The empty list's sentence. */
  empty?: ReactNode
  /** What to do about an empty list ("New project"), when there is something. */
  emptyAction?: ReactNode
  /** An agent's own tab already says whose projects these are. */
  showLeadAgent?: boolean
}): JSX.Element {
  if (projects.length === 0) {
    return <EmptyState title={empty ?? 'No projects.'} action={emptyAction} />
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card" data-testid="project-table">
      {/* Fixed on a phone, so the one visible column is the table's width and its long
          names truncate inside it instead of widening it. */}
      <table className="w-full table-fixed border-collapse text-[13px] sm:table-auto">
        <thead className="border-b border-border">
          <tr>
            <Th density="tight" align="left" label className="pl-3">Project</Th>
            <Th density="tight" align="left" label hideBelow="sm">Status</Th>
            <Th density="tight" align="left" label hideBelow="sm">Health</Th>
            <Th density="tight" align="left" label hideBelow="md">Lead</Th>
            {showLeadAgent && <Th density="tight" align="left" label hideBelow="md">Lead agent</Th>}
            <Th density="tight" align="left" label hideBelow="lg">Agents</Th>
            <Th density="tight" align="left" label hideBelow="sm">Progress</Th>
            <Th density="tight" align="right" label hideBelow="sm" title="Open tasks: Tasks, filtered to the project">Open</Th>
            <Th density="tight" align="right" label hideBelow="sm" title="Its tasks waiting on you: Tasks, Waiting on you, filtered to the project">
              Waiting on you
            </Th>
            <Th density="tight" align="left" label hideBelow="sm">Target</Th>
            <Th density="tight" align="right" label hideBelow="md" className="pr-3">Updated</Th>
          </tr>
        </thead>
        <tbody>
          {projects.map((p) => {
            const others = (p.member_agents ?? []).filter((s) => s !== p.agent_slug)
            return (
              <Tr rule="bottom-last" key={p.id} data-project={p.address || p.id} className="hover:bg-muted/50">
                <Td density="cozy-gutter" className="max-w-[22rem] pl-3">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <Link to={p.url} className="block truncate font-medium text-foreground hover:text-primary">
                      {p.name}
                    </Link>
                    <PersonalBadge project={p} />
                    <SpecialtyBadge project={p} />
                    <WorkspaceBadge workspace={p.workspace} />
                  </div>
                  {(p.use_when || p.outcome) && (
                    <div className="truncate text-[12px] text-muted-foreground">
                      {p.use_when ? `Use when ${p.use_when}` : p.outcome}
                    </div>
                  )}
                  {/* A phone's card: status, health, progress and what waits, the columns
                      hidden below sm. */}
                  <PhoneLine data-testid={`phone-line-${p.address || p.id}`}>
                    <ProjectStatusBadge status={p.status} />
                    {p.health && <HealthBadge project={p} missing={false} />}
                    {p.task_count > 0 && <ProgressBar done={p.done_task_count} total={p.task_count} />}
                    {p.waiting_on_you > 0 && <span className="font-medium text-warning">{p.waiting_on_you} waiting on you</span>}
                  </PhoneLine>
                </Td>
                <Td density="tight" hideBelow="sm">
                  <ProjectStatusBadge status={p.status} />
                </Td>
                <Td density="tight" hideBelow="sm">
                  {p.health ? <HealthBadge project={p} missing={false} /> : <EmptyValue />}
                </Td>
                <Td density="tight" hideBelow="md" className="max-w-[9rem]">
                  {p.owner_email ? <PersonName email={p.owner_email} /> : <EmptyValue />}
                </Td>
                {showLeadAgent && (
                  <Td density="tight" hideBelow="md" className="max-w-[9rem]">
                    {p.agent_slug ? <AgentName slug={p.agent_slug} /> : <EmptyValue />}
                  </Td>
                )}
                <Td density="tight" hideBelow="lg" className="max-w-[10rem]">
                  {others.length ? <AgentList slugs={others} max={2} /> : <EmptyValue />}
                </Td>
                <Td density="tight" hideBelow="sm">
                  {p.task_count > 0 ? <ProgressBar done={p.done_task_count} total={p.task_count} /> : <EmptyValue title="No tasks yet" />}
                </Td>
                <Td density="tight" numeric align="right" hideBelow="sm">
                  <TaskCount n={p.open_task_count} to={projectTasksPath(p, 'all')} label="open tasks" />
                </Td>
                <Td
                  density="tight"
                  align="right"
                  numeric
                  hideBelow="sm"
                  className={p.waiting_on_you ? 'font-medium text-warning' : 'text-muted-foreground'}
                >
                  <TaskCount n={p.waiting_on_you} to={projectTasksPath(p, 'waiting')} label="tasks waiting on you" />
                </Td>
                <Td density="tight" tone="secondary" nowrap hideBelow="sm" className="text-[12px]">
                  {shortDate(p.target_date) || <EmptyValue />}
                </Td>
                <Td density="cozy" tone="muted" nowrap align="right" hideBelow="md"
                  className="pl-2 pr-3 text-[11.5px]"
                  title={p.updated_at}
                >
                  {relativeAge(p.updated_at, new Date(), { seconds: false })}
                </Td>
              </Tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
