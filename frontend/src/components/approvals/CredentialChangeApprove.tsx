import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import type { ApprovalCard } from '@/api/approvals'
import { getCredentialChangeSealed, getKeyset, getZkState } from '@/api/vault'
import { approveCredentialChange } from '@/vault/credentialChange'
import { isPasskeyRefusal, PASSKEY_NOT_COMPLETED } from '@/vault/prf'
import { unlockVaultKey } from '@/vault/userKey'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'

type Step = { agent: string; request: number }

/**
 * Approve an agent's request to change its own vault (`agent.credential_change`) with ONE passkey
 * touch: the touch that approves also opens your vault key, this browser opens each value the agent
 * sealed and writes it under the agent's vault key, and the approval carries those
 * (`vault/credentialChange.ts`). canopy-web sees only ciphertext; you never see a value.
 */
export function CredentialChangeApprove({ card, step, comment, onCard }: {
  card: ApprovalCard
  step: Step
  comment: string
  onCard: (c: ApprovalCard) => void
}): JSX.Element {
  const passphrase = useUnlockPrompt()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const run = async () => {
    setBusy(true)
    setError(null)
    try {
      onCard(await approveCredentialChange(card.id, comment, {
        keyset: getKeyset,
        state: () => getZkState(step.agent, false, card.workspace),
        sealed: () => getCredentialChangeSealed(step.agent, step.request, card.workspace),
        unlockByPassphrase: (ks) => unlockVaultKey((ask) => passphrase.prompt({ ...ask, passkey: false }), ks),
      }))
    } catch (e) {
      setError(isPasskeyRefusal(e) ? PASSKEY_NOT_COMPLETED : e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2" data-testid="credential-change-approve">
      <p className="text-[12px] text-muted-foreground">
        Your browser opens each value {step.agent} sent and stores it under its vault key, so every machine that
        holds the key can read it. You never see a value. One passkey touch approves and opens your vault key.
      </p>
      {error && <p className="text-sm text-destructive" data-testid="credential-change-error">{error}</p>}
      <Button disabled={busy || !card.can_decide} onClick={() => void run()} data-testid="credential-change-run">
        Approve
      </Button>
      {passphrase.element}
    </div>
  )
}
