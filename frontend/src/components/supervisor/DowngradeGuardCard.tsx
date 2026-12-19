import { useEffect, useState, type JSX } from 'react'
import {
  getDowngradeReadiness,
  type DowngradeReadinessOut,
  type DowngradeReadinessRunnerOut,
} from '@/api/harness'

// The downgrade guard's health, for SYSTEM superusers (`GET /api/crypto/downgrade-readiness`,
// `rotation_campaigns.downgrade_readiness`). While `CRYPTO_REFUSE_DOWNGRADE` is on, a runner
// whose canopy CLI cannot write RSA-4096 has its vault-key copies for RSA holders refused:
// they wait, nothing breaks, nothing is granted. Each behind box names its owner, the one who
// can run `canopy update` on it; its own runner page tells them too. Boxes with no canopy CLI
// keep no vault keys and are listed apart. The page passes `show` from the fleet hold's flags.

function who(r: DowngradeReadinessRunnerOut): string {
  if (r.owner_name && r.owner_email) return `${r.owner_name} · ${r.owner_email}`
  return r.owner_email || r.owner_name || 'no owner'
}

function Row({ r, tone }: { r: DowngradeReadinessRunnerOut; tone: string }): JSX.Element {
  return (
    <li className="flex flex-col gap-0.5 py-1.5" data-testid={`downgrade-guard-${r.state}`}>
      <span className="text-[13px] text-foreground">
        <span className="font-medium">{r.name}</span>
        <span className="text-muted-foreground"> · owner: {who(r)}</span>
      </span>
      <span className={`text-[12px] ${tone}`}>{r.note}</span>
    </li>
  )
}

export function DowngradeGuardCard({ show }: { show: boolean }): JSX.Element | null {
  const [guard, setGuard] = useState<DowngradeReadinessOut | null>(null)

  useEffect(() => {
    if (!show) return
    let cancelled = false
    getDowngradeReadiness()
      .then((g) => !cancelled && setGuard(g))
      .catch(() => !cancelled && setGuard(null))
    return () => {
      cancelled = true
    }
  }, [show])

  if (!show || guard === null) return null

  const counted = guard.runners - guard.no_cli.length
  const border = guard.on && guard.behind.length ? 'border-warning/50 bg-warning/5' : 'border-border bg-card'
  return (
    <div className={`flex flex-col gap-1 rounded-lg border p-3 ${border}`} data-testid="downgrade-guard-card">
      <span className="text-[11px] uppercase tracking-wide text-muted-foreground">Vault keys · system superusers</span>
      <p className="text-[13px] text-foreground" data-testid="downgrade-guard-summary">
        Downgrade guard: <span className="font-medium">{guard.on ? 'ON' : 'off'}</span> · {guard.current}/{counted}{' '}
        runners current (canopy CLI {guard.min_cli} or later)
        {guard.behind.length > 0 && ` · ${guard.behind.length} behind`}
      </p>
      <p className="text-[12px] text-muted-foreground">
        {guard.on
          ? 'A runner behind has its vault-key copies for RSA holders refused until its owner runs `canopy update` on it; its runner page tells them so.'
          : 'Off: nothing is refused yet. A runner behind would have its vault-key copies refused once it is on.'}
      </p>
      {guard.behind.length > 0 && (
        <ul className="flex flex-col divide-y divide-border">
          {guard.behind.map((r) => (
            <Row key={r.runner} r={r} tone="text-foreground-secondary" />
          ))}
        </ul>
      )}
      {guard.no_cli.length > 0 && (
        <>
          <p className="mt-1 text-[12px] text-muted-foreground">
            No canopy CLI (keep no vault keys, so not counted):
          </p>
          <ul className="flex flex-col divide-y divide-border">
            {guard.no_cli.map((r) => (
              <Row key={r.runner} r={r} tone="text-muted-foreground" />
            ))}
          </ul>
        </>
      )}
    </div>
  )
}
