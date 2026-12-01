// One look for a person or an agent, everywhere a member reads who someone is
// (docs/ui-vocabulary.md: "One chip"): an avatar, the display name, and a small
// "Agent" tag for an agent. Hover shows the email (a person) or the handle (an
// agent). Emails stay as text only where an address is the point — members and
// invites — never in an owner, lead, assignee or trigger column.
import type { CSSProperties, JSX } from 'react'
import { useParams } from 'react-router-dom'
import { cn } from 'canopy-ui/lib'

import { agentName, displayAgent, displayPerson } from '@/components/work/meta'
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

const AVATAR_SIZE = {
  xs: 'size-4 text-[9px]',
  sm: 'size-6 text-[11px]',
  md: 'size-7 text-[12px]',
  lg: 'size-9 text-sm',
  xl: 'size-14 text-lg',
} as const

/** THE avatar of a person or an agent: their picture, else their initial on the
 *  agent or person colour. The chip uses it at `xs`; a roster, a profile or a
 *  conversation at a larger size. `hue` colours it per participant (a huddle). */
export function ActorAvatar({ actor, size = 'xs', hue, className }: {
  actor: Actor
  size?: keyof typeof AVATAR_SIZE
  hue?: string
  className?: string
}): JSX.Element {
  const v = actorView(actor)
  if (v.avatarUrl) {
    return <img src={v.avatarUrl} alt="" className={cn(AVATAR_SIZE[size], 'shrink-0 rounded-full border border-border object-cover', className)} />
  }
  const tinted: CSSProperties | undefined = hue
    ? {
        color: hue,
        background: `color-mix(in oklch, ${hue} 16%, transparent)`,
        // The ring's colour, through the CSS variable Tailwind's ring utility reads.
        ['--tw-ring-color' as string]: `color-mix(in oklch, ${hue} 45%, transparent)`,
      }
    : undefined
  return (
    <span
      aria-hidden="true"
      style={tinted}
      className={cn(
        AVATAR_SIZE[size],
        'flex shrink-0 items-center justify-center rounded-full font-semibold',
        hue ? 'ring-1 ring-inset' : v.isAgent ? 'bg-primary/90 text-primary-foreground' : 'bg-info/15 text-info',
        className,
      )}
    >
      {v.initial}
    </span>
  )
}

export function ActorChip({
  actor,
  compact = false,
  className,
  testId,
  workspace,
}: {
  actor: Actor
  /** Avatar only (the name and tag move into the tooltip). */
  compact?: boolean
  className?: string
  testId?: string
  /** Whose directory names it on a page outside any workspace (Home): the
   *  row's own workspace. Inside one, the page's workspace is used. */
  workspace?: string
}): JSX.Element {
  const named = useNamed(actor, workspace)
  const v = actorView(named)
  return (
    <span
      data-testid={testId}
      data-kind={actor.kind}
      title={compact ? `${v.name} · ${v.hover}` : v.hover}
      className={cn('inline-flex min-w-0 max-w-full items-center gap-1.5 text-foreground-secondary', className)}
    >
      <ActorAvatar actor={named} />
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
function useNamed(actor: Actor, fallback = ''): Actor {
  const { workspace = fallback } = useParams<{ workspace: string }>()
  const named = Boolean(actor.name)
  const dir = useDirectory(named ? '' : workspace)
  if (named) return actor
  const found = actorOf(actor.kind === 'agent' ? { agent: actor.slug } : { email: actor.email }, dir)
  return found && found.name ? { ...found, avatarUrl: actor.avatarUrl || found.avatarUrl } : actor
}

/** An agent's display name by slug, in text (a sentence, a list): the same rule
 *  as the chip — its `name` from the workspace's directory, else the slug
 *  title-cased (`agentName`). `workspace` as for `ActorChip`. */
export function useAgentName(workspace = ''): (slug: string) => string {
  const { workspace: routed = workspace } = useParams<{ workspace: string }>()
  const dir = useDirectory(routed)
  return (slug: string) => agentName(slug, dir.agents)
}
