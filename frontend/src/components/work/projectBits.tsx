// The small pieces a project is shown with — its status and health chips, a
// done/total bar — and the pickers its header edits it with: a lead person, a
// lead agent, the agents working on it. One of each, so the Projects table,
// the agent's Projects tab and the project page say the same thing.
import type { JSX, ReactNode } from 'react'
import { DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, StatusBadge } from 'canopy-ui/ui'

import type { Project } from '@/api/work'

import { Picker, Tick } from './bits'
import { ActorChip, useAgentName } from '@/components/people/ActorChip'
import { RecipientIcon } from '@/components/sharing/recipients'

import { agentName, healthMeta, projectStatusMeta } from './meta'
import type { Directory } from './useDirectory'

export function ProjectStatusBadge({ status }: { status: string }): JSX.Element {
  const m = projectStatusMeta(status)
  return <StatusBadge tone={m.tone}>{m.label}</StatusBadge>
}

/** The latest published update's health, or "Update missing" when one is due. */
/** A project only its lead and its agents can see. Renders nothing on any other. */
export function PersonalBadge({ project }: { project: Pick<Project, 'visibility'> }): JSX.Element | null {
  if (project.visibility !== 'personal') return null
  return (
    <span title="Only its lead and its agents can see this project" data-testid="personal-badge">
      <StatusBadge tone="info">Personal</StatusBadge>
    </span>
  )
}

/** A way of working several agents adopt, rather than a piece of work with an end. */
export function SpecialtyBadge({ project }: { project: Pick<Project, 'kind'> }): JSX.Element | null {
  if (project.kind !== 'specialty') return null
  return (
    <span title="A way of working: the agents on it use its skills in their own work" data-testid="specialty-badge">
      <StatusBadge tone="info">Specialty</StatusBadge>
    </span>
  )
}

export function HealthBadge({
  project,
  missing = true,
}: {
  project: Pick<Project, 'health' | 'update_missing'>
  /** Say "Update missing" when one is due. A list leaves it out and counts them once at the top
   *  instead (`UpdatesDueChip`): on a row it read as noise, since nearly every project was due. */
  missing?: boolean
}): JSX.Element | null {
  if (missing && project.update_missing) {
    return (
      <StatusBadge tone="warning" dot>
        Update missing
      </StatusBadge>
    )
  }
  const h = healthMeta(project.health)
  if (!h) return null
  return (
    <StatusBadge tone={h.tone} dot>
      {h.label}
    </StatusBadge>
  )
}

/** How many of a list's projects are due an update: "3 need an update". Nothing when none are. */
export function UpdatesDueChip({ projects }: { projects: readonly Pick<Project, 'update_missing'>[] }): JSX.Element | null {
  const n = projects.filter((p) => p.update_missing).length
  if (n === 0) return null
  return (
    <span data-testid="updates-due" title="Projects with no update for longer than the workspace expects">
      <StatusBadge tone="warning" dot>
        {n} {n === 1 ? 'needs' : 'need'} an update
      </StatusBadge>
    </span>
  )
}

/** done of total, as a thin bar and the numbers. */
export function ProgressBar({ done, total, className = '' }: { done: number; total: number; className?: string }): JSX.Element {
  const pct = total > 0 ? Math.round((done / total) * 100) : 0
  return (
    <span className={`inline-flex min-w-0 items-center gap-2 ${className}`} title={`${done} of ${total} done`}>
      <span
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={done}
        aria-label={`${done} of ${total} done`}
        className="h-1.5 w-16 shrink-0 overflow-hidden rounded-full bg-muted"
      >
        <span className="block h-full rounded-full bg-success" style={{ width: `${pct}%` }} />
      </span>
      <span className="whitespace-nowrap text-[11.5px] tabular-nums text-muted-foreground">
        {done}/{total}
      </span>
    </span>
  )
}

/** A project's lead agent or another agent on it: the one person/agent chip. */
export function AgentName({ slug }: { slug: string }): JSX.Element {
  return <ActorChip actor={{ kind: 'agent', slug }} />
}

/** A project's lead person: the one person/agent chip. */
export function PersonName({ email }: { email: string }): JSX.Element {
  return <ActorChip actor={{ kind: 'person', email }} />
}

/** A project's lead, or a product's owner: one of the workspace's people, or nobody (""). */
export function PersonPicker({
  email,
  directory,
  onChange,
  disabled,
  label = 'Lead',
  none = 'No lead',
}: {
  email: string | null | undefined
  directory: Directory
  onChange: (email: string) => void
  disabled?: boolean
  label?: string
  none?: string
}): JSX.Element {
  const current = email ?? ''
  const trigger: ReactNode = current ? <PersonName email={current} /> : <span className="text-foreground-subtle">{none}</span>
  return (
    <Picker label={label} disabled={disabled} trigger={trigger}>
      <DropdownMenuItem onClick={() => current && onChange('')}>
        <span className="text-muted-foreground">{none}</span>
        <Tick on={!current} />
      </DropdownMenuItem>
      {directory.people.length > 0 && <DropdownMenuSeparator />}
      {directory.people.map((m) => (
        <DropdownMenuItem key={m.user_id} onClick={() => m.email !== current && onChange(m.email)}>
          <RecipientIcon kind="person" />
          <span>{m.email}</span>
          <Tick on={m.email === current} />
        </DropdownMenuItem>
      ))}
    </Picker>
  )
}

/** One agent from the directory, or none (""). Defaults to a project's lead agent (it holds the
 *  Drive folder); `label`, `none` (null = no "none" choice) and `trigger` let other screens reuse it. */
export function AgentPicker({
  slug,
  directory,
  onChange,
  disabled,
  label = 'Lead agent',
  none = 'No lead agent',
  trigger: triggerOverride,
}: {
  slug: string | null | undefined
  directory: Pick<Directory, 'agents'>
  onChange: (slug: string) => void
  disabled?: boolean
  label?: string
  none?: string | null
  trigger?: ReactNode
}): JSX.Element {
  const current = slug ?? ''
  const trigger: ReactNode =
    triggerOverride ?? (current ? <AgentName slug={current} /> : <span className="text-foreground-subtle">{none ?? label}</span>)
  return (
    <Picker label={label} disabled={disabled} trigger={trigger}>
      {none !== null && (
        <DropdownMenuItem onClick={() => current && onChange('')}>
          <span className="text-muted-foreground">{none}</span>
          <Tick on={!current} />
        </DropdownMenuItem>
      )}
      {none !== null && directory.agents.length > 0 && <DropdownMenuSeparator />}
      {directory.agents.map((a) => (
        <DropdownMenuItem key={a.slug} onClick={() => a.slug !== current && onChange(a.slug)}>
          <RecipientIcon kind="agent" />
          <span>{agentName(a.slug, [a])}</span>
          <Tick on={a.slug === current} />
        </DropdownMenuItem>
      ))}
    </Picker>
  )
}

/** The agents working on a project beside its lead: `onChange` gets the whole new list. */
export function AgentsPicker({
  slugs,
  lead,
  directory,
  onChange,
  disabled,
  label = 'Agents',
  menuLabel = 'Agents working on it',
  empty = 'No other agents',
  trigger: triggerOverride,
}: {
  slugs: readonly string[]
  lead?: string | null
  directory: Directory
  onChange: (slugs: string[]) => void
  disabled?: boolean
  label?: string
  menuLabel?: string
  /** Said when only the lead agent is on it. */
  empty?: string
  /** What opens the menu, where the list of agents is already shown beside it. */
  trigger?: ReactNode
}): JSX.Element {
  const others = slugs.filter((s) => s !== lead)
  const on = new Set(slugs)
  const trigger: ReactNode = triggerOverride ?? (others.length ? (
    <AgentList slugs={others} />
  ) : (
    <span className="text-foreground-subtle">{empty}</span>
  ))
  return (
    <Picker label={label} disabled={disabled} trigger={trigger}>
      <DropdownMenuLabel>{menuLabel}</DropdownMenuLabel>
      {directory.agents
        .filter((a) => a.slug !== lead)
        .map((a) => (
          <DropdownMenuItem
            key={a.slug}
            closeOnClick={false}
            onClick={() => onChange(on.has(a.slug) ? slugs.filter((s) => s !== a.slug) : [...slugs, a.slug])}
          >
            <RecipientIcon kind="agent" />
            <span>{agentName(a.slug, [a])}</span>
            <Tick on={on.has(a.slug)} />
          </DropdownMenuItem>
        ))}
    </Picker>
  )
}

/** A few agents in a line: the first `max` by name, then "+n". */
export function AgentList({ slugs, max = 3 }: { slugs: readonly string[]; max?: number }): JSX.Element {
  // The same name the lead agent's chip beside it shows: its own, not its slug.
  const nameOf = useAgentName()
  return (
    <span className="inline-flex min-w-0 items-center gap-1 text-foreground-secondary" title={slugs.join(', ')}>
      <RecipientIcon kind="agent" />
      <span className="truncate">{slugs.slice(0, max).map(nameOf).join(', ')}</span>
      {slugs.length > max && <span className="shrink-0 text-[11px] text-muted-foreground">+{slugs.length - max}</span>}
    </span>
  )
}
