/**
 * A sealed grant's AWS session, made in the approver's browser (`apps/agents/aws_sealed.py`).
 *
 * Approving is ONE passkey touch (`approveSealedGrant`): the touch made on the approval's own
 * challenge also yields the PRF output that opens the approver's vault key. Then, before the
 * challenge lapses:
 *   1. open the role's key, sealed to the approver;
 *   2. ask STS for the agent's session, straight from this browser (`sts.ts`);
 *   3. seal the session to the agent's machines — only device keys endorsed by someone this browser
 *      trusts (`trust.assess`), decided BEFORE the touch, so a canopy-web that names a key of its own
 *      gets nothing and nobody is asked to trust anyone while a challenge ticks. A fleet machine counts
 *      when a trusted person's fleet charter for the agent's tree names its key (`charters.ts`): fleet
 *      boxes are vouched for per tree, never per device. RSA-4096 to a machine
 *      whose RSA key carries an endorsement v3 by someone trusted (`zks3`), else P-256; `zks1` while a
 *      machine's CLI cannot read zk-v3 (`writers.sealTo`);
 *   4. send the assertion with the sealed session (`attachment`): the server approves and stores it
 *      in one transaction, so a grant is never approved without its keys.
 * A keyset with no passkey seal opens with the passphrase first, then the touch approves.
 */
import { finishPasskeyApproval, beginPasskeyApproval, type ApprovalCard } from '@/api/approvals'
import type { AwsSealedHolder, AwsSealing } from '@/api/awsSealed'
import type { VaultKeysetOut, ZkRecipientsOut } from '@/api/vault'
import { touchWithPrf } from '@/vault/prf'
import { assess, changedKey, loadPins, newEndorsers, type Endorser, type Self } from '@/vault/trust'
import { prfCreds, unlockWithTouch, type Unlocked } from '@/vault/userKey'
import type { RsaJwk } from '@/vault/registry'
import { sealTo, type WriteTarget } from '@/vault/writers'
import type { PublicJwk } from '@/vault/zk'
import { openSealedValue } from '@/vault/registry'
import { assumeRole, type AwsKey, type StsRequest } from './sts'
import { charteredMachines, type ChartersIn } from './charters'

export class SealedSessionError extends Error {}

export interface SealedSession { valueZk: string; expiresAt: string }

export const selfOf = (ks: VaultKeysetOut): Self => ({ userId: ks.user_id, publicJwk: ks.public_jwk as unknown as PublicJwk })

/** The machines to seal to, or the people the approver must decide about first. */
export async function machinesToSealTo(machines: ZkRecipientsOut, self: Self, accept: Set<string>):
    Promise<{ to: WriteTarget[] } | { people: Endorser[] }> {
  const pins = loadPins()
  const a = await assess(machines, { self, pins, accept })
  // Fleet machines are vouched for by their tree's charter, not per device (`charters.ts`).
  const fleet = await charteredMachines(machines as unknown as ChartersIn, { self, pins, accept })
  const changed = changedKey(a) ?? fleet.people.find((p) => p.status === 'changed')
  if (changed) {
    throw new SealedSessionError(`${changed.email}'s vault key changed since this browser last saw it. `
      + 'Confirm the new key with them before sealing anything to the machines they vouch for.')
  }
  const devices: WriteTarget[] = a.sealTo.filter((r) => r.kind === 'device')
  const have = new Set(devices.map((d) => d.target))
  devices.push(...fleet.to.filter((d) => !have.has(d.target)))
  if (devices.length) return { to: devices }
  const people = [...newEndorsers(a)]
  for (const p of fleet.people) if (p.status === 'new' && !people.some((q) => q.by === p.by)) people.push(p)
  if (people.length) return { people }
  throw new SealedSessionError('No machine that runs this agent has a key anyone you trust has vouched for, so '
    + 'its keys cannot be sealed to it. An admin of the agent vouches for its machines on the agent\'s vault page.')
}

/** A role key's holder (an approver) as a writer seals to them, once their P-256 key is trusted:
 *  their RSA key goes with its binding, and is sealed to only if the binding verifies against
 *  that P-256 key (`writers.usableRsa`); else P-256. */
export function holderTarget(h: AwsSealedHolder): WriteTarget {
  return {
    kind: 'member', target: h.user_id, publicJwk: h.public_jwk as unknown as PublicJwk,
    ...(h.rsa_kid && h.rsa_public_jwk
      ? { rsa: { publicJwk: h.rsa_public_jwk as unknown as RsaJwk, kid: h.rsa_kid, binding: h.rsa_binding ?? undefined } }
      : {}),
    ...(h.kem_algs ? { kemAlgs: h.kem_algs } : {}),
  }
}

/** Open the role key with the unlocked vault key, ask STS, seal the session to `to`. */
export async function makeSealedSession(sealing: AwsSealing, me: Unlocked, to: WriteTarget[],
                                        fetcher: typeof fetch = fetch.bind(globalThis)): Promise<SealedSession> {
  let key: AwsKey
  try {
    key = JSON.parse(await openSealedValue(sealing.key_value_zk, sealing.key_binding, sealing.key_name,
                                           'member', me.userId, me)) as AwsKey
  } catch {
    throw new SealedSessionError(`Your vault key does not open ${sealing.role}'s sealed key. `
      + 'Someone who holds it re-seals it for you (the Sealed AWS keys page).')
  }
  const session = await assumeRole(key, sealing.sts as unknown as StsRequest, fetcher)
  const valueZk = await sealTo(JSON.stringify(session), sealing.session_binding, sealing.session_name,
                               sealing.kv ?? 0, to)
  return { valueZk, expiresAt: session.Expiration }
}

export interface ApproveDeps {
  keyset: () => Promise<VaultKeysetOut>
  sealing: () => Promise<AwsSealing>
  /** The passphrase route, for a keyset no passkey opens. */
  unlockByPassphrase: (ks: VaultKeysetOut) => Promise<Unlocked>
  begin?: typeof beginPasskeyApproval
  touch?: typeof touchWithPrf
  unlock?: typeof unlockWithTouch
  finish?: typeof finishPasskeyApproval
  fetcher?: typeof fetch
}

export type Approved = { kind: 'trust'; people: Endorser[] } | { kind: 'approved'; card: ApprovalCard; session: SealedSession }

/** Approve sealed grant `cardId` with ONE passkey touch, its session made and sealed here and sent with it. */
export async function approveSealedGrant(cardId: number, comment: string, accept: Set<string>, deps: ApproveDeps):
    Promise<Approved> {
  const begin = deps.begin ?? beginPasskeyApproval
  const touch = deps.touch ?? touchWithPrf
  const unlock = deps.unlock ?? unlockWithTouch
  const finish = deps.finish ?? finishPasskeyApproval
  const ks = await deps.keyset()
  const sealing = await deps.sealing()
  const decided = await machinesToSealTo(sealing.machines as unknown as ZkRecipientsOut, selfOf(ks), accept)
  if ('people' in decided) return { kind: 'trust', people: decided.people }
  const creds = prfCreds(ks)
  // No passkey opens this keyset: the passphrase first, so no challenge waits while it is typed.
  let me = creds.length ? null : await deps.unlockByPassphrase(ks)
  let touched = await touch(await begin(cardId), ks.prf_input, creds.length ? { allow: creds } : {})
  if (!me) {
    me = await unlock(ks, touched)
    if (!me) {
      // The passkey touched did not open the key (no PRF here): passphrase, then a fresh challenge.
      me = await deps.unlockByPassphrase(ks)
      touched = await touch(await begin(cardId), ks.prf_input)
    }
  }
  const session = await makeSealedSession(sealing, me, decided.to, deps.fetcher)
  const card = await finish(cardId, touched.credential, {
    comment, attachment: { value_zk: session.valueZk, expires_at: session.expiresAt } })
  return { kind: 'approved', card, session }
}
