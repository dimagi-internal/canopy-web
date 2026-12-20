/** After a grant, give access, set or reveal a value, rotate the key — and the keepers' record of who was granted. */
import { } from '@/auth/webauthn'
import {
  getKeyset,
  getZkState,
  putAgentZkPins,
  putZkValues,
  rotateZk,
  type ZkStateOut,
  type ZkTargetOut,
  type ZkWrapIn,
} from '@/api/vault'
import type { } from './trust'
import { getMyFleetCharters } from '@/api/runnerFleets'
import {
  decryptValue,
  encryptValue,
  isSealed,
  jkt,
  randomBytes,
} from './zk'

import { type Unlock, type Unlocked } from './userKey'
import { type PinsBody, type RecordBody, addCharters, addPeople, myCharters, readRecord, writeRecord } from './record'
import { hasRecoveryCode } from './userKeySetup'

import { type Target, freshRecovery, grantPending, openStored, openVk, prepareTurnOnZk, targetOf, wrapTo, writeTargetsOf } from './agentVault'
import { sealTo } from './writers'
import { endorsableOf, selfReader } from './endorsements'

import { endorseQuietly } from './endorsements'

type Jwk = { x?: string; y?: string }

// ---- the keepers' record (canopy-web Vault.keeper_pins_zk; `record.ts`) ------------------
//
// Who the vault trusts, kept in the vault under its own key and signed by an owner or
// admin, so every keeper refuses a key that changed and grants only what the record allows.
// An owner or admin granting someone here is what confirms their key, so the grant records
// it, with their role.

/** Record each PERSON just granted to, with their key's thumbprint and role (and me, who
 *  signs). Best effort: the grant stands either way. */
export async function recordGranted(state: ZkStateOut, vk: Uint8Array, granted: readonly ZkTargetOut[],
                                    put: (body: PinsBody) => Promise<unknown>,
                                    reread: () => Promise<ZkStateOut>, me?: Unlocked): Promise<boolean> {
  if (!me || !granted.some((t) => t.kind === 'member')) return false
  return writeRecord(state, vk, me, addPeople(granted), put, reread)
}

/** Me, as a waiting member would appear: a grant I make records my own key too. */
export const selfTarget = (me: Unlocked): ZkTargetOut =>
  ({ kind: 'member', target: me.userId, public_jwk: me.publicJwk, email: '', role: 'admin' }) as unknown as ZkTargetOut

/** After a new vault key (rotation, or the first one), carry the record over to it instead
 *  of letting it start empty: the people it held under the old key who still hold a copy of
 *  the new one (`keep`, the people this rotation wrapped to), its charters and what it
 *  revoked, plus me — signed by me under the new key. Someone a rotation left out (the
 *  reason to rotate) is not carried. Best effort. */
export async function carryRecord(oldState: ZkStateOut, oldVk: Uint8Array | null, vk: Uint8Array, me: Unlocked,
                                  put: (body: PinsBody) => Promise<unknown>,
                                  reread: () => Promise<ZkStateOut>,
                                  keep: ReadonlySet<string> = new Set(),
                                  more: (body: RecordBody) => Promise<void> | void = () => {}): Promise<boolean> {
  let carried: Awaited<ReturnType<typeof readRecord>> | null = null
  try {
    if (oldVk) carried = await readRecord(oldVk, oldState.agent_id, oldState.kv, oldState.pins)
  } catch {
    carried = null
  }
  // The old record's people are trusted for the new key only if this browser can vouch for
  // it: a signed one I am an admin of, or an older unsigned one (members, as before).
  const myJkt = await jkt(me.publicJwk as Jwk)
  const mine = carried?.body.people[me.userId]
  const trusted = carried && (!carried.signed || (mine && ['owner', 'admin'].includes(mine.role) && mine.jkt === myJkt))
  try {
    return await writeRecord(await reread(), vk, me, async (body, revoked) => {
      await more(body)
      if (!trusted || !carried) return
      for (const [uid, p] of Object.entries(carried.body.people)) if (keep.has(uid)) body.people[uid] ??= p
      for (const c of carried.body.charters) if (!body.charters.some((x) => x.sig === c.sig)) body.charters.push(c)
      for (const r of carried.revoked) if (!revoked.includes(r)) revoked.push(r)
    }, put, reread)
  } catch {
    return false
  }
}

/** Change an agent's record from my own copy of its key (`change`, as `writeRecord`). False
 *  when I hold no copy, am not an admin it names, or the write failed. `workspace`: the
 *  agent's own workspace, so a page of another organisation reaches it. */
export async function changeAgentRecord(slug: string, me: Unlocked,
                                        change: Parameters<typeof writeRecord>[3],
                                        workspace?: string): Promise<boolean> {
  try {
    const state = await getZkState(slug, false, workspace)
    if (!state.kv) return false
    const vk = await openVk(state, me)
    return await writeRecord(state, vk, me, change, (b) => putAgentZkPins(slug, b, workspace),
                             () => getZkState(slug, false, workspace))
  } catch {
    return false
  }
}

/** The record change that puts my own fleet approvals for this vault's organisation into a
 *  vault's FIRST record, so a new agent reaches the fleets I approved with nobody asked. */
export const withMyCharters = (me: Unlocked, q: { agent?: string; vault?: string }) => async (body: RecordBody) => {
  const rows = await getMyFleetCharters(q).catch(() => [])
  addCharters(await myCharters(me, rows))(body)
}

/** Record me in an agent's record, from my own copy of its key. */
export async function recordSelf(slug: string, me: Unlocked): Promise<boolean> {
  return changeAgentRecord(slug, me, () => {})
}

/**
 * Everything an agent needs from my key so every machine and person allowed
 * to read it can: an agent born zero-knowledge (kv 0) gets its vault key now —
 * its sealed values opened with my key and re-encrypted under it, no recovery
 * code of its own (mine covers it) — then whoever is waiting is let in. Runs
 * inside a passkey touch the person is already making (approving a machine),
 * so no agent ever needs setting up by hand. `only`: grant just the waiting
 * targets it accepts (one machine of a fleet: the server hands the copy to the rest).
 */
export async function giveAccess(slug: string, unlockOnce: Unlock,
                                 only?: (t: ZkTargetOut) => boolean): Promise<ZkStateOut> {
  let opened: Promise<Unlocked> | null = null
  const unlock: Unlock = () => (opened = opened ?? unlockOnce())
  const state = await getZkState(slug, true)
  if (state.kv === 0) {
    const names = Object.keys(state.values ?? {})
    const ready = await prepareTurnOnZk(slug, names, unlock, { personRecovery: true })
    await ready.commit()
  }
  return grantPending(slug, unlock, only)
}

/**
 * An agent born zero-knowledge (kv 0) gets its first vault key from me, wrapped to me and to every
 * reader of its kv-0 values (its machines and people, exactly the targets Grant pending would wrap
 * to), so nobody who could read it loses access and nobody is left waiting. Its keepers' record
 * starts with me, them and my fleet charters (`withMyCharters`). Runs inside a passkey touch the
 * person is already making (sharing a connection: `vault_setup`). My recovery code covers it, so
 * none is shown. False when it already has a key.
 */
export async function makeFirstKey(slug: string, unlock: Unlock): Promise<boolean> {
  const state = await getZkState(slug, true)
  if (state.kv !== 0) return false
  const ready = await prepareTurnOnZk(slug, Object.keys(state.values ?? {}), unlock, { personRecovery: true })
  await ready.commit()
  return true
}

/** Encrypt one value under the current VK (Save on a ZK agent). */
export async function setZkValue(slug: string, name: string, plaintext: string, unlock: Unlock) {
  const state = await getZkState(slug)
  if (state.kv === 0) {
    // No vault key yet (born zero-knowledge): seal it to every recipient here.
    return putZkValues(slug, { kv: 0,
      values: [{ name, value_zk: await sealTo(plaintext, state.agent_id, name, 0, writeTargetsOf(state)) }] })
  }
  const vk = await openVk(state, await unlock())
  return putZkValues(slug, { kv: state.kv,
    values: [{ name, value_zk: await encryptValue(vk, state.agent_id, name, state.kv, plaintext) }] })
}

/** Decrypt one value in the browser (Reveal on a ZK agent). */
export async function revealZkValue(slug: string, name: string, unlock: Unlock): Promise<string> {
  const state = await getZkState(slug, true)
  const stored = state.values?.[name]
  if (!stored) throw new Error(`No value is stored for ${name}`)
  const me = await unlock()
  if (isSealed(stored)) return openStored(state, null, me, name, stored)
  return decryptValue(await openVk(state, me), state.agent_id, name, state.kv, stored)
}

/**
 * Rotate: a fresh VK at kv+1; every value re-encrypted; a wrap for every
 * holder that still qualifies (a revoked device or removed admin is left out —
 * that is the point) and every pending target; a fresh recovery code.
 */
export async function rotateVaultKey(slug: string, confirm: (code: string) => Promise<void>,
                                     unlock: Unlock): Promise<ZkStateOut> {
  const state = await getZkState(slug, true)
  const me = await unlock()
  const out = await rotateWith(state, me, confirm, (body) => rotateZk(slug, body),
    (b) => putAgentZkPins(slug, b), () => getZkState(slug))
  const readers = [...state.wraps.filter((w) => w.kv === state.kv && w.current), ...state.pending]
    .map(targetOf).filter((t): t is Target => t !== null).map(endorsableOf)
  await endorseQuietly(slug, state.agent_id, me, [selfReader(me.userId, me.publicJwk), ...readers])
  return out
}

/** The rotation itself, for an agent's vault or a workspace vault (the same shapes). */
export async function rotateWith(state: ZkStateOut, me: Unlocked, confirm: (code: string) => Promise<void>,
                          send: (body: { new_kv: number; wraps: ZkWrapIn[]; values: { name: string; value_zk: string }[] })
                            => Promise<ZkStateOut>,
                          putPins?: (body: PinsBody) => Promise<unknown>,
                          reread?: () => Promise<ZkStateOut>): Promise<ZkStateOut> {
  const oldVk = await openVk(state, me)
  const kv = state.kv + 1
  const vk = randomBytes(32)
  const values = []
  for (const [name, stored] of Object.entries(state.values ?? {})) {
    const plain = await openStored(state, oldVk, me, name, stored)
    values.push({ name, value_zk: await encryptValue(vk, state.agent_id, name, kv, plain) })
  }
  const seen = new Set<string>()
  const wraps: ZkWrapIn[] = []
  for (const t of [...state.wraps.filter((w) => w.kv === state.kv && w.current), ...state.pending]) {
    const target = targetOf(t)
    if (!target || seen.has(`${target.kind}:${target.target}`)) continue
    seen.add(`${target.kind}:${target.target}`)
    wraps.push(await wrapTo(vk, state.agent_id, kv, target))
  }
  if (!hasRecoveryCode(await getKeyset())) {
    const recovery = await freshRecovery(vk, state.agent_id, kv)
    wraps.push(recovery.wrap)
    await confirm(recovery.code)
  }
  const out = await send({ new_kv: kv, wraps, values })
  // The keepers' record moves to the new key with everyone it trusted, not empty.
  const kept = new Set(wraps.filter((w) => w.kind === 'member').map((w) => String(w.target)))
  if (putPins && reread) await carryRecord(state, oldVk, vk, me, putPins, reread, kept)
  return out
}

