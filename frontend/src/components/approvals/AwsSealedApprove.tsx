import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import type { ApprovalCard } from '@/api/approvals'
import { getSealing, putSealedSession } from '@/api/awsSealed'
import { getKeyset } from '@/api/vault'
import { approveSealedGrant, machinesToSealTo, makeSealedSession, SealedSessionError, type SealedSession } from '@/aws/sealedSession'
import type { ZkRecipientsOut } from '@/api/vault'
import { TrustPeoplePrompt } from '@/components/vault/TrustPeoplePrompt'
import type { Endorser } from '@/vault/trust'
import { unlockVaultKey } from '@/vault/userKey'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import { useVaultUnlock } from '@/vault/useVaultUnlock'

type Step = { agent: string; request: number }

const until = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

/**
 * Approve a SEALED AWS grant (`agent.aws_role`, delivery sealed) with ONE passkey touch: the touch
 * that approves also opens your vault key, this browser makes the agent's AWS session with the
 * role's sealed key, and the approval carries it sealed to the agent's machines
 * (`aws/sealedSession.ts::approveSealedGrant`). canopy-web sees only ciphertext. Once approved, the
 * same button makes new keys for the grant (`renew`: one touch, `PUT …/sealed-session`).
 */
export function AwsSealedApprove({ card, step, comment, renew = false, onCard }: {
  card: ApprovalCard
  step: Step
  comment: string
  renew?: boolean
  onCard: (c: ApprovalCard) => void
}): JSX.Element {
  const vault = useVaultUnlock()
  const passphrase = useUnlockPrompt()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [people, setPeople] = useState<Endorser[] | null>(null)
  const [accept, setAccept] = useState<Set<string>>(new Set())
  const [done, setDone] = useState<SealedSession | null>(null)

  const approve = async (trusted: Set<string>) => {
    const out = await approveSealedGrant(card.id, comment, trusted, {
      keyset: getKeyset,
      sealing: () => getSealing(step.agent, step.request),
      unlockByPassphrase: (ks) => unlockVaultKey((ask) => passphrase.prompt({ ...ask, passkey: false }), ks),
    })
    if (out.kind === 'trust') return setPeople(out.people)
    setPeople(null)
    setDone(out.session)
    onCard(out.card)
  }

  const makeNewKeys = async (trusted: Set<string>) => {
    const sealing = await getSealing(step.agent, step.request)
    const me = await vault.unlock()
    const decided = await machinesToSealTo(sealing.machines as unknown as ZkRecipientsOut,
                                           { userId: me.userId, publicJwk: me.publicJwk }, trusted)
    if ('people' in decided) return setPeople(decided.people)
    setPeople(null)
    const session = await makeSealedSession(sealing, me, decided.to)
    await putSealedSession(step.agent, step.request, { value_zk: session.valueZk, expires_at: session.expiresAt })
    setDone(session)
  }

  const run = async (trusted = accept) => {
    setBusy(true)
    setError(null)
    try {
      await (renew ? makeNewKeys(trusted) : approve(trusted))
    } catch (e) {
      setError(e instanceof SealedSessionError || e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2" data-testid="aws-sealed-approve">
      {!done && (
        <p className="text-[12px] text-muted-foreground">
          Your browser makes {step.agent}&rsquo;s AWS keys with this role&rsquo;s sealed key and seals them to its
          machines: canopy-web never holds a usable key. One passkey touch {renew ? 'opens your vault key' : 'approves and opens your vault key'}.
        </p>
      )}
      {people && (
        <TrustPeoplePrompt people={people} whose={`${step.agent}'s`} busy={busy} onAccept={(ids) => {
          const next = new Set([...accept, ...ids])
          setAccept(next)
          void run(next)
        }} />
      )}
      {error && <p className="text-sm text-destructive" data-testid="aws-sealed-error">{error}</p>}
      {done ? (
        <p className="text-[13px] text-foreground" data-testid="aws-sealed-done">
          Keys made in this browser and sealed to {step.agent}&rsquo;s machines, until {until(done.expiresAt)}.
        </p>
      ) : (
        <Button disabled={busy || (!card.can_decide && !renew)} onClick={() => void run()} data-testid="aws-sealed-run">
          {renew ? 'Make new keys for this grant' : 'Approve and make the keys'}
        </Button>
      )}
      {vault.element}
      {passphrase.element}
    </div>
  )
}
