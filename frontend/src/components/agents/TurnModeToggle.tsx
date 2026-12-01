import { useState } from 'react'
import { setAgentTurnMode, type TurnMode } from '@/api/agents'
import { approvalModeLabel } from '@/lib/vocabulary'

const MODES: { mode: TurnMode; label: string; blurb: string }[] = [
  { mode: 'manual', label: approvalModeLabel('manual'), blurb: 'Outbound actions wait for your approval.' },
  { mode: 'auto', label: approvalModeLabel('auto'), blurb: 'Self-review-and-send; audit lands here on the board.' },
]

// The board-side autonomy switch. Turn mode is operational STATE, not repo
// config: the fleet turn procedure reads it at preflight, and this toggle is
// the one place a human flips it (the agent's own repo publish can't).
//
// It is the AGENT'S mode — the "Everything else" row of the turn-mode table
// (AgentTurnModeRules) — and a turn-mode rule may override it for one channel or
// one person. `compact` is that table cell: no blurb, since the table states what
// the modes mean once.
export function TurnModeToggle({
  agentSlug,
  initialMode,
  compact = false,
  onChange,
  onSaved,
  workspace,
}: {
  agentSlug: string
  /** The agent's workspace, when the page is under another. */
  workspace?: string
  initialMode: TurnMode
  compact?: boolean
  onChange?: (mode: TurnMode) => void
  /** After the server has the new mode (onChange fires before, optimistically). */
  onSaved?: () => void
}) {
  const [mode, setMode] = useState<TurnMode>(initialMode)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const flip = async (next: TurnMode) => {
    if (next === mode || busy) return
    setBusy(true)
    setError(null)
    const prev = mode
    setMode(next)
    onChange?.(next)
    try {
      await setAgentTurnMode(agentSlug, next, workspace)
      onSaved?.()
    } catch (e: unknown) {
      setMode(prev)
      onChange?.(prev)
      setError(e instanceof Error ? e.message : 'Failed to set turn mode')
    } finally {
      setBusy(false)
    }
  }

  const active = MODES.find((m) => m.mode === mode)

  return (
    <div>
      <div className="inline-flex rounded-md border border-border bg-input p-0.5" role="radiogroup" aria-label="Turn mode">
        {MODES.map((m) => (
          <button
            key={m.mode}
            type="button"
            role="radio"
            aria-checked={mode === m.mode}
            disabled={busy}
            onClick={() => void flip(m.mode)}
            data-testid={`turn-mode-${m.mode}`}
            className={`rounded font-medium transition-colors disabled:opacity-60 ${
              compact ? 'px-2 py-0.5 text-[11px]' : 'px-3 py-1 text-[12px]'
            } ${
              mode === m.mode
                ? 'bg-primary text-primary-foreground'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            {m.label}
          </button>
        ))}
      </div>
      {active && !compact && <p className="mt-1 text-[11px] text-muted-foreground">{active.blurb}</p>}
      {error && <p className="mt-1 text-[11px] text-destructive">{error}</p>}
    </div>
  )
}
