import { Segmented } from 'canopy-ui/ui'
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
    <Segmented
      size={compact ? 'xs' : 'sm'}
      label={label}
      value={value}
      disabled={disabled}
      onChange={onSelect}
      options={MODES.map((m) => ({ value: m, label: approvalModeLabel(m), testId: `${testIdPrefix}-${m}` }))}
    />
  )
}
