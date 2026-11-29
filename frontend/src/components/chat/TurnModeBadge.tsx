import type { JSX } from 'react'

import { approvalModeHelp, approvalModeLabel } from '@/lib/vocabulary'

// Which approval mode this session runs in — fixed when it started, so its first
// claimed run's (apps/harness/turn_mode.py). Read-only: the agent-level switch is
// TurnModeChip (supervisor/AgentKpiCard). The sessions list shows every session,
// "Acts on its own" ones included, so this is how a session that asks first is told
// apart from an agent's own run. Nothing renders until a run has been claimed
// (`turn_mode` is "" then).
export function TurnModeBadge({ mode, testId }: { mode: string | undefined; testId?: string }): JSX.Element | null {
  if (mode !== 'manual' && mode !== 'auto') return null
  return (
    <span
      data-testid={testId}
      data-mode={mode}
      title={`Approval mode: ${approvalModeHelp(mode).toLowerCase()} (${mode})`}
      className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${
        mode === 'auto' ? 'bg-primary/10 text-primary' : 'bg-muted text-foreground'
      }`}
    >
      {approvalModeLabel(mode)}
    </span>
  )
}
