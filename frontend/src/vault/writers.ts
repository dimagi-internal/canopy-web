/**
 * Writers choose the algorithm PER RECIPIENT (docs/design/crypto-agility.md § Mixed recipient
 * sets): the first alg of the recipient's policy list (`kem_algs`, which canopy-web resolves
 * from `CRYPTO_POLICY` for that kind of principal) that the recipient has a usable key for.
 *
 * - "rsa-oaep-4096" needs the recipient's RSA key: a person's bound by their P-256 key
 *   (verified here), a machine's once a person approved it (and, for a value sealed without
 *   the vault key, endorsed by someone the writer trusts: `trust.assess`).
 * - "ecdh-es" needs only the P-256 key every recipient has.
 *
 * The downgrade guard: once a recipient has a usable RSA key, no new ecdh-es wrap or entry is
 * made to it — if the policy allows no RSA for it, the write is refused rather than
 * downgraded. canopy-web holds the same rule at the write (`vault_engine.refuse_downgrade`).
 *
 * A sealed value is `zks3` (an alg per entry) when any entry is RSA and every machine among
 * its recipients runs a canopy CLI that reads zk-v3 (`reads_v3`, the vault-v3 CLI minimum);
 * otherwise `zks1`, as before.
 */
import { verifyRsaBinding } from './keysetV3'
import {
  ECDH_ES,
  RSA_OAEP_4096,
  SEALED_V3_PREFIX,
  bareInfo,
  sealEnvelope,
  sealInfoV3,
  type RsaJwk,
} from './registry'
import { b64u, sealValue, valueAad, wrapEcdhEs, type Recipient } from './zk'

const enc = new TextEncoder()

type Jwk = { x?: string; y?: string }

/** What a writer knows of one recipient. `kemAlgs`: its policy list, preferred first (absent
 *  from an older canopy-web: P-256 only). `rsa.binding`: a person's. `readsV3`: a machine's CLI
 *  reads zk-v3 (absent: unknown, read as no). */
export interface WriteTarget {
  kind: 'device' | 'member'
  target: string
  publicJwk: Jwk
  rsa?: { publicJwk: RsaJwk; kid: string; binding?: Record<string, unknown> }
  kemAlgs?: readonly string[]
  readsV3?: boolean
}

export class DowngradeRefused extends Error {
  constructor(what: string) {
    super(`${what} has an RSA-4096 key, and the policy allows no RSA for it: refusing to fall back to P-256.`)
    this.name = 'DowngradeRefused'
  }
}

/** The RSA key a write may use for `t`: present, and for a person bound by their P-256 key. */
export async function usableRsa(t: WriteTarget): Promise<WriteTarget['rsa'] | undefined> {
  if (!t.rsa) return undefined
  if (t.kind === 'member' && !(await verifyRsaBinding(t.target, t.publicJwk, t.rsa.publicJwk, t.rsa.binding))) {
    return undefined
  }
  return t.rsa
}

/** The alg to write to `t`, by its policy list and the keys it has. */
export async function kemFor(t: WriteTarget): Promise<typeof RSA_OAEP_4096 | typeof ECDH_ES> {
  // A canopy-web that names no policy list predates RSA writers: P-256, as it expects.
  if (!t.kemAlgs) return ECDH_ES
  const rsa = await usableRsa(t)
  for (const alg of t.kemAlgs) {
    if (alg === RSA_OAEP_4096 && rsa) return RSA_OAEP_4096
    if (alg === ECDH_ES) {
      if (rsa) throw new DowngradeRefused(`${t.kind} ${t.target}`)
      return ECDH_ES
    }
  }
  throw new Error(`no algorithm the policy allows can be written to ${t.kind} ${t.target}`)
}

/** A bare key wrap (a vault key to a device or member), by `t`'s alg. `v1Info(target)` is the
 *  wrap's zk-v1 info for the name the alg binds: a machine's ECDH thumbprint, or its RSA kid. */
export async function wrapKeyTo(key: Uint8Array, t: WriteTarget, v1Info: (keyName: string) => string,
                                ecdhName: string): Promise<Record<string, unknown>> {
  const alg = await kemFor(t)
  if (alg === RSA_OAEP_4096) {
    const rsa = t.rsa!
    const info = bareInfo(RSA_OAEP_4096, v1Info(t.kind === 'device' ? rsa.kid : ecdhName))
    return (await sealEnvelope(RSA_OAEP_4096, key, rsa.publicJwk, info, enc.encode(info))) as unknown as Record<string, unknown>
  }
  return (await wrapEcdhEs(key, t.publicJwk, v1Info(ecdhName))) as unknown as Record<string, unknown>
}

/** A value sealed to `targets` without the vault key: zks3 with an alg per entry when any entry
 *  is RSA and every machine reads zk-v3, else zks1. A machine's entry is named by the key it is
 *  sealed to (its RSA kid, or its ECDH thumbprint), a person's by their id. */
export async function sealTo(plaintext: string, agentId: string, name: string, kv: number,
                             targets: WriteTarget[]): Promise<string> {
  if (!targets.length) throw new Error('Nobody can read this agent yet: approve a device or set up your vault key.')
  const algs = await Promise.all(targets.map(kemFor))
  const v3 = algs.includes(RSA_OAEP_4096) && targets.every((t) => t.kind !== 'device' || t.readsV3 === true)
  if (!v3) {
    // No RSA entry, or a machine whose CLI cannot read zks3 is among the readers: zks1 (P-256),
    // which canopy-web allows to an RSA holder only in that second case (`zk_seal.refuse_downgrade`).
    return sealValue(plaintext, agentId, name, kv, targets.map(asRecipient))
  }
  const aad = valueAad(agentId, name, kv)
  const r = []
  for (let i = 0; i < targets.length; i++) {
    const t = targets[i], alg = algs[i]
    const entryTarget = t.kind === 'device' && alg === RSA_OAEP_4096 ? t.rsa!.kid : t.target
    const recipientKey = alg === RSA_OAEP_4096 ? t.rsa!.publicJwk : t.publicJwk
    const env = await sealEnvelope(alg, enc.encode(plaintext), recipientKey,
      sealInfoV3(agentId, name, kv, t.kind, entryTarget, alg), aad)
    r.push({ kind: t.kind, target: entryTarget, ...env })
  }
  return SEALED_V3_PREFIX + b64u(enc.encode(JSON.stringify({ v: 3, kv, r })))
}

const asRecipient = (t: WriteTarget): Recipient => ({ kind: t.kind, target: t.target, publicJwk: t.publicJwk })
