import type { JSX } from 'react'

/** One agent a picker may offer. `workspace` groups the list when the choices span more than one. */
export interface AgentChoice {
  readonly slug: string
  readonly name: string
  readonly workspace?: string | null
}

export const AGENT_PICKER_CLASS = 'rounded-md border border-input bg-background px-2 py-1 text-[13px] text-foreground'

/** THE agent dropdown. Every screen that has a person choose an agent uses it, so they all behave alike:
 *
 *  - the screen decides which agents it may offer (`agents`) and says, in `empty`, why there are none when
 *    there are none: the picker then shows that sentence instead of a dropdown with nothing in it;
 *  - choices from more than one workspace are grouped by workspace;
 *  - a saved choice that is no longer on the list stays visible, marked, rather than look unset. */
export function AgentPicker({
  agents,
  value,
  onChange,
  empty,
  label = 'Agent',
  placeholder = 'Choose an agent…',
  id,
  describedBy,
  required,
  disabled,
  withSlug,
  className = AGENT_PICKER_CLASS,
  testId,
}: {
  agents: readonly AgentChoice[]
  value: string
  onChange: (slug: string) => void
  /** Why there is nothing to choose, said in place of an empty dropdown (e.g. "Only agents of this workspace…"). */
  empty: string
  label?: string
  placeholder?: string
  id?: string
  describedBy?: string
  required?: boolean
  disabled?: boolean
  /** Show each agent's slug beside its name, for lists where two agents may share a name. */
  withSlug?: boolean
  className?: string
  testId?: string
}): JSX.Element {
  const gone = value !== '' && !agents.some((a) => a.slug === value)
  if (agents.length === 0 && !gone) {
    return (
      <p className="text-[12px] text-muted-foreground" data-testid={testId ? `${testId}-empty` : 'agent-picker-empty'}>
        {empty}
      </p>
    )
  }
  const workspaces = [...new Set(agents.map((a) => a.workspace ?? ''))]
  const option = (a: AgentChoice) => (
    <option key={a.slug} value={a.slug}>{withSlug ? `${a.name} (${a.slug})` : a.name}</option>
  )
  return (
    <select id={id} aria-label={id ? undefined : label} aria-describedby={describedBy} required={required}
            disabled={disabled} className={className} value={value} data-testid={testId}
            onChange={(e) => onChange(e.target.value)}>
      <option value="">{placeholder}</option>
      {gone && <option value={value}>{value} (you can&apos;t use this one now)</option>}
      {workspaces.length > 1
        ? workspaces.map((w) => (
            <optgroup key={w} label={w}>{agents.filter((a) => (a.workspace ?? '') === w).map(option)}</optgroup>
          ))
        : agents.map(option)}
    </select>
  )
}
