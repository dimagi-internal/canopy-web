/**
 * Fleet machines a sealed AWS session may go to on the strength of a FLEET CHARTER.
 *
 * A fleet runner's key is vouched for once for its whole tree: a person signs
 * `canopy-vault/v1/charter|<tree>|<fleet>|<ecdh jkt>|<account>|<role arn>|<owner>|scope=tree|<issued>`
 * after comparing the fleet key's fingerprint (`zk.signCharter`). Keepers hand such a machine the
 * agent's vault on that charter, and the box's own AWS broker accepts it for read-only keys
 * (`runner/ec2/aws_broker.chartered`). A fleet machine never gets a per-device endorsement, so
 * `trust.assess` alone would leave every fleet box out of a sealed grant, and the box doing the
 * work could not open its keys.
 *
 * The same rule as an endorsement, checked HERE (`trust.ts`): a charter counts only when its
 * signature verifies under the signer's key, that key's thumbprint is recomputed, and the signer
 * is someone this browser trusts — the approver themself, a pinned person with the same key, or
 * one the approver accepts now. The charter must be for the agent's tree, scope=tree, and name
 * the recipient's ECDH key exactly. A changed key stops the seal as it does for endorsements.
 * Limit: the agent's tree is canopy-web's word (`tree_root`), as it is for the broker's caller;
 * the worst a lying server can do is pick another tree a trusted person chartered.
 */
import type { ZkRecipientOut } from '@/api/vault'
import type { Endorser, Pins, Self } from '@/vault/trust'
import type { WriteTarget } from '@/vault/writers'
import { jkt, verifySignature } from '@/vault/zk'

type Jwk = { x?: string; y?: string }

export interface ChartersIn {
  tree_root?: string
  charters?: { statement: string; by: string; by_email?: string; by_jkt: string; by_public_jwk?: Jwk | null; sig: string }[]
  recipients: ZkRecipientOut[]
}

const PREFIX = 'canopy-vault/v1/charter|'

/** The fleet key a charter approves for `tree`, or null when it is not a tree charter for it. */
export function charterKey(statement: string, tree: string): string | null {
  if (!tree || !statement.startsWith(PREFIX)) return null
  const parts = statement.split('|')
  if (parts.length !== 9 || parts[1] !== tree || parts[7] !== 'scope=tree' || !parts[3]) return null
  return parts[3]
}

/** Devices to seal to on a trusted signer's charter, and signers the approver has not decided about. */
export async function charteredMachines(data: ChartersIn, opts: { self: Self; pins: Pins; accept: Set<string> }):
    Promise<{ to: WriteTarget[]; people: Endorser[] }> {
  const tree = data.tree_root ?? ''
  const selfJkt = await jkt(opts.self.publicJwk)
  // Each device the server names, by the key it really is (a row that lies about its key is dropped).
  const devices = new Map<string, ZkRecipientOut>()
  for (const r of data.recipients) {
    if (r.kind === 'device' && (await jkt(r.public_jwk as Jwk)) === r.target) devices.set(r.target, r)
  }
  const signers = new Map<string, Endorser>()
  const trustedKeys = new Set<string>()
  for (const c of data.charters ?? []) {
    const key = charterKey(c.statement, tree)
    if (!key || !devices.has(key) || !c.by_public_jwk) continue
    const signer = await jkt(c.by_public_jwk)
    if (signer !== c.by_jkt || !(await verifySignature(c.by_public_jwk, c.sig, c.statement))) continue
    let status: Endorser['status'] = 'new'
    let was: string | undefined
    if (c.by === opts.self.userId) {
      status = signer === selfJkt ? 'self' : 'changed'
      if (status === 'changed') was = selfJkt
    } else if (opts.pins[c.by]) {
      status = opts.pins[c.by].jkt === signer ? 'pinned' : 'changed'
      if (status === 'changed') was = opts.pins[c.by].jkt
    } else if (opts.accept.has(c.by)) {
      status = 'accepted'
    }
    const en = signers.get(c.by) ?? { by: c.by, email: c.by_email ?? '', jkt: signer, status, covers: [] }
    if (en.jkt !== signer) en.status = 'changed'
    if (was) en.was = was
    en.covers.push(`device:${key}`)
    signers.set(c.by, en)
    if (en.status === 'self' || en.status === 'pinned' || en.status === 'accepted') trustedKeys.add(key)
  }
  const changed = [...signers.values()].filter((e) => e.status === 'changed')
  for (const e of changed) e.covers.forEach((c) => trustedKeys.delete(c.slice('device:'.length)))
  const to: WriteTarget[] = [...trustedKeys].map((k) => {
    const r = devices.get(k) as ZkRecipientOut
    // P-256 only: a charter names the fleet's ECDH key, not an RSA one. Its RSA key needs its own
    // endorsement or the approver's confirmation (`sealedSession.ts::machinesToSealTo`).
    return { kind: 'device', target: r.target, publicJwk: r.public_jwk as Jwk,
             ...(r.kem_algs ? { kemAlgs: r.kem_algs } : {}), ...(r.reads_v3 != null ? { readsV3: r.reads_v3 } : {}) }
  })
  return { to, people: [...signers.values()] }
}
