import type { JSX, ReactNode } from 'react'
import { clsx } from 'clsx'

import type { ChatSession } from '@/api/chat'
import { StateDot } from './StateDot'
import { bundleTitle } from './sessionBundle'
import { sessionDisplay } from './sessionDisplay'
import { statusWord } from '@/lib/statusWords'

/** The heading of one team email's sessions: the team and subject, and where each
 *  agent stands. It folds and opens the sessions under it. */
export function BundleHeader({ groupKey, rows, folded, onToggle, agentName, aside, className }: {
  groupKey: string
  rows: readonly ChatSession[]
  folded: boolean
  onToggle: () => void
  agentName: (slug: string | null) => string | null | undefined
  aside?: ReactNode
  className?: string
}): JSX.Element {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={!folded}
      data-testid={`session-${groupKey}`}
      className={clsx('flex w-full min-w-0 flex-col gap-1 px-3 py-2.5 text-left hover:bg-muted', className)}
    >
      <span className="flex w-full min-w-0 items-center gap-1.5 text-sm font-medium text-foreground">
        <span aria-hidden className="w-3 shrink-0 text-muted-foreground">{folded ? '▸' : '▾'}</span>
        <span className="truncate">{bundleTitle(rows)}</span>
        <span className="shrink-0 text-xs font-normal text-muted-foreground">team</span>
        {aside && <span className="ml-auto shrink-0 text-xs font-normal text-muted-foreground">{aside}</span>}
      </span>
      <span className="flex flex-wrap gap-x-3 gap-y-0.5 pl-[18px] text-xs text-muted-foreground">
        {rows.map((s) => {
          const display = sessionDisplay(s)
          return (
            <span key={s.id} className="flex items-center gap-1">
              <StateDot tone={display.tone} />
              {agentName(s.agent_slug ?? null) ?? s.agent_slug}: {statusWord('session', display.label).label}
            </span>
          )
        })}
      </span>
    </button>
  )
}
