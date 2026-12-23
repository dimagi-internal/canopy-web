import { useEffect, useRef, useState, type JSX } from 'react'
import { Switch } from 'canopy-ui/ui'
import { setRunnerFlags, type RunnerOut } from '@/api/harness'
import { SettingRow } from '@/components/objectPage/SettingRow'

// What this box's owner declares about it. Labelled with WHO is speaking, not
// "Guarantees": canopy cannot check a declaration, so it guarantees nothing.
//
// The list of declarable flags comes from the server (`known_flags`); this file
// keeps only the WORDING for each, so a flag the server learns before the UI does
// still renders (with a generic sentence) instead of vanishing.
//
// canopy cannot inspect a box's Claude keys, so every flag is a promise, and the
// sentence saying so sits beside the switch rather than in a help page.
const WORDS: Record<string, { label: string; sentence: string }> = {
  sensitive_data: {
    label: 'Sensitive data',
    sentence:
      'This box is set up for sensitive data: Claude runs only on a zero-data-retention (ZDR) API key, every turn runs under a locked profile, egress is limited to an allowlist of hosts, nothing is kept on the box after a turn, and it holds only agents that handle sensitive data. You are vouching for this; canopy cannot check the key.',
  },
}

// A flag that names a data mode counts only while the box itself reports that mode
// on its heartbeat (apps/harness/runner_requirements.py `FLAG_NEEDS_DATA_MODE`):
// a declared sensitive-data box that is not running in sensitive-data mode routes no
// sensitive work.
const NEEDS_DATA_MODE: Record<string, string> = { sensitive_data: 'sensitive_data' }

function notInForce(runner: RunnerOut, flag: string): boolean {
  const mode = NEEDS_DATA_MODE[flag]
  if (!mode || !runner.flags.includes(flag)) return false
  const caps = (runner.capabilities ?? {}) as Record<string, unknown>
  return caps.data_mode !== mode
}

function wordsFor(flag: string): { label: string; sentence: string } {
  return WORDS[flag] ?? { label: flag.toUpperCase(), sentence: 'You are vouching for this; canopy cannot check it.' }
}

export function RunnerFlags({
  runner,
  onChange,
}: {
  runner: RunnerOut
  onChange: (runner: RunnerOut) => void
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const alive = useRef(true)
  useEffect(() => () => { alive.current = false }, [])

  const toggle = (flag: string) => {
    const has = runner.flags.includes(flag)
    const next = has ? runner.flags.filter((f) => f !== flag) : [...runner.flags, flag]
    setBusy(true)
    setError(null)
    setRunnerFlags(runner.id, next)
      .then((updated) => onChange(updated))
      // The server's own words (an unknown flag is a 422 that names it).
      .catch((e: unknown) => { if (alive.current) setError(e instanceof Error ? e.message : 'Failed to update') })
      .finally(() => { if (alive.current) setBusy(false) })
  }

  // One row per flag in the Settings list, labelled with who is speaking: canopy
  // cannot check a declaration, so the row says it is the owner's word.
  return (
    <>
      {runner.known_flags.map((flag) => {
        const { label, sentence } = wordsFor(flag)
        const on = runner.flags.includes(flag)
        return (
          <SettingRow
            key={flag}
            label={`${label} \u2014 declared by the owner`}
            help={sentence}
            testId={`runner-flag-${flag}`}
            control={<Switch checked={on} onCheckedChange={() => toggle(flag)} disabled={busy} label={label} data-testid={`runner-flag-toggle-${flag}`} />}
          >
            {notInForce(runner, flag) && (
              <p className="text-[12px] text-warning" data-testid={`runner-flag-not-in-force-${flag}`}>
                Not in force: this box is not reporting sensitive-data mode, so it takes no sensitive
                conversations.
              </p>
            )}
          </SettingRow>
        )
      })}
      {error && <p className="text-[12px] text-destructive">{error}</p>}
    </>
  )
}
