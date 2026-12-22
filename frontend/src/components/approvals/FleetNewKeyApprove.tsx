import { useEffect, useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import type { ApprovalCard } from '@/api/approvals'
import { getFleetCharter, getFleetCharterVaults } from '@/api/runnerFleets'
import { scopedPath } from '@/lib/scopedLinks'
import { getKeyset } from '@/api/vault'
import type { VaultsLeft } from '@/vault/charterVaults'
import { approveFleetNewKey } from '@/vault/fleetNewKey'
import { isPasskeyRefusal, PASSKEY_NOT_COMPLETED } from '@/vault/prf'
import { unlockVaultKey } from '@/vault/userKey'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'

type Step = { fleet: string; charters: string[] }

/**
 * Approve the new key of machines you already approved (`fleet.new_key`): one button, one passkey
 * touch, every organisation. The browser confirms the machines' proof before it signs
 * (`vault/fleetNewKey.ts`), so there is no command to run and no fingerprint to compare.
 */
export function FleetNewKeyApprove({ card, step, comment, onCard }: {
  card: ApprovalCard
  step: Step
  comment: string
  onCard: (c: ApprovalCard) => void
}): JSX.Element {
  const passphrase = useUnlockPrompt()
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [left, setLeft] = useState<VaultsLeft | null>(null)
  // Leaving while the vaults are being updated stops it part way.
  useEffect(() => {
    if (!busy) return
    const stay = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', stay)
    return () => window.removeEventListener('beforeunload', stay)
  }, [busy])

  const run = async () => {
    setBusy(true)
    setError(null)
    try {
      const done = await approveFleetNewKey(card.id, step.charters, comment, {
        keyset: getKeyset,
        offers: () => getFleetCharter(step.fleet),
        vaults: (tree) => getFleetCharterVaults(step.fleet, tree),
        unlockByPassphrase: (ks) => unlockVaultKey((ask) => passphrase.prompt({ ...ask, passkey: false }), ks),
        progress: setNote,
      })
      if (done.left.failed.length || done.left.skipped.length) setLeft(done.left)
      else onCard(done.card)
    } catch (e) {
      setNote(null)
      setError(isPasskeyRefusal(e) ? PASSKEY_NOT_COMPLETED : e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  if (left) {
    return (
      <div className="w-full space-y-2 text-[13px]" data-testid="fleet-new-key-left">
        <p className="font-medium text-foreground">Approved.</p>
        {left.failed.length > 0 && (
          <p className="text-destructive" data-testid="fleet-new-key-failed">
            Not updated yet: {left.failed.join(', ')}.{' '}
            <Link className="underline" to={scopedPath(card.workspace, `/settings/topology/fleets/${step.fleet}`)}>
              Try these again on the fleet&rsquo;s page
            </Link>
          </p>
        )}
        {left.skipped.length > 0 && (
          <p className="text-muted-foreground" data-testid="fleet-new-key-skipped">
            Someone who manages these vaults approves the machines for them too: {left.skipped.join(', ')}.
          </p>
        )}
      </div>
    )
  }
  return (
    <div className="space-y-2" data-testid="fleet-new-key-approve">
      <p className="text-[12px] text-muted-foreground">
        The machines you approved sent proof that this key is theirs. Your browser checks it with your passkey
        before anything is approved.
      </p>
      {note && <p className="text-[12px] text-muted-foreground" data-testid="fleet-new-key-note">{note}</p>}
      {error && <p className="text-sm text-destructive" data-testid="fleet-new-key-error">{error}</p>}
      <Button disabled={busy || !card.can_decide} onClick={() => void run()} data-testid="fleet-new-key-run">
        {busy ? 'Approving…' : 'Approve'}
      </Button>
      {passphrase.element}
    </div>
  )
}
