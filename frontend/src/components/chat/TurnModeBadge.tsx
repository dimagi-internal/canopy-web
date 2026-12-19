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
      // Outlined, not filled: beside a filled agent chip it reads as a property
      // of the session, not a second name.
      className={`shrink-0 rounded border px-1.5 py-px text-[11px] leading-4 font-medium ${
        mode === 'auto' ? 'border-primary/40 text-primary' : 'border-border text-foreground-secondary'
      }`}
    >
      {approvalModeLabel(mode)}
    </span>
  )
}
