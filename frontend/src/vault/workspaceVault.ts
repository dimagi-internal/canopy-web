/** A workspace vault (and a runner's own): make its key, grant, rotate, seal a value. */
import { } from '@/auth/webauthn'
import {
  addMyWorkspaceVaultWraps,
  addWorkspaceVaultWraps,
  enableWorkspaceVaultZk,
  getKeyset,
  getMyWorkspaceVaultZk,
  getWorkspaceVaultZk,
  putWorkspaceVaultPins,
  putWorkspaceVaultValues,
  rotateWorkspaceVaultZk,
  type ZkStateOut,
  type ZkTargetOut,
  type ZkWrapIn,
} from '@/api/vault'
import { } from '@/api/problem'
import type { } from './trust'
import {
  decryptValue,
  encryptValue,
  isSealed,
  randomBytes,
} from './zk'

import { type Unlocked } from './userKey'
import { hasRecoveryCode } from './userKeySetup'
import { type Target, openVk, ownTarget, targetOf, wrapTo } from './agentVault'
import { recordGranted, rotateWith, selfTarget, withMyCharters } from './agentKeyOps'
import { addPeople, writeRecord } from './record'


// ---- a workspace vault: a runner's own ----
// Its zero-knowledge routes take the agent vault's shapes with the vault's binding id as
// `agent_id`, so these are the agent flows above, pointed at `/api/vaults/{id}/zk`.

/**
 * Make a workspace vault's first key (kv 1), with a copy for me and for everyone and
 * every machine already waiting (`pending` — for a runner's vault, the box itself). My
 * own recovery code covers it (my copy opens with it), so I need one first; canopy-web
 * never sees the key.
 */
export async function makeWorkspaceVaultKey(vaultId: string, me: Unlocked): Promise<ZkStateOut> {
  const ks = await getKeyset()
  if (!hasRecoveryCode(ks)) {
    throw new Error('Add a recovery code to your vault key first (Settings → Security): it is how this vault comes back if you lose your passkey.')
  }
  const state = await getWorkspaceVaultZk(vaultId)
  if (state.kv !== 0) return state
  const kv = 1
  const vk = randomBytes(32)
  const wraps: ZkWrapIn[] = [await wrapTo(vk, state.agent_id, kv, ownTarget(ks))]
  for (const p of state.pending) {
    const t = targetOf(p)
    if (t && !(t.kind === 'member' && t.target === me.userId)) wraps.push(await wrapTo(vk, state.agent_id, kv, t))
  }
  const out = await enableWorkspaceVaultZk(vaultId, { kv, wraps, values: [] })
  // Its keepers' record starts with me and everyone this first key went to.
  const people = addPeople([selfTarget(me), ...state.pending])
  const charters = withMyCharters(me, { vault: vaultId })
  await writeRecord(out, vk, me, async (body) => { await people(body); await charters(body) },
    (b) => putWorkspaceVaultPins(vaultId, b), () => getWorkspaceVaultZk(vaultId))
  return out
}

/** Change a workspace vault's signed record from my own copy of its key (`writeRecord`).
 *  False when I hold no copy, am not an admin it names, or the write failed. */
export async function changeWorkspaceRecord(vaultId: string, me: Unlocked,
                                            change: Parameters<typeof writeRecord>[3]): Promise<boolean> {
  try {
    const state = await getWorkspaceVaultZk(vaultId)
    if (!state.kv) return false
    const vk = await openVk(state, me)
    return await writeRecord(state, vk, me, change, (b) => putWorkspaceVaultPins(vaultId, b),
      () => getWorkspaceVaultZk(vaultId))
  } catch {
    return false
  }
}

/** Give everyone and every machine waiting a copy of the vault's key, opened with mine. */
export async function grantWorkspaceVaultPending(
  vaultId: string, me: Unlocked, only?: (t: ZkTargetOut) => boolean, workspace?: string, signal?: AbortSignal,
): Promise<ZkStateOut> {
  const state = await getWorkspaceVaultZk(vaultId, false, workspace)
  // `only` narrows the grant to some of those waiting (one runner's row).
  const pending = only ? state.pending.filter(only) : state.pending
  const targets = pending.map(targetOf).filter((t): t is Target => t !== null)
  if (state.kv === 0 || !targets.length) return state
  const vk = await openVk(state, me)
  const wraps = await Promise.all(targets.map((t) => wrapTo(vk, state.agent_id, state.kv, t)))
  const out = await addWorkspaceVaultWraps(vaultId, { kv: state.kv, wraps }, workspace, signal)
  signal?.throwIfAborted()
  // This grant is what confirms each person's key (a first one, or a new one): record it.
  await recordGranted(state, vk, [selfTarget(me), ...pending], (b) => putWorkspaceVaultPins(vaultId, b, workspace),
    () => getWorkspaceVaultZk(vaultId, false, workspace), me)
  return out
}

/** As a member (not a manager): give MY OWN machines waiting for the vault's key a copy,
 *  opened from MY copy. canopy-web shows me only my copy and my machines, and takes only
 *  device copies to them (`…/zk/wraps/mine`). Returns how many machines got one. */
export async function grantMyMachinesWorkspaceVault(
  vaultId: string, me: Unlocked, only?: (t: ZkTargetOut) => boolean,
): Promise<number> {
  const state = await getMyWorkspaceVaultZk(vaultId)
  const pending = only ? state.pending.filter(only) : state.pending
  const targets = pending.map(targetOf).filter((t): t is Target => t !== null && t.kind === 'device')
  if (state.kv === 0 || !targets.length) return 0
  const vk = await openVk(state, me)
  const wraps = await Promise.all(targets.map((t) => wrapTo(vk, state.agent_id, state.kv, t)))
  return (await addMyWorkspaceVaultWraps(vaultId, { kv: state.kv, wraps })).granted
}

/**
 * Rotate a workspace vault's key, as an agent's vault rotates: a fresh key, every value
 * re-encrypted, a copy for every member and machine that still qualifies (one removed
 * since is left out — that is the point) and everyone waiting. My own recovery code is
 * the way back, as when the key was made, so I need one first.
 */
export async function rotateWorkspaceVaultKey(vaultId: string, me: Unlocked): Promise<ZkStateOut> {
  if (!hasRecoveryCode(await getKeyset())) {
    throw new Error('Add a recovery code to your vault key first (Settings → Security): it is how this vault comes back if you lose your passkey.')
  }
  const state = await getWorkspaceVaultZk(vaultId, true)
  if (state.kv === 0) throw new Error('This vault has no key yet: make its key first.')
  return rotateWith(state, me, async () => { throw new Error('A recovery code is needed first.') },
    (body) => rotateWorkspaceVaultZk(vaultId, body),
    (b) => putWorkspaceVaultPins(vaultId, b), () => getWorkspaceVaultZk(vaultId))
}

/** Open one value of a workspace vault in this browser, for someone who manages it and holds
 *  its key: canopy-web hands over ciphertext only (`?values=true`, vault admins). A value
 *  canopy-web sealed to machines (`zks1:`) is for them, not the vault key, and is refused. */
export async function revealWorkspaceVaultValue(vaultId: string, name: string, me: Unlocked): Promise<string> {
  const state = await getWorkspaceVaultZk(vaultId, true)
  const stored = state.values?.[name]
  if (!stored) throw new Error(`No value is stored for ${name}`)
  if (isSealed(stored)) throw new Error(`${name} is sealed to the machines that use it and cannot be shown here.`)
  const vk = await openVk(state, me)
  return decryptValue(vk, state.agent_id, name, state.kv, stored)
}

/** Seal one value into a workspace vault, in this browser: canopy-web stores ciphertext only.
 *  `copiedFrom`: the vault it was opened from (another workspace tree's vault for the same shared account list), so
 *  the copy keeps that value's "set at" time instead of reading as a newer one. */
export async function sealWorkspaceVaultValue(vaultId: string, name: string, plaintext: string, me: Unlocked,
  copiedFrom?: string) {
  const state = await getWorkspaceVaultZk(vaultId)
  if (state.kv === 0) throw new Error('This vault has no key yet: make its key first.')
  const vk = await openVk(state, me)
  return putWorkspaceVaultValues(vaultId, { kv: state.kv,
    values: [{ name, value_zk: await encryptValue(vk, state.agent_id, name, state.kv, plaintext) }],
    ...(copiedFrom ? { copied_from: copiedFrom } : {}) })
}


