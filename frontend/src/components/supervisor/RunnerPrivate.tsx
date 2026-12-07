import { useState, type JSX } from 'react'
import { setRunnerPrivate, type RunnerOut } from '@/api/harness'
import { SettingRow } from '@/components/supervisor/SettingRow'
import { RunnerWhoItServesOptions, WHO_IT_SERVES } from '@/components/supervisor/RunnerWhoItServes'

// Who the runner works for — its owner's PRIVATE runner ("just me") or a shared one
// that also takes the agent turns routed to it ("my agents too"). The same two
// options, in the same words, as the pairing page (`RunnerWhoItServes`). Owner only.
//
// Running as a lower role is not here on purpose: it is a property of one turn
// (`acts_as`), or of a client that puts itself in that mode, never a setting left on.
export function RunnerPrivate({
  runner,
  onChange,
}: {
  runner: RunnerOut
  onChange: (fresh: RunnerOut) => void
}): JSX.Element {
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const isPrivate = !!runner.private

  const choose = (next: boolean) => {
    if (saving || next === isPrivate) return
    setSaving(true)
    setErr(null)
    setRunnerPrivate(runner.id, next)
      .then(onChange)
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not change it'))
      .finally(() => setSaving(false))
  }

  return (
    <SettingRow
      label="Who it works for"
      testId="runner-private"
      help={isPrivate ? WHO_IT_SERVES.private.title : WHO_IT_SERVES.shared.title}
      control={null}
    >
      <RunnerWhoItServesOptions value={isPrivate} onChange={choose} disabled={saving} name={`runner-serves-${runner.id}`} />
      {err && <p className="text-[12px] text-destructive" data-testid="runner-private-error">{err}</p>}
    </SettingRow>
  )
}
