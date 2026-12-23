/** What a lent agent may do with an account's tools in its runs, as the presets the API's tool classes make
 *  (`read`, `change`, `delete`, `reach`: reach is anything that reaches a person, such as sending or sharing).
 *  A guardrail on canopy's tools; what the account itself may do is the limit the provider enforces (`TOOLS_LIMIT`). */
export interface ToolPreset { label: string; classes: readonly string[] }

const READ: ToolPreset = { label: 'Read only', classes: ['read'] }
const CHANGE: ToolPreset = { label: 'Read and change', classes: ['read', 'change'] }
const PRESETS: readonly ToolPreset[] = [
  READ, CHANGE,
  { label: 'Everything except sending or sharing', classes: ['read', 'change', 'delete'] },
  { label: 'Everything', classes: ['read', 'change', 'delete', 'reach'] },
]
/** Providers none of whose tools send or share (`agent_calls._class_of`): the last two presets would be the same. */
const NOTHING_REACHES: Readonly<Record<string, readonly ToolPreset[]>> = {
  salesforce: [READ, CHANGE, { label: 'Read, change and delete', classes: ['read', 'change', 'delete'] }],
}

export function presetsFor(provider: string): readonly ToolPreset[] {
  return NOTHING_REACHES[provider] ?? PRESETS
}

/** The index in `presetsFor(provider)` of exactly these classes, or -1 for a set no preset names. */
export function presetOf(provider: string, classes: readonly string[]): number {
  // "Everything", stored before a provider had its own presets, is its last one; any other mix is shown as it is.
  const counted = provider in NOTHING_REACHES && classes.length === 4 ? classes.filter((c) => c !== 'reach') : classes
  const key = [...counted].sort().join(',')
  return presetsFor(provider).findIndex((p) => [...p.classes].sort().join(',') === key)
}

/** Said where an agent's access is chosen: how far the choice holds. */
export const TOOLS_LIMIT = "This limits canopy's tools. An agent that runs its own scripts can still do anything this account can, "
  + 'so for a firm limit, connect an account that has only the access you want to give.'
