import { useEffect, useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import type { ApprovalCard } from '@/api/approvals'
import { getAwsGrant, getSealing, putSealedSession, type AwsRoleRequest } from '@/api/awsSealed'
import { getKeyset } from '@/api/vault'
import {
  approveSealedGrant, machinesToSealTo, makeSealedSession, SealedSessionError, selfOf, vouchForMachineKeys,
  type MachineKey, type SealedSession,
} from '@/aws/sealedSession'
import type { ZkRecipientsOut } from '@/api/vault'
import { ConfirmMachineKeysPrompt } from '@/components/vault/ConfirmMachineKeysPrompt'
import { TrustPeoplePrompt } from '@/components/vault/TrustPeoplePrompt'
import type { Endorser } from '@/vault/trust'
import { unlockVaultKey } from '@/vault/userKey'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import { useVaultUnlock } from '@/vault/useVaultUnlock'

type Step = { agent: string; request: number }

const until = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

const MINUTE = 60_000
/** STS makes keys for 15 minutes at least, and canopy-web takes keys that outlast the grant by at
 *  most 5 (`apps/agents/aws_sealed.py::store_session`), so a grant with less left than this cannot renew. */
const RENEWABLE_MS = 10 * MINUTE

/** Can new keys give this grant more time than the ones its machines hold? */
function renewable(grant: AwsRoleRequest, now: number): boolean {
  const ends = Date.parse(grant.expires_at ?? '')
  const keysEnd = Date.parse(grant.sealed_session_expires_at ?? '') || now
  return grant.status === 'approved' && ends - now > RENEWABLE_MS && ends - keysEnd > MINUTE
}

/**
 * Approve a SEALED AWS grant (`agent.aws_role`, delivery sealed) with ONE passkey touch: the touch
 * that approves also opens your vault key, this browser makes the agent's AWS session with the
 * role's sealed key, and the approval carries it sealed to the agent's machines
 * (`aws/sealedSession.ts::approveSealedGrant`). canopy-web sees only ciphertext. Once approved, the
 * panel (`renew`) says the keys are in place, and offers new ones (one touch, `PUT …/sealed-session`)
 * only while the grant outlasts them.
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
  const [keys, setKeys] = useState<MachineKey[] | null>(null)
  const [confirmed, setConfirmed] = useState<Set<string>>(new Set())
  const [done, setDone] = useState<SealedSession | null>(null)

  const [grant, setGrant] = useState<AwsRoleRequest | null>(null)

  useEffect(() => {
    if (!renew) return
    let live = true
    getAwsGrant(step.agent, step.request).then((g) => { if (live) setGrant(g ?? null) })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : 'Could not read this grant') })
    return () => { live = false }
  }, [renew, step.agent, step.request])

  const approve = async (trusted: Set<string>, kids: Set<string>) => {
    const out = await approveSealedGrant(card.id, comment, trusted, {
      keyset: getKeyset,
      sealing: () => getSealing(step.agent, step.request),
      unlockByPassphrase: (ks) => unlockVaultKey((ask) => passphrase.prompt({ ...ask, passkey: false }), ks),
    }, kids)
    setPeople(out.kind === 'trust' ? out.people : null)
    setKeys(out.kind === 'keys' ? out.keys : null)
    if (out.kind !== 'approved') return
    setDone(out.session)
    onCard(out.card)
  }

  const makeNewKeys = async (trusted: Set<string>, kids: Set<string>) => {
    const sealing = await getSealing(step.agent, step.request)
    const machines = sealing.machines as unknown as ZkRecipientsOut
    // Any question first, then the one touch.
    const decided = await machinesToSealTo(machines, selfOf(await getKeyset()), trusted, kids)
    setPeople('people' in decided ? decided.people : null)
    setKeys('keys' in decided ? decided.keys : null)
    if (!('to' in decided)) return
    const me = await vault.unlock()
    const session = await makeSealedSession(sealing, me, decided.to)
    await putSealedSession(step.agent, step.request, { value_zk: session.valueZk, expires_at: session.expiresAt })
    await vouchForMachineKeys(machines, me, decided.vouch)
    setDone(session)
  }

  const run = async (trusted = accept, kids = confirmed) => {
    setBusy(true)
    setError(null)
    try {
      await (renew ? makeNewKeys(trusted, kids) : approve(trusted, kids))
    } catch (e) {
      setError(e instanceof SealedSessionError || e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  const now = Date.now()
  const keysEnd = grant?.sealed_session_expires_at
  const held = renew && !done && grant?.status === 'approved' && !!keysEnd && Date.parse(keysEnd) > now
  const canRun = !renew || (!!grant && renewable(grant, now))

  return (
    <div className="space-y-2" data-testid="aws-sealed-approve">
      {held && (
        <p className="text-[13px] text-foreground" data-testid="aws-sealed-held">
          {step.agent} has its AWS keys until {until(keysEnd)}.{' '}
          {canRun ? `The grant runs until ${until(grant.expires_at ?? '')}: make new keys here if it needs them for longer.`
            : 'There is nothing more to do.'}
        </p>
      )}
      {!done && canRun && (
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
      {keys && (
        <ConfirmMachineKeysPrompt keys={keys} agent={step.agent} busy={busy} onConfirm={(kids) => {
          const next = new Set([...confirmed, ...kids])
          setConfirmed(next)
          void run(accept, next)
        }} />
      )}
      {error && <p className="text-sm text-destructive" data-testid="aws-sealed-error">{error}</p>}
      {done ? (
        <p className="text-[13px] text-foreground" data-testid="aws-sealed-done">
          Keys made in this browser and sealed to {step.agent}&rsquo;s machines, until {until(done.expiresAt)}.
        </p>
      ) : canRun && (
        <Button variant={renew ? 'outline' : 'default'} disabled={busy || (!card.can_decide && !renew)} onClick={() => void run()} data-testid="aws-sealed-run">
          {renew ? 'Make new keys for this grant' : 'Approve and make the keys'}
        </Button>
      )}
      {vault.element}
      {passphrase.element}
    </div>
  )
}
