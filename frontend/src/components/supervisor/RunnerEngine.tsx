import { useState, type JSX } from 'react'
import { Segmented } from 'canopy-ui/ui'
import { setRunnerEngine, type RunnerEngine as Engine, type RunnerOut } from '@/api/harness'
import { SettingRow } from '@/components/objectPage/SettingRow'

// The session runtime switch: whether this laptop runner opens
// NEW sessions in emdash, in the Claude desktop app's Code tab, or runs them
// itself headless (`claude-cli`, which a person can later open in the desktop
// app). The runner reads the setting off its next heartbeat (a few seconds), so
// there is nothing to restart; sessions already running keep going where they
// are, and routing is the same either way. Owner or runner admins, like flags.
const OPTIONS: { value: Engine; label: string }[] = [
  { value: 'emdash', label: 'emdash' },
  { value: 'claude-desktop', label: 'Claude desktop' },
  { value: 'claude-cli', label: 'Claude CLI' },
]

export function RunnerEngine({
  runner,
  onChange,
}: {
  runner: RunnerOut
  onChange: (fresh: RunnerOut) => void
}): JSX.Element {
  const current = (runner.engine || 'emdash') as Engine
  const [saving, setSaving] = useState<Engine | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const choose = (engine: Engine) => {
    if (saving) return
    setSaving(engine)
    setErr(null)
    setRunnerEngine(runner.id, engine)
      .then(onChange)
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not change the runtime'))
      .finally(() => setSaving(null))
  }

  return (
    <SettingRow
      label="Session runtime"
      testId="runner-engine"
      help="Where new sessions open. Takes effect within seconds; running sessions stay where they are."
      control={<Segmented label="Session runtime" value={current} options={OPTIONS} onChange={choose} disabled={saving !== null} />}
    >
      {err && <p className="text-[12px] text-destructive" data-testid="runner-engine-error">{err}</p>}
    </SettingRow>
  )
}
