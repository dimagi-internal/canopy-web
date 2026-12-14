// The words a person reads for values the API spells as enums: what triggered a
// run, an agent's approval mode, and where a session runs. One function per
// concept, so every screen says the same word (`docs/ui-vocabulary.md`). The raw
// value stays the API's; screens put it in a tooltip, never in the label.

/**
 * What a run was triggered by, keyed by `Turn.origin`. The server says the same
 * words for admission rules (`apps/admission/rules.py` `_ORIGIN`);
 * `tests/test_trigger_words.py` pins the two maps equal.
 */
const TRIGGER: Record<string, string> = {
  canopy_web_chat: 'Web',
  canopy_scheduler: 'Schedule',
  email: 'Email',
  slack: 'Slack',
  api: 'API',
  // ace-web posts runs through canopy's API, but it is its own source: Activity's
  // Trigger filter and every rule list offer it beside plain API, so it says which.
  ace_web: 'API (ace-web)',
  task: 'Task',
  // A person's own Claude Code session on their computer (`apps/harness/local_turns.py`).
  local: 'Local',
  // A message a host site relayed from its own channel (WhatsApp, PersonalID).
  site_message: 'Site',
}

/** A person's word for a run's trigger. An origin this does not know shows as itself. */
export function triggerLabel(origin: string | null | undefined): string {
  if (!origin) return '—'
  return TRIGGER[origin] ?? origin
}

/** A rule's source in admin settings (routing, turn-mode and admission rules): its trigger word. */
export const ruleSourceLabel = triggerLabel

/** How independently an agent may act, keyed by `turn_mode`. */
const APPROVAL_MODE: Record<string, { label: string; help: string }> = {
  manual: { label: 'Asks first (manual)', help: 'Waits for a person to approve before outbound actions' },
  auto: { label: 'Acts on its own (auto)', help: 'Acts without waiting for approval' },
}

/** "Asks first (manual)" / "Acts on its own (auto)"; "" for a mode that is not set yet. The
 * code word stays in brackets so the screen matches the docs, the API and the CLI. */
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
