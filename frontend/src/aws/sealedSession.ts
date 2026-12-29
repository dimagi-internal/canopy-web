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
 *      whose RSA key carries an endorsement v3 by someone trusted (`zks3`), P-256 to one with no RSA
 *      key; `zks1` while a machine's CLI cannot read zk-v3 (`writers.sealTo`). A machine whose RSA key
 *      nobody trusted has endorsed is neither: canopy-web refuses a P-256 copy to it (the downgrade
 *      guard), so the approver confirms that key by its fingerprint first (`MachineKey`), and their
 *      endorsement goes with the approval (step 4) so they are asked once per agent;
 *   4. send the assertion with the sealed session (`attachment`): the server approves and stores it
 *      in one transaction, so a grant is never approved without its keys.
 * A keyset with no passkey seal opens with the passphrase first, then the touch approves.
 */
import { finishPasskeyApproval, beginPasskeyApproval, type ApprovalCard } from '@/api/approvals'
import type { AwsSealedHolder, AwsSealing } from '@/api/awsSealed'
import { addZkEndorsements, type VaultKeysetOut, type ZkEndorsementIn, type ZkRecipientsOut } from '@/api/vault'
import { endorseRsa } from '@/vault/endorsements'
import { touchWithPrf } from '@/vault/prf'
import { assess, changedKey, loadPins, newEndorsers, rsaOfRecipient, type Endorser, type Self } from '@/vault/trust'
import { prfCreds, unlockWithTouch, type Unlocked } from '@/vault/userKey'
import { RSA_OAEP_4096, type RsaJwk } from '@/vault/registry'
import { sealTo, type WriteTarget } from '@/vault/writers'
import type { PublicJwk } from '@/vault/zk'
import { openSealedValue } from '@/vault/registry'
import { assumeRole, type AwsKey, type StsRequest } from './sts'
import { charteredMachines, type ChartersIn } from './charters'

export class SealedSessionError extends Error {}

export interface SealedSession { valueZk: string; expiresAt: string }

/** Me, before my vault key is open: enough to decide who to seal to, so any question comes before a touch. */
export function selfOf(ks: VaultKeysetOut): Self {
  if (!ks.public_jwk) throw new SealedSessionError('Set up your vault key first (Settings → Security).')
  return { userId: ks.user_id, publicJwk: ks.public_jwk as unknown as PublicJwk }
}

/** An RSA key the machines named hold, that nobody this browser trusts has vouched for. */
export interface MachineKey { kid: string; machines: string[]; fleet?: MachineFleet }

/** The fleet those machines are in, as canopy-web names it (`aws_sealed.agent_devices`): words that
 *  tell the approver whose key they are asked about, never a reason to trust it. */
export interface MachineFleet {
  id: string; name: string; workspace: string; rsa_approved_by?: string; rsa_approved_at?: string | null
}

/** The machines to seal to, or what the approver must decide first: the people who vouched for
 *  them, or the machines' RSA keys. `confirmed`: the kids of RSA keys the approver has confirmed;
 *  those used are handed back as `vouch`, to endorse once the vault key is open. */
export async function machinesToSealTo(machines: ZkRecipientsOut, self: Self, accept: Set<string>,
                                       confirmed: Set<string> = new Set()):
    Promise<{ to: WriteTarget[]; vouch: string[] } | { people: Endorser[] } | { keys: MachineKey[] }> {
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
  if (devices.length) return withRsaKeys(machines, devices, new Map([...fleet.rsa, ...a.machineRsa]), confirmed)
  const people = [...newEndorsers(a)]
  for (const p of fleet.people) if (p.status === 'new' && !people.some((q) => q.by === p.by)) people.push(p)
  if (people.length) return { people }
  throw new SealedSessionError('No machine that runs this agent has a key anyone you trust has vouched for, so '
    + 'its keys cannot be sealed to it. An admin of the agent vouches for its machines on the agent\'s vault page.')
}

/** `devices` with the RSA key each is sealed to: one someone trusted vouched for (an endorsement, or a
 *  fleet charter that names it), or one the approver
 *  confirmed. Any other RSA key a machine has is asked about, never used and never passed over. */
async function withRsaKeys(machines: ZkRecipientsOut, devices: WriteTarget[],
                           trusted: Awaited<ReturnType<typeof assess>>['machineRsa'], confirmed: Set<string>):
    Promise<{ to: WriteTarget[]; vouch: string[] } | { keys: MachineKey[] }> {
  // A machine that cannot read zks3 makes the whole value zks1, which has no RSA entry to ask about.
  if (!devices.every((d) => d.readsV3 === true)) return { to: devices, vouch: [] }
  const to: WriteTarget[] = []
  const vouch = new Set<string>()
  const ask = new Map<string, MachineKey>()
  for (const d of devices) {
    const rows = machines.recipients.filter((r) => r.kind === 'device' && r.target === d.target)
    const named = (await Promise.all(rows.map(rsaOfRecipient))).filter((k) => k !== null)
    const rsa = d.rsa ?? trusted.get(d.target) ?? named.find((k) => confirmed.has(k.kid))
    if (rsa) {
      if (!d.rsa && !trusted.has(d.target)) vouch.add(rsa.kid)
      to.push({ ...d, rsa })
      continue
    }
    to.push(d)
    if (!named.length || !d.kemAlgs?.includes(RSA_OAEP_4096)) continue
    // A fleet's machines share one key: one question, naming each of them.
    const kid = named[named.length - 1].kid
    const names = rows.map((r) => (r.label ?? '').split(' · ')[0]).filter(Boolean)
    const fleet = rows.map((r) => (r as { fleet?: MachineFleet }).fleet).find(Boolean)
    ask.set(kid, { kid, ...(fleet ? { fleet } : {}), machines: [...new Set([...(ask.get(kid)?.machines ?? []), ...names])] })
  }
  return ask.size ? { keys: [...ask.values()] } : { to, vouch: [...vouch] }
}

/** My endorsement (v3) of each RSA key I just confirmed, so no writer has to ask me again. Never
 *  throws: without them the next approval only asks once more. */
export async function endorsementsOfKeys(machines: ZkRecipientsOut, me: Unlocked, kids: string[]): Promise<ZkEndorsementIn[]> {
  try {
    return await Promise.all(kids.map((k) => endorseRsa(me, machines.agent_id, 'device', k, k)))
  } catch {
    return []
  }
}

/** Store them by themselves, for a flow whose unlock already stepped up (`useVaultUnlock`): the route
 *  needs a recent step-up, so anywhere else this would ask for a second touch. */
export async function vouchForMachineKeys(machines: ZkRecipientsOut, me: Unlocked, kids: string[]): Promise<void> {
  const items = await endorsementsOfKeys(machines, me, kids)
  if (!items.length) return
  try {
    await addZkEndorsements(machines.agent, items)
  } catch {
    // Asked again at the next approval.
  }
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

/** What to ask STS, once it is sure that keys the approver read as limited will be: `limits` names calls, so
 *  `sts` must carry the policy that holds the keys to them. A canopy-web too old to say either way makes none. */
export function stsRequestOf(sealing: AwsSealing): StsRequest {
  const sts = sealing.sts as unknown as StsRequest
  if (!Array.isArray(sealing.limits)) {
    throw new SealedSessionError('canopy is being updated and could not say what these keys may do. No keys were made: try again in a few minutes.')
  }
  if (sealing.limits.length > 0 && !sts.policy) {
    throw new SealedSessionError('These keys must be limited to the calls the request names, but canopy sent no limits. No keys were made.')
  }
  return sts
}

/** Open the role key with the unlocked vault key, ask STS, seal the session to `to`. */
export async function makeSealedSession(sealing: AwsSealing, me: Unlocked, to: WriteTarget[],
                                        fetcher: typeof fetch = fetch.bind(globalThis)): Promise<SealedSession> {
  const sts = stsRequestOf(sealing)
  let key: AwsKey
  try {
    key = JSON.parse(await openSealedValue(sealing.key_value_zk, sealing.key_binding, sealing.key_name,
                                           'member', me.userId, me)) as AwsKey
  } catch {
    throw new SealedSessionError(`Your vault key does not open ${sealing.role}'s sealed key. `
      + 'Someone who holds it re-seals it for you (the Sealed AWS keys page).')
  }
  const session = await assumeRole(key, sts, fetcher)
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

export type Approved = { kind: 'trust'; people: Endorser[] } | { kind: 'keys'; keys: MachineKey[] } | { kind: 'approved'; card: ApprovalCard; session: SealedSession }

/** Approve sealed grant `cardId` with ONE passkey touch, its session made and sealed here and sent with it. */
export async function approveSealedGrant(cardId: number, comment: string, accept: Set<string>, deps: ApproveDeps,
                                         confirmed: Set<string> = new Set()):
    Promise<Approved> {
  const begin = deps.begin ?? beginPasskeyApproval
  const touch = deps.touch ?? touchWithPrf
  const unlock = deps.unlock ?? unlockWithTouch
  const finish = deps.finish ?? finishPasskeyApproval
  const ks = await deps.keyset()
  const sealing = await deps.sealing()
  stsRequestOf(sealing)  // before any question or touch
  const machines = sealing.machines as unknown as ZkRecipientsOut
  const decided = await machinesToSealTo(machines, selfOf(ks), accept, confirmed)
  if ('people' in decided) return { kind: 'trust', people: decided.people }
  if ('keys' in decided) return { kind: 'keys', keys: decided.keys }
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
  // Keys confirmed here are vouched for by this same approval, never by a call of its own.
  const endorsements = await endorsementsOfKeys(machines, me, decided.vouch)
  const card = await finish(cardId, touched.credential, {
    comment, attachment: { value_zk: session.valueZk, expires_at: session.expiresAt,
                           ...(endorsements.length ? { endorsements } : {}) } })
  return { kind: 'approved', card, session }
}
