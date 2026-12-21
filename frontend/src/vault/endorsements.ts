/** Endorsements (zk-v1 §7), sealing a value to endorsed readers, recovery with a code, and approving or vouching for a machine. */
import { approveRunnerDeviceKey, type RunnerDeviceKeyOut } from '@/api/deviceKeys'
import { } from '@/auth/webauthn'
import {
  addMyZkWraps,
  addZkEndorsements,
  addZkWraps,
  fulfilSecretRequest,
  getKeyset,
  getZkState,
  putZkValues,
  type ZkEndorsementIn,
  type ZkRecipientsOut,
  type ZkStateOut,
} from '@/api/vault'
import { } from '@/api/problem'
import type { Assessment } from './trust'
import {
  encryptValue,
  endorse,
  memberInfo,
  parseRecoveryCode,
  unwrapRecovery,
  type RecoveryWrap,
} from './zk'
import { ES256, RSA_OAEP_4096, RSA_PSS_4096, endorseMsgV3, signRsaPss, unwrapKey, type Envelope, type RsaJwk } from './registry'
import { rsaSigningKey } from './keysetV3'
import { jkt, signWithScalar } from './zk'

import { type UnlockPrompt, type Unlocked, stepUpAndUnlock, unlockVaultKey } from './userKey'

import { type Target, ownTarget, wrapTo } from './agentVault'
import { sealTo } from './writers'
import { giveAccess } from './agentKeyOps'

type Jwk = { x?: string; y?: string }

// ---- endorsements (zk-v1 §7) ----
//
// Whenever a person wraps the vault key to someone, they also sign "this key may
// read this agent" — so a writer who holds no vault key can check who a sealed
// value is for instead of trusting canopy-web's list (`./trust`).

/** A reader to vouch for. `rsa`: its RSA-4096 key, vouched for too (an endorsement v3, zk-v3 §7). */
export interface Endorsable { kind: 'device' | 'member'; target: string; publicJwk: Jwk; rsa?: { publicJwk: RsaJwk; kid: string } }

export const selfReader = (userId: string, publicJwk: Jwk): Endorsable => ({ kind: 'member', target: userId, publicJwk })

/** A wrap target as §6/§7 name it: a device by its ECDH thumbprint. */
export const endorsableOf = (t: Target): Endorsable =>
  ({ kind: t.kind, target: t.kind === 'device' ? t.ecdhJkt : t.target, publicJwk: t.publicJwk,
     ...(t.rsa ? { rsa: { publicJwk: t.rsa.publicJwk, kid: t.rsa.kid } } : {}) })

/** Sign and store; never throws (a grant must not fail on its receipt). `workspace`: the
 *  agent's own, so a page of another organisation reaches it. */
export async function endorseQuietly(slug: string, agentId: string, me: Unlocked, readers: Endorsable[],
                                     workspace?: string): Promise<number> {
  try {
    return await endorseReaders(slug, agentId, me, readers, workspace)
  } catch {
    return 0
  }
}

/** My signed vouches, with my own key, that each of `readers` may read the agent. */
export async function endorsementsFor(agentId: string, me: Unlocked, readers: Endorsable[]): Promise<ZkEndorsementIn[]> {
  if (!me.scalar) throw new Error('Unlock your vault key again to confirm who can read this agent.')
  const seen = new Set<string>()
  const items: ZkEndorsementIn[] = []
  for (const r of readers) {
    if (!r.target || seen.has(`${r.kind}:${r.target}`)) continue
    seen.add(`${r.kind}:${r.target}`)
    items.push(await endorse(me.scalar, me.publicJwk, agentId, r.kind, r.target, r.publicJwk))
    // A machine's RSA key is vouched for here; a person's is theirs through their own binding.
    if (r.rsa && r.kind === 'device') items.push(await endorseRsa(me, agentId, 'device', r.rsa.kid, r.rsa.kid))
  }
  return items
}

/** Vouch, with my own key, that each of `readers` may read the agent. */
export async function endorseReaders(slug: string, agentId: string, me: Unlocked, readers: Endorsable[],
                                     workspace?: string): Promise<number> {
  const items = await endorsementsFor(agentId, me, readers)
  return items.length ? (await addZkEndorsements(slug, items, workspace)).stored : 0
}

/** An endorsement v3 (zk-v3 §7) of a reader's RSA key: signed rsa-pss-4096 with my own RSA key
 *  when this unlock opened it (the policy's preferred), else es256 with my P-256 key. A machine
 *  is named by its RSA kid, a person by their id. */
export async function endorseRsa(me: Unlocked, agentId: string, kind: 'device' | 'member', target: string,
                                 keyKid: string): Promise<ZkEndorsementIn> {
  if (me.rsa) {
    const sig = await signRsaPss(await rsaSigningKey(me.rsa),
      endorseMsgV3(agentId, kind, target, RSA_OAEP_4096, keyKid, RSA_PSS_4096))
    return { kind, target, key_jkt: keyKid, by_jkt: me.rsa.kid, sig, v: 3, key_alg: RSA_OAEP_4096, sig_alg: RSA_PSS_4096 }
  }
  const sig = await signWithScalar(me.scalar!, me.publicJwk, endorseMsgV3(agentId, kind, target, RSA_OAEP_4096, keyKid, ES256))
  return { kind, target, key_jkt: keyKid, by_jkt: await jkt(me.publicJwk), sig, v: 3, key_alg: RSA_OAEP_4096, sig_alg: ES256 }
}

/**
 * Seal one value in this browser and store it — the seal card's write. Only
 * `zks1` leaves the page, sealed to the recipients `assess` verified. With a
 * request id it answers the agent's request; without, it is an admin's write.
 */
export async function sealAndStore(slug: string, name: string, plaintext: string, a: Assessment,
                                   requestId?: string): Promise<void> {
  if (!a.sealTo.length) throw new Error('Nobody you trust can read this agent yet — nothing was sent.')
  const value_zk = await sealTo(plaintext, a.agentId, name, a.kv, a.sealTo)
  if (requestId) await fulfilSecretRequest(slug, requestId, { kv: a.kv, value_zk })
  else await putZkValues(slug, { kv: a.kv, values: [{ name, value_zk }] })
}

/**
 * Store one value under the agent's vault key (`zk1`), when `me` holds a current copy of it
 * (`d.my_wrap`, docs/architecture/vault.md § How a value enters a vault): every machine and person
 * who holds the key reads it, now and later. Returns false, sending nothing, when `me` holds no
 * copy that opens; the caller then seals to the readers instead (`sealAndStore`).
 */
export async function storeUnderVaultKey(slug: string, name: string, plaintext: string, d: ZkRecipientsOut,
                                         me: Unlocked, requestId?: string): Promise<boolean> {
  if (!d.my_wrap || !d.kv) return false
  let vk: Uint8Array
  try {
    vk = await unwrapKey(d.my_wrap as unknown as Envelope, me, memberInfo(d.agent_id, d.kv, me.userId))
  } catch {
    return false
  }
  const value_zk = await encryptValue(vk, d.agent_id, name, d.kv, plaintext)
  if (requestId) await fulfilSecretRequest(slug, requestId, { kv: d.kv, value_zk })
  else await putZkValues(slug, { kv: d.kv, values: [{ name, value_zk }] })
  return true
}

/** Recover: open VK with the recovery code, wrap it to my keyset. */
export async function recoverWithCode(slug: string, code: string): Promise<ZkStateOut> {
  const secret = parseRecoveryCode(code)
  const [state, ks] = await Promise.all([getZkState(slug), getKeyset()])
  if (!ks.exists || !ks.public_jwk) throw new Error('Set up your vault key first (Settings → Security).')
  const rec = state.wraps.find((w) => w.kind === 'recovery' && w.kv === state.kv)
  if (!rec) throw new Error('This agent has no recovery wrap at its current vault key.')
  let vk: Uint8Array
  try {
    vk = await unwrapRecovery(rec.wrap as unknown as RecoveryWrap, state.agent_id, state.kv, secret)
  } catch {
    throw new Error('That recovery code does not open this agent\'s vault key (it may be from before a rotation).')
  }
  const wrap = await wrapTo(vk, state.agent_id, state.kv, ownTarget(ks))
  return addZkWraps(slug, { kv: state.kv, wraps: [wrap] })
}

/**
 * Approve a device key AND hand it every zero-knowledge vault key it will need
 * (`agents`, from the key's listing) — in ONE passkey touch: the assertion
 * that steps up for the approval also yields the PRF output that opens my
 * keyset. A keyset sealed only by a passphrase steps up as usual and then asks
 * for the passphrase (`prompt`). Returns the approved key and the agents
 * granted; an agent that fails to grant is left for the Grant button.
 */
export async function approveAndGrant(keyId: string, agents: string[], prompt: UnlockPrompt, vouch: readonly VouchAgent[] = []):
    Promise<{ key: RunnerDeviceKeyOut; granted: string[]; failed: string[]; vouched: string[] }> {
  let ks = agents.length || vouch.length ? await getKeyset() : null
  let me: Unlocked | null = ks ? await stepUpAndUnlock(ks) : null
  const key = await approveRunnerDeviceKey(keyId)
  const granted: string[] = [], failed: string[] = []
  const todo = key.zk_pending_agents ?? agents
  const toVouch = key.zk_vouch_agents ?? vouch
  if (!todo.length && !toVouch.length) return { key, granted, failed: [], vouched: [] }
  // The approved key's own lists are the truth: a box the listing named nothing for (a
  // workspace vault reaching a kv-0 agent, DIM-SA-W175) still gets its person's signature.
  ks = ks ?? (await getKeyset())
  if (!ks?.exists) return { key, granted, failed: [...todo], vouched: [] }
  me = me ?? (await unlockVaultKey(prompt, ks))
  // My own machine, for agents whose vault I am a member of but do not manage: I
  // cannot hand the key over, but my signature is what lets a keeper do it.
  const vouched = await vouchForMyMachine(key, toVouch, me)
  for (const slug of todo) {
    try {
      await giveAccess(slug, async () => me!)
      granted.push(slug)
    } catch {
      failed.push(slug)
      // I could not hand this agent's vault key over myself (I hold no copy of
      // it yet). Still vouch for the machine with my own key: a keeper — a
      // runner that holds the vault key — wraps only to endorsed machines, so
      // this is what lets it pass the key on without anyone being asked.
      await endorseMachine(slug, key, me!)
    }
  }
  return { key, granted, failed, vouched }
}

export type VouchAgent = { slug: string; agent_id: string; kv?: number; my_wrap?: Record<string, unknown> | null }

/**
 * Sign "this machine — mine — may read this agent" for each agent whose vault I am a
 * member of without managing it (`zk_vouch_agents`), and, when I hold my own copy of
 * its vault key (`my_wrap`), hand the key to the machine myself: nobody else is asked.
 * Without a copy, a keeper (a box that holds the vault key and works for a manager)
 * passes it on to the signed machine. Returns the slugs it signed for.
 */
export async function vouchForMyMachine(key: RunnerDeviceKeyOut, agents: readonly VouchAgent[], me: Unlocked): Promise<string[]> {
  if (!key.ecdh_jkt || !key.ecdh_public_jwk) return []
  const done: string[] = []
  for (const a of agents) {
    const n = await endorseQuietly(a.slug, a.agent_id, me, [machineReader(key)])
    if (n) done.push(a.slug)
    await grantMyMachine(key, a, me)
  }
  return done
}

/** Wrap the vault key to my own machine from MY copy of it; best effort (a keeper is the
 *  fallback), so a refusal or an old copy never fails the approval. */
export async function grantMyMachine(key: RunnerDeviceKeyOut, a: VouchAgent, me: Unlocked): Promise<boolean> {
  if (!a.my_wrap || !a.kv || !key.ecdh_jkt || !key.ecdh_public_jwk) return false
  try {
    const vk = await unwrapKey(a.my_wrap as unknown as Envelope, me, memberInfo(a.agent_id, a.kv, me.userId))
    const wrap = await wrapTo(vk, a.agent_id, a.kv,
      { kind: 'device', target: String(key.id), publicJwk: key.ecdh_public_jwk as Jwk, ecdhJkt: key.ecdh_jkt })
    return (await addMyZkWraps(a.slug, { kv: a.kv, wraps: [wrap] })).granted > 0
  } catch {
    return false
  }
}

/** A machine as a reader to vouch for: its ECDH key, and its RSA key once approved. */
export function machineReader(key: RunnerDeviceKeyOut): Endorsable {
  const rsa = key.rsa_kid && key.rsa_public_jwk && !key.rsa_waiting
    ? { rsa: { publicJwk: key.rsa_public_jwk as unknown as RsaJwk, kid: key.rsa_kid } } : {}
  return { kind: 'device', target: key.ecdh_jkt, publicJwk: key.ecdh_public_jwk as Jwk, ...rsa }
}

/** Sign "this machine may read this agent" with my own key; best effort. */
async function endorseMachine(slug: string, key: RunnerDeviceKeyOut, me: Unlocked): Promise<void> {
  if (!key.ecdh_jkt || !key.ecdh_public_jwk) return
  try {
    const state = await getZkState(slug)
    await endorseQuietly(slug, state.agent_id, me, [machineReader(key)])
  } catch {
    // Nothing more to do here: the agent's page offers "Confirm who can read".
  }
}


