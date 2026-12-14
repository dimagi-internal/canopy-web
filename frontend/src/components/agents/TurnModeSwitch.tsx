import type { TurnMode } from '@/api/agents'
import { approvalModeLabel } from '@/lib/vocabulary'

const MODES: TurnMode[] = ['manual', 'auto']

// The one control for a turn mode, wherever one is chosen: the agent's own switch
// (TurnModeToggle, the "Everything else" row) and every turn-mode rule
// (AgentTurnModeRules). It only draws the choice; the caller saves it.
export function TurnModeSwitch({
  value,
  onSelect,
  disabled = false,
  compact = false,
  label = 'Turn mode',
  testIdPrefix = 'turn-mode',
}: {
  value: TurnMode
  onSelect: (mode: TurnMode) => void
  disabled?: boolean
  compact?: boolean
  /** The radiogroup's accessible name. */
  label?: string
  /** Each option's test id is `<prefix>-<mode>`. */
  testIdPrefix?: string
}) {
  return (
    <div className="inline-flex rounded-md border border-border bg-input p-0.5" role="radiogroup" aria-label={label}>
      {MODES.map((m) => (
        <button
          key={m}
          type="button"
          role="radio"
          aria-checked={value === m}
          disabled={disabled}
          onClick={() => {
            if (m !== value) onSelect(m)
          }}
          data-testid={`${testIdPrefix}-${m}`}
          className={`rounded font-medium transition-colors disabled:opacity-60 ${
            compact ? 'px-2 py-0.5 text-[11px]' : 'px-3 py-1 text-[12px]'
          } ${value === m ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:text-foreground'}`}
        >
          {approvalModeLabel(m)}
        </button>
      ))}
    </div>
  )
}
