import type { JSX } from 'react'
import { StatusBadge } from 'canopy-ui/ui'

import { statusWord, type StatusKind } from '@/lib/statusWords'

/**
 * A session's, a run's or a task's status as a chip: the person's word from
 * `statusWord`, in its tone. The raw value rides along as the tooltip, for whoever
 * needs the enum.
 */
export function StatusChip({
  kind,
  status,
  names,
  className,
}: {
  kind: StatusKind
  status: string
  /** A workspace's own names for task statuses. */
  names?: Partial<Record<string, string>> | null
  className?: string
}): JSX.Element {
  const word = statusWord(kind, status, names)
  return (
    <StatusBadge tone={word.tone} title={status} data-status={status} className={className}>
      {word.label}
    </StatusBadge>
  )
}
