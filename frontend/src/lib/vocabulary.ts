// The words a person reads for values the API spells as enums: what triggered a
// run, an agent's approval mode, and where a session runs. One function per
// concept, so every screen says the same word (`docs/ui-vocabulary.md`). The raw
// value stays the API's; screens put it in a tooltip, never in the label.

/** What a run was triggered by, keyed by `Turn.origin`. */
const TRIGGER: Record<string, string> = {
  canopy_web_chat: 'Web',
  canopy_scheduler: 'Schedule',
  email: 'Email',
  slack: 'Slack',
  api: 'API',
  // ace-web posts runs through canopy's API like any other caller.
  ace_web: 'API',
  task: 'Task',
  // A person's own Claude Code session on their computer (`apps/harness/local_turns.py`).
  local: 'Claude Code',
  // A message a host site relayed from its own channel (WhatsApp, PersonalID).
  site_message: 'Site message',
}

/** A person's word for a run's trigger. An origin this does not know shows as itself. */
export function triggerLabel(origin: string | null | undefined): string {
  if (!origin) return '—'
  return TRIGGER[origin] ?? origin
}

/**
 * A rule's source in admin settings (routing, turn-mode and admission rules): the
 * same word as the trigger, except that a rule can tell ace-web apart from other
 * API callers, so it has to say which. Screens put the raw source in a tooltip.
 */
export function ruleSourceLabel(source: string | null | undefined): string {
  if (source === 'ace_web') return 'API (ace-web)'
  return triggerLabel(source)
}

/** How independently an agent may act, keyed by `turn_mode`. */
const APPROVAL_MODE: Record<string, { label: string; help: string }> = {
  manual: { label: 'Asks first', help: 'Waits for a person to approve before outbound actions' },
  auto: { label: 'Acts on its own', help: 'Acts without waiting for approval' },
}

/** "Asks first" / "Acts on its own"; "" for a mode that is not set yet. */
export function approvalModeLabel(mode: string | null | undefined): string {
  if (!mode) return ''
  return APPROVAL_MODE[mode]?.label ?? mode
}

/** One line on what the mode means, for a tooltip. */
export function approvalModeHelp(mode: string | null | undefined): string {
  if (!mode) return ''
  return APPROVAL_MODE[mode]?.help ?? ''
}

/**
 * Where a session or run runs: "Canopy cloud", or "<owner>'s computer" for a
 * laptop runner. `location` is the runner's (`local` / `cloud`); `ownerName` is
 * the runner owner's display name. "" when there is no runner yet.
 */
export function runsInLabel(location: string | null | undefined, ownerName?: string | null): string {
  if (!location) return ''
  if (location === 'cloud') return 'Canopy cloud'
  const owner = ownerName?.trim()
  return owner ? `${owner}'s computer` : 'A person’s computer'
}
