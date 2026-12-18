/** What a lent agent may do with an account's MCP tools in its turns, as the presets the API's tool classes make
 *  (`read`, `change`, `delete`, `reach`: reach is anything that reaches a person, such as sending or sharing).
 *  A guardrail the agent's harness enforces; the account's scopes stay the limit the provider enforces. */
export const TOOL_PRESETS: readonly { label: string; classes: readonly string[] }[] = [
  { label: 'Read only', classes: ['read'] },
  { label: 'Read and change', classes: ['read', 'change'] },
  { label: 'Everything except sending or sharing', classes: ['read', 'change', 'delete'] },
  { label: 'Everything', classes: ['read', 'change', 'delete', 'reach'] },
]

/** The index in `TOOL_PRESETS` of exactly these classes, or -1 for a set no preset names. */
export function presetOf(classes: readonly string[]): number {
  const key = [...classes].sort().join(',')
  return TOOL_PRESETS.findIndex((p) => [...p.classes].sort().join(',') === key)
}
