import type { JSX } from 'react'
import { StatusBadge } from 'canopy-ui/ui'

import { projectStatusMeta } from '@/components/work/meta'

// The status chip a proposal card shows. An agent's "New project" is the
// Projects page's dialog with the agent as its lead (NewProjectDialog).

export function StatusChip({ status }: { status: string }): JSX.Element {
  const meta = projectStatusMeta(status)
  return <StatusBadge tone={meta.tone}>{meta.label}</StatusBadge>
}
