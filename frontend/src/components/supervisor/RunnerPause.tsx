import { useState, type JSX } from 'react'
import { getRunner, pauseRunner, recheckRunnerCredentials, unpauseRunner, type RunnerOut } from '@/api/harness'
import { SettingRow, Switch } from '@/components/supervisor/SettingRow'

// Pause — the remote half of ~/.canopy/PAUSED, and the only way to park a box from
// a phone. Owner-only: POST /pause resolves through _runner_visibility_q, the same
// predicate can_manage reports. Switching it off asks why first (one more click);
// switching it back on is one click and clears the reason server-side, because a
// reason for a pause that is over is just stale text.
export function RunnerPause({
  runner,
  onChanged,
}: {
  runner: RunnerOut
  onChanged?: (fresh: RunnerOut) => void
}): JSX.Element {
  const [asking, setAsking] = useState(false)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [rechecked, setRechecked] = useState<string | null>(null)
  // A usage-cap pause: one the runner set on itself, with the reset as its unpause.
  const capped = runner.paused && !!runner.unpause_at && /Claude usage cap/.test(runner.paused_note ?? '')
  const cloud = runner.kind === 'cloud'

  const run = (call: Promise<RunnerOut>) => {
    setBusy(true)
    setErr(null)
    call
      .then((fresh) => {
        setNote('')
        setAsking(false)
        onChanged?.(fresh)
      })
      // Say it failed. A pause that silently didn't take is the expensive
      // failure here — you walk away believing an account stopped spending.
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not change pause state'))
      .finally(() => setBusy(false))
  }

  // The subscription was reset early: have the runner test its credentials now. A cloud
  // box would pause itself again if simply switched on, because it still has each
  // credential recorded as capped; this makes it ask them again.
  const checkAgain = () => {
    setBusy(true)
    setErr(null)
    recheckRunnerCredentials(runner.id)
      .then(async (r) => {
        setRechecked(r.within_seconds
          ? `${r.rechecking.join(', ')} will test ${r.rechecking.length > 1 ? 'their' : 'its'} credentials within ${Math.round(r.within_seconds / 60)} minutes and resume if one works.`
          : r.unpaused ? 'Resumed. If the account is still capped, it pauses itself again on its next run.'
            : 'Nothing to check: this pause is not a usage cap.')
        if (r.unpaused) onChanged?.(await getRunner(runner.id))
      })
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not ask the runner to check again'))
      .finally(() => setBusy(false))
  }

  const onSwitch = () => {
    if (runner.paused) run(unpauseRunner(runner.id))
    else setAsking((a) => !a)
  }

  return (
    <SettingRow
      label="Taking work"
      testId="runner-pause"
      help={
        runner.paused ? (
          <span data-testid="runner-pause-why">
            Paused{runner.paused_by_email ? <> by {runner.paused_by_email}</> : null}: {runner.paused_note || 'no reason given.'}{' '}
            {runner.unpause_at ? (
              <span data-testid="runner-unpause-at">
                Resumes on its own at {new Date(runner.unpause_at).toLocaleString()}
                {capped ? '. Reset the account’s usage already? Check again.' : '; switch it on to let it claim sooner.'}
              </span>
            ) : (
              <>Work only this runner could take is not run, and the agent&apos;s owner is told.</>
            )}
          </span>
        ) : (
          'Claims the work routed to it. Switch off to pause.'
        )
      }
      control={<Switch checked={!runner.paused} onChange={onSwitch} disabled={busy} label="Taking work" testId="runner-pause-toggle" />}
    >
      {asking && !runner.paused && (
        <div className="flex gap-2">
          <input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="Why? (e.g. token limit on this account)"
            maxLength={200}
            autoFocus
            data-testid="runner-pause-note"
            className="min-w-0 flex-1 rounded-md border border-input bg-background px-2 py-1 text-[12px] text-foreground placeholder:text-placeholder"
          />
          <button
            type="button"
            onClick={() => run(pauseRunner(runner.id, note.trim()))}
            disabled={busy}
            data-testid="runner-pause-confirm"
            className="rounded-md bg-primary px-2.5 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-50"
          >
            {busy ? '…' : 'Pause'}
          </button>
        </div>
      )}
      {capped && (
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={checkAgain}
            disabled={busy}
            title={cloud ? 'Test every Claude credential on this runner now (and on every runner sharing its list)'
              : 'Resume now; if the account is still capped, the runner pauses itself again'}
            data-testid="runner-recheck"
            className="rounded-md border border-border px-2.5 py-1 text-[12px] text-foreground hover:bg-muted disabled:opacity-50"
          >
            {busy ? '…' : 'Check again'}
          </button>
          {rechecked && <span className="text-[12px] text-foreground-subtle" data-testid="runner-recheck-result">{rechecked}</span>}
        </div>
      )}
      {err && <p className="text-[12px] text-destructive" data-testid="runner-pause-error">{err}</p>}
    </SettingRow>
  )
}
