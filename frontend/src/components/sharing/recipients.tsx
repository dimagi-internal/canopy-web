// How a team, an agent, a person or a workspace is marked wherever one is listed or picked: the share picker,
// the "Shared with" list, the people picker and the project pickers. One icon and one word per kind, so an
// agent looks the same on every screen and a team is never mistaken for one.
import type { JSX } from 'react'
import { Bot, Building2, User, Users } from 'lucide-react'

import { cn } from 'canopy-ui/lib'

export type RecipientKind = 'team' | 'agent' | 'person' | 'workspace'

export const KIND_WORD: Record<RecipientKind, string> = { team: 'Team', agent: 'Agent', person: 'Person', workspace: 'Workspace' }

const ICON = { team: Users, agent: Bot, person: User, workspace: Building2 } as const
const TONE: Record<RecipientKind, string> = {
  team: 'text-foreground-secondary',
  agent: 'text-primary',
  person: 'text-info',
  workspace: 'text-muted-foreground',
}

/** The kind's icon. Decorative beside a name (the name says who); `labelled` gives it the kind's word, for a
 *  screen reader and as a tooltip, where nothing else on the row says what kind it is. */
export function RecipientIcon({ kind, labelled, className }: { kind: RecipientKind; labelled?: boolean; className?: string }): JSX.Element {
  const Icon = ICON[kind]
  const icon = <Icon aria-hidden="true" data-kind={kind} className={cn('size-3.5 shrink-0', TONE[kind], className)} />
  if (!labelled) return icon
  return <span role="img" aria-label={KIND_WORD[kind]} title={KIND_WORD[kind]} className="inline-flex shrink-0">{icon}</span>
}
