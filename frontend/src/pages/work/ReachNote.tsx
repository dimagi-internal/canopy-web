import type { JSX } from 'react'

import { useAgentName } from '@/components/people/ActorChip'

import { projectAgents, sayList, useProject } from './projectContext'

/** "Hal, Ada and Eva read this." — said wherever a change reaches them. */
export function ReachNote({ prefix = '' }: { prefix?: string }): JSX.Element {
  const { detail, workspace, lead } = useProject()
  const nameOf = useAgentName(workspace)
  const names = projectAgents(detail, lead).map(nameOf)
  return <>{prefix}{names.length ? `${sayList(names)} ${names.length === 1 ? 'reads' : 'read'} this.` : 'No agent reads this yet.'}</>
}
