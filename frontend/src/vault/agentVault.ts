/** An agent's vault: wrap its key to people and machines, turn it on, grant, reveal, rotate, endorse, approve a machine. */
import { } from '@/auth/webauthn'
import {
  addZkWraps,
  enableZk,
  getKeyset,
  getZkState,
  putAgentZkPins,
  putZkValues,
  type ZkStateOut,
  type ZkTargetOut,
  type ZkWrapIn,
  type ZkWrapOut,
  type VaultKeysetOut,
} from '@/api/vault'
import { } from '@/api/problem'
import type { } from './trust'
import {
  decryptValue,
  deviceInfo,
  encryptValue,
  isSealed,
  valueDigest,
  type Recipient,
  memberInfo,
  randomBytes,
  recoveryCode,
  wrapRecovery,
} from './zk'
import { openSealedValue, unwrapKey, type Envelope, type RsaJwk } from './registry'
import { wrapKeyTo, type WriteTarget } from './writers'

import { type Unlock, type Unlocked } from './userKey'
import { hasRecoveryCode } from './userKeySetup'

import { type Endorsable, endorsableOf, selfReader } from './endorsements'
import { carryRecord, recordGranted, selfTarget, withMyCharters } from './agentKeyOps'
import { addPeople } from './record'

import { endorseQuietly, endorsementsFor } from './endorsements'

type Jwk = { x?: string; y?: string }

// ---- wrapping to targets ------------------------------------------------------------------

/** Who holds a wrap now or should: the public key to wrap to, per target. `rsa`: its
 *  RSA-4096 key as canopy-web names it (a machine's approved one; a person's with its binding). */
export interface Target {
  kind: 'device' | 'member'
  target: string
  publicJwk: Jwk
  ecdhJkt: string
  rsa?: { publicJwk: RsaJwk; kid: string; binding?: Record<string, unknown> }
  /** Its policy list, preferred first (`kem_algs`); absent from an older canopy-web: P-256 only. */
  kemAlgs?: readonly string[]
  /** A machine's CLI reads zk-v3 (`reads_v3`). */
  readsV3?: boolean
}

export function targetOf(t: ZkTargetOut | ZkWrapOut): Target | null {
  if (t.kind === 'recovery' || !t.target || !t.public_jwk) return null
  // No copy may be made to it now (a rotation campaign, or the vault's floor after one, allows
  // no alg its keys take): it is left out, never given an older kind of copy.
  if (t.blocked) return null
  const rsa = t.rsa_kid && t.rsa_public_jwk
    ? { rsa: { publicJwk: t.rsa_public_jwk as unknown as RsaJwk, kid: t.rsa_kid,
               ...(t.rsa_binding ? { binding: t.rsa_binding as Record<string, unknown> } : {}) } }
    : {}
  return { kind: t.kind, target: t.target, publicJwk: t.public_jwk as Jwk, ecdhJkt: t.ecdh_jkt ?? '', ...rsa,
           ...(t.kem_algs ? { kemAlgs: t.kem_algs } : {}), ...(t.reads_v3 != null ? { readsV3: t.reads_v3 } : {}) }
}

/** The writer's own member target, from their keyset: their RSA key (bound) and the policy's
 *  list for a person, so their own copy is RSA too once they have one. */
export function ownTarget(ks: VaultKeysetOut): Target {
  const rsa = ks.rsa_kid && ks.rsa_public_jwk
    ? { rsa: { publicJwk: ks.rsa_public_jwk as unknown as RsaJwk, kid: ks.rsa_kid,
               binding: (ks.rsa_binding ?? {}) as Record<string, unknown> } }
    : {}
  return { kind: 'member', target: ks.user_id, publicJwk: ks.public_jwk as Jwk, ecdhJkt: '', ...rsa,
           ...(ks.kem_algs ? { kemAlgs: ks.kem_algs } : {}) }
}

/** The vault key wrapped to `t`, by the alg its policy and keys choose (`writers.kemFor`). */
export async function wrapTo(vk: Uint8Array, agentId: string, kv: number, t: Target): Promise<ZkWrapIn> {
  const wrap = await wrapKeyTo(vk, t,
    (name) => (t.kind === 'device' ? deviceInfo(agentId, kv, name) : memberInfo(agentId, kv, t.target)), t.ecdhJkt)
  return { kind: t.kind, target: t.target, wrap }
}

/** Every principal that should read the agent now, as a writer that seals without the vault key
 *  sees it (`writers.sealTo`). */
export function writeTargetsOf(state: ZkStateOut): WriteTarget[] {
  const out = new Map<string, WriteTarget>()
  for (const t of [...state.wraps.filter((w) => w.kv === state.kv && w.current), ...state.pending]) {
    const tg = targetOf(t)
    if (!tg) continue
    const target = tg.kind === 'device' ? tg.ecdhJkt : tg.target
    if (target) out.set(`${tg.kind}:${target}`, { ...tg, target })
  }
  return [...out.values()]
}

/** VK at the current kv, opened with the person's keyset. */
export async function openVk(state: ZkStateOut, me: Unlocked): Promise<Uint8Array> {
  const mine = state.wraps.find((w) => w.kind === 'member' && w.kv === state.kv && w.target === me.userId)
  if (!mine) throw new Error('You hold no wrap of this agent\'s vault key — ask a member to grant you, or recover with the code.')
  return unwrapKey(mine.wrap as unknown as Envelope, me, memberInfo(state.agent_id, state.kv, me.userId))
}

/** Every principal that should read the agent now — what a `zks1` value is
 *  sealed to (a device by its ECDH key's thumbprint, a person by user id). */
export function recipientsOf(state: ZkStateOut): Recipient[] {
  const out = new Map<string, Recipient>()
  for (const t of [...state.wraps.filter((w) => w.kv === state.kv && w.current), ...state.pending]) {
    const tg = targetOf(t)
    if (!tg) continue
    const target = tg.kind === 'device' ? tg.ecdhJkt : tg.target
    if (target) out.set(`${tg.kind}:${target}`, { kind: tg.kind, target, publicJwk: tg.publicJwk })
  }
  return [...out.values()]
}

/** A stored value's plaintext: `zk1` under VK, or `zks1` / `zks2` / `zks3` sealed to me. */
export async function openStored(state: ZkStateOut, vk: Uint8Array | null, me: Unlocked, name: string,
                          stored: string): Promise<string> {
  if (isSealed(stored)) return openSealedValue(stored, state.agent_id, name, 'member', me.userId, me)
  if (!vk) throw new Error(`${name} needs the vault key, which this agent does not have yet.`)
  return decryptValue(vk, state.agent_id, name, state.kv, stored)
}

/** What converting an agent's locked values did: re-encrypted under the vault key, or left
 *  (not sealed to me, so my keyset cannot open it). */
export interface ConvertResult {
  converted: string[]
  left: string[]
}

/**
 * Convert: re-encrypt every value of the agent still sealed to the readers of the moment it was
 * made (`zks1`/`zks3`) and sealed to me, as an ordinary `zk1` value under the vault key, so every
 * machine approved since can read it (docs/architecture/vault.md § How a value enters a vault).
 * One write for them all, compare-and-swap (`expect`): a value written meanwhile is refused
 * (`zk_value_changed`) rather than overwritten. Throws on any refusal; a value sealed only to
 * others is reported in `left`, never touched.
 */
export async function convertLocked(slug: string, unlock: Unlock, workspace?: string,
                                    signal?: AbortSignal): Promise<ConvertResult> {
  // Only the sealed values: canopy-web records a read of each value it hands over.
  const state = await getZkState(slug, true, workspace, true)
  if (state.kv === 0) throw new Error(`${slug} has no vault key yet: giving its first machine access makes one.`)
  const me = await unlock()
  const vk = await openVk(state, me)
  const values = []
  const left: string[] = []
  for (const [name, stored] of Object.entries(state.values ?? {})) {
    if (!isSealed(stored)) continue
    let plain: string
    try {
      plain = await openSealedValue(stored, state.agent_id, name, 'member', me.userId, me)
    } catch {
      left.push(name)  // not sealed to me: one of the people it is sealed to converts it
      continue
    }
    values.push({ name, value_zk: await encryptValue(vk, state.agent_id, name, state.kv, plain),
                  expect: await valueDigest(stored) })
  }
  signal?.throwIfAborted()
  if (values.length) await putZkValues(slug, { kv: state.kv, values }, workspace)
  return { converted: values.map((v) => v.name).sort(), left: left.sort() }
}

export async function freshRecovery(vk: Uint8Array, agentId: string, kv: number): Promise<{ wrap: ZkWrapIn; code: string }> {
  const r = randomBytes(32)
  const wrap = await wrapRecovery(vk, agentId, kv, r)
  return { wrap: { kind: 'recovery', target: null, wrap: wrap as unknown as Record<string, unknown> }, code: recoveryCode(r) }
}

// ---- the agent flows ------------------------------------------------------------------------

/** Everything turning ZK on needs, done but not yet sent: the recovery code
 *  to show, and `commit` to enable once it has been kept. Several agents can be
 *  prepared, their codes shown together, then committed. */
export interface PreparedZk {
  slug: string
  code: string
  kv: number
  commit: () => Promise<ZkStateOut>
}

export async function prepareTurnOnZk(slug: string, storedNames: string[], unlock?: Unlock,
                                      opts: { personRecovery?: boolean } = {}): Promise<PreparedZk> {
  const ks = await getKeyset()
  if (!ks.exists || !ks.public_jwk) throw new Error('Set up your vault key first (Settings → Security).')
  // An agent born zero-knowledge (kv 0) has only sealed values and no vault
  // key yet: this creates it, opening each sealed value with my keyset.
  const state = await getZkState(slug, true)
  if (state.kv !== 0) throw new Error('Zero-knowledge is already on for this agent.')
  const kv = 1
  const vk = randomBytes(32)
  let me: Unlocked | null = null
  const values: { name: string; value_zk: string }[] = []
  for (const name of storedNames) {
    const stored = state.values?.[name]
    if (!stored || !isSealed(stored)) throw new Error(`${name} is not sealed to you, so it cannot be moved under a new vault key.`)
    if (!unlock) throw new Error('Unlock your vault key to open the sealed values.')
    me = me ?? (await unlock())
    const plain = await openSealedValue(stored, state.agent_id, name, 'member', me.userId, me)
    values.push({ name, value_zk: await encryptValue(vk, state.agent_id, name, kv, plain) })
  }
  const wraps: ZkWrapIn[] = [await wrapTo(vk, state.agent_id, kv, ownTarget(ks))]
  // Everyone who reads the kv-0 values reads the new key too: at kv 0 `pending` is every eligible
  // reader, the set each sealed value went to (`writeTargetsOf`), checked by canopy-web as Grant
  // pending's targets are. So making the key locks nobody out and leaves nobody waiting.
  const pending = state.pending
  for (const p of pending) {
    const t = targetOf(p)
    if (t && !(t.kind === 'member' && t.target === ks.user_id)) wraps.push(await wrapTo(vk, state.agent_id, kv, t))
  }
  // What I wrap the vault key to, I vouch for (zk-v1 §7) — with the key this
  // flow already opened; giveAccess hands its (memoised) unlock in as well.
  const readers: Endorsable[] = [selfReader(ks.user_id, ks.public_jwk as Jwk),
    ...pending.map(targetOf).filter((t): t is Target => t !== null).map(endorsableOf)]
  const commit = async () => {
    const out = await enableZk(slug, { kv, wraps, values })
    const signer = me ?? (opts.personRecovery && unlock ? await unlock().catch(() => null) : null)
    if (signer) await endorseQuietly(slug, state.agent_id, signer, readers)
    // The vault's first key: start its keepers' record with me, who made it, everyone it went to
    // (as Grant pending records them) and my fleet charters.
    if (signer) {
      const people = addPeople([selfTarget(signer), ...pending])
      const charters = withMyCharters(signer, { agent: slug })
      await carryRecord(state, null, vk, signer, (b) => putAgentZkPins(slug, b), () => getZkState(slug),
        new Set(), async (body) => { await people(body); await charters(body) })
    }
    return out
  }
  // The person's one recovery code covers this agent (their member wrap opens
  // with it); only someone without one gets a code for this agent alone.
  if (opts.personRecovery || hasRecoveryCode(ks)) {
    return { slug, code: '', kv, commit }
  }
  const recovery = await freshRecovery(vk, state.agent_id, kv)
  wraps.push(recovery.wrap)
  return { slug, code: recovery.code, kv, commit }
}

/** Grant: unwrap VK with my keyset, wrap it for every pending target — or, with `only`,
 *  for those of them it picks (one person, on their confirm page). `workspace`: the agent's
 *  own, so every read and write of the grant is pinned to it from a page of any organisation.
 *  The copies and my vouches for them go in one request; `signal` abandons it. */
export async function grantPending(slug: string, unlock: Unlock,
                                   only?: (t: ZkTargetOut) => boolean, workspace?: string,
                                   signal?: AbortSignal): Promise<ZkStateOut> {
  const state = await getZkState(slug, false, workspace)
  const pending = only ? state.pending.filter(only) : state.pending
  const targets = pending.map(targetOf).filter((t): t is Target => t !== null)
  if (state.kv === 0 || !targets.length) return state
  const me = await unlock()
  const vk = await openVk(state, me)
  const wraps = await Promise.all(targets.map((t) => wrapTo(vk, state.agent_id, state.kv, t)))
  // What I wrap the vault key to, I vouch for (zk-v1 §7); best effort, as the grant stands either way.
  const endorsements = await endorsementsFor(state.agent_id, me,
    [selfReader(me.userId, me.publicJwk), ...targets.map(endorsableOf)]).catch(() => [])
  const out = await addZkWraps(slug, { kv: state.kv, wraps, ...(endorsements.length ? { endorsements } : {}) },
                               workspace, signal)
  signal?.throwIfAborted()
  await recordGranted(state, vk, [selfTarget(me), ...pending], (b) => putAgentZkPins(slug, b, workspace),
                      () => getZkState(slug, false, workspace), me)
  return out
}

