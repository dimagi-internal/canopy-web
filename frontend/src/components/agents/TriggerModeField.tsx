import type { JSX } from 'react'
import type { TriggerKind } from '@/api/triggers'

export type TurnMode = '' | 'manual' | 'auto'
/** What the agent's own rules do now, as the server worked it out: undefined while it loads, null when it could not be read. */
export type OwnRules = 'manual' | 'auto' | null | undefined

/** The agent's rules can differ by what starts a run, so "right now" says which it means. */
const STARTS: Record<TriggerKind, string> = {
  cron: 'on a schedule', inbound_mail: 'for mail from one sender', mailbox: 'for mail from anybody',
}

/**
 * Whether the trigger's runs ask a person first. The choice that matters most in the form, so each
 * option says what it does, and "follow the agent's own rules" says what those do NOW.
 */
export function TriggerModeField({ agentName, value, onChange, ownRules, starts, offerAuto }: {
  agentName: string
  value: TurnMode
  onChange: (v: TurnMode) => void
  ownRules: OwnRules
  /** What starts it: the rules may differ by it, and acting unasked on anybody's mail is worth a warning. */
  starts: TriggerKind
  /** Only an agent admin may choose it, and never for mail from anybody. */
  offerAuto: boolean
}): JSX.Element {
  const now = ownRules === 'auto' ? `Right now, ${STARTS[starts]}: acts on its own, without asking.`
    : ownRules === 'manual' ? `Right now, ${STARTS[starts]}: asks first.`
      : ownRules === null ? 'Could not check what they do now.' : 'Checking what they do now…'
  const options: { value: TurnMode; label: string; says: string }[] = [
    { value: 'manual', label: 'Ask a person first (manual)', says: 'It prepares the reply or action, then waits for a yes. You find it, and answer, in the run under Activity.' },
    { value: '', label: `Follow ${agentName}'s own rules`, says: `${now} You change them in Settings, under Turn mode.` },
    ...(offerAuto ? [{ value: 'auto' as const, label: 'Act on its own (auto)', says: 'It replies and acts with nobody checking first.' }] : []),
  ]
  const risky = starts === 'mailbox' && value === '' && ownRules !== 'manual'
  return (
    <fieldset className="mb-4">
      <legend className="mb-1.5 text-[13px] font-medium text-foreground">Before it replies or acts</legend>
      <div className="flex flex-col gap-1">
        {options.map((o) => ({ ...o, id: `trigger-mode-${o.value || 'own'}` })).map((o) => (
          <label key={o.id} className="flex min-h-11 cursor-pointer items-start gap-2 py-1 text-[13px] text-foreground sm:min-h-0">
            <input type="radio" name="trigger-mode" value={o.value} checked={value === o.value}
              onChange={() => onChange(o.value)} className="mt-0.5 size-4 shrink-0" aria-labelledby={o.id} aria-describedby={`${o.id}-says`} />
            <span>
              <span id={o.id}>{o.label}</span>
              <span id={`${o.id}-says`} className="block text-[12px] text-muted-foreground">{o.says}</span>
            </span>
          </label>
        ))}
      </div>
      <div aria-live="polite">
        {risky && (
          <p className="mt-1 rounded border border-warning/30 bg-warning/10 px-2 py-1.5 text-[12px] text-warning">
            {ownRules === 'auto'
              ? `Warning: anybody can write to this address, and ${agentName} would answer them with nobody checking first.`
              : `Warning: anybody can write to this address, and ${agentName} may answer them with nobody checking first.`}
          </p>
        )}
      </div>
    </fieldset>
  )
}
