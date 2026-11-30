// One look for a person or an agent, everywhere a member reads who someone is
// (docs/ui-vocabulary.md: "One chip"): an avatar, the display name, and a small
// "Agent" tag for an agent. Hover shows the email (a person) or the handle (an
// agent). Emails stay as text only where an address is the point — members and
// invites — never in an owner, lead, assignee or trigger column.
import type { JSX } from 'react'
import { useParams } from 'react-router-dom'
import { cn } from 'canopy-ui/lib'

import { displayAgent, displayPerson } from '@/components/work/meta'
import { useDirectory } from '@/components/work/useDirectory'

/** Who to show: an agent by slug, or a person by email. Names and avatars are
 *  optional — a caller that has them (a directory, a roster) passes them. */
export type Actor =
  | { kind: 'agent'; slug: string; name?: string | null; avatarUrl?: string | null }
  | { kind: 'person'; email: string; name?: string | null; avatarUrl?: string | null }

export interface ActorView {
  name: string
  /** What hover shows: the person's email, or the agent's @handle. */
  hover: string
  isAgent: boolean
  initial: string
  avatarUrl: string
}

/** The words and picture for one actor. */
export function actorView(actor: Actor): ActorView {
  const isAgent = actor.kind === 'agent'
  const name = (actor.name ?? '').trim() || (isAgent ? displayAgent(actor.slug) : displayPerson(actor.email))
  const hover = isAgent ? `@${actor.slug} · Agent` : actor.email
  return {
    name,
    hover,
    isAgent,
    initial: (name || '?').slice(0, 1).toUpperCase(),
    avatarUrl: actor.avatarUrl ?? '',
  }
}

/** A directory's lookups, so a list can name its people and agents in one place. */
export interface ActorNames {
  people?: readonly { email: string; display_name?: string | null }[]
  agents?: readonly { slug: string; name?: string | null; avatar_url?: string | null }[]
}

/** An agent by slug or a person by email, filled in from a directory when it has them. */
export function actorOf(ref: { agent?: string | null; email?: string | null }, names?: ActorNames): Actor | null {
  if (ref.agent) {
    const a = names?.agents?.find((x) => x.slug === ref.agent)
    return { kind: 'agent', slug: ref.agent, name: a?.name, avatarUrl: a?.avatar_url }
  }
  if (ref.email) {
    const p = names?.people?.find((x) => x.email === ref.email)
    return { kind: 'person', email: ref.email, name: p?.display_name }
  }
  return null
}

export function ActorChip({
  actor,
  compact = false,
  className,
  testId,
}: {
  actor: Actor
  /** Avatar only (the name and tag move into the tooltip). */
  compact?: boolean
  className?: string
  testId?: string
}): JSX.Element {
  const v = actorView(useNamed(actor))
  return (
    <span
      data-testid={testId}
      data-kind={actor.kind}
      title={compact ? `${v.name} · ${v.hover}` : v.hover}
      className={cn('inline-flex min-w-0 max-w-full items-center gap-1.5 text-foreground-secondary', className)}
    >
      {v.avatarUrl ? (
        <img src={v.avatarUrl} alt="" className="size-4 shrink-0 rounded-full border border-border object-cover" />
      ) : (
        <span
          aria-hidden="true"
          className={cn(
            'flex size-4 shrink-0 items-center justify-center rounded-full text-[9px] font-semibold',
            v.isAgent ? 'bg-primary/90 text-primary-foreground' : 'bg-info/15 text-info',
          )}
        >
          {v.initial}
        </span>
      )}
      {!compact && <span className="truncate">{v.name}</span>}
      {!compact && v.isAgent && (
        <span className="shrink-0 rounded border border-border px-1 text-[10px] leading-4 text-muted-foreground">Agent</span>
      )}
    </span>
  )
}

/** An actor with no name given takes its name (and an agent its avatar) from the
 *  current workspace's directory — read once per workspace and shared by every
 *  chip on the page. Outside a workspace, or before it loads, the fallback shows. */
function useNamed(actor: Actor): Actor {
  const { workspace = '' } = useParams<{ workspace: string }>()
  const named = Boolean(actor.name)
  const dir = useDirectory(named ? '' : workspace)
  if (named) return actor
  const found = actorOf(actor.kind === 'agent' ? { agent: actor.slug } : { email: actor.email }, dir)
  return found && found.name ? { ...found, avatarUrl: actor.avatarUrl || found.avatarUrl } : actor
}
