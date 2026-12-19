import type { JSX } from 'react'
import type { RunnerOut } from '@/api/harness'

// WHETHER THIS BOX WRITES THE VAULT'S RSA COPIES (`RunnerOut.crypto_behind`,
// `canopy_release.rsa_writer`). While the downgrade guard is on, a box whose canopy CLI is
// too old has every vault-key copy it makes for an RSA holder refused: the copy waits,
// nothing breaks, nothing is granted. Its owner is the one who can fix it, so it is said
// here, on the box's own page. A box with no canopy CLI keeps no vault keys: a quiet line.

type Crypto = NonNullable<RunnerOut['crypto_behind']>

export function RunnerVaultKeysNotice({ crypto }: { crypto: Crypto | null | undefined }): JSX.Element | null {
  if (!crypto) return null
  if (!crypto.blocks) {
    return (
      <p className="mb-4 text-[12px] text-muted-foreground" data-testid="runner-vault-keys-no-cli">
        {crypto.note}
      </p>
    )
  }
  const headline =
    crypto.state === 'unknown' ? (
      'This machine has not re-reported its canopy version in days: it may be too old to use the new vault keys.'
    ) : (
      <>
        This machine&rsquo;s canopy is too old to use the new vault keys &mdash; run <code>canopy update</code> on it.
      </>
    )
  return (
    <div className="mb-4 rounded-lg border border-warning/50 bg-warning/5 p-3" data-testid="runner-vault-keys">
      <p className="text-[13px] font-medium text-foreground">{headline}</p>
      <p className="mt-1 text-[12px] text-foreground-secondary">{crypto.note}</p>
      <p className="mt-1 text-[11px] text-muted-foreground">
        {crypto.guard_on
          ? `Until it runs canopy ${crypto.min_cli} or later, vault keys it passes on to people and machines with an RSA key wait and are not granted.`
          : `It needs canopy ${crypto.min_cli} or later before the downgrade guard is turned on.`}
      </p>
    </div>
  )
}
