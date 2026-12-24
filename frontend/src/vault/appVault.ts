/**
 * The key of a workspace app's encrypted collections (docs/architecture/app-encryption.md): made, opened,
 * passed on and changed here, in the browser of someone whose app role reads that data. The vault key is
 * wrapped only to people; under it sit the data keys that seal records and the version of the app allowed to
 * open them. canopy-web stores ciphertext, and what it says about WHO is waiting is never taken on its word:
 * a copy goes to a person only once this browser trusts their key (`trust.ts`).
 */
import { getKeyset } from '@/api/vault'
import {
  addAppVaultWraps, approveAppVersion, enableAppVault, getAppReseal, postAppReseal, rotateAppVault,
  type AppVault,
} from '@/api/workspaceApps'
import { isSealedRecord, openRecord, sealRecord, type AppKey, type SealedRecord } from '@/workspaceApps/sealedCalls'
import { openVk, ownTarget, targetOf, wrapTo, type Target } from './agentVault'
import type { ConfirmPerson } from './PersonTrustPrompt'
import { pinPerson, trustPerson } from './trust'
import type { Unlocked } from './userKey'
import { hasRecoveryCode } from './userKeySetup'
import { b64u, decryptValue, encryptValue, jkt, randomBytes, unb64u, valueDigest } from './zk'

const APPROVED = '~approved-version'
const dataKeyName = (n: number) => `~data-key-${n}`

export interface AppRef { workspace: string; key: string }

/** The app's key as opened here, and the version its holders last approved. */
export interface OpenApp extends AppKey {
  vk: Uint8Array
  kv: number
  approvedVersion: number
}

export type Waiting = AppVault['zk']['pending'][number]

export const holdsKey = (s: AppVault, userId: string): boolean =>
  s.zk.wraps.some((w) => w.kind === 'member' && w.kv === s.zk.kv && w.target === userId)

/** People whose role admits them and who have a vault key, waiting for a holder. */
export const waitingFor = (s: AppVault, userId: string): Waiting[] =>
  s.zk.pending.filter((p) => p.kind === 'member' && p.target !== userId && !!p.public_jwk)

const versionJson = (n: number) => JSON.stringify({ version: n })

/** My own key as a place to keep a copy: the one I just opened, not whatever canopy-web names as mine. */
async function myTarget(me: Unlocked): Promise<Target> {
  const ks = await getKeyset()
  if (ks.user_id !== me.userId || !ks.public_jwk || await jkt(ks.public_jwk as Target['publicJwk']) !== await jkt(me.publicJwk)) {
    throw new Error('Canopy named a vault key as yours that is not the one you just opened. Nothing was changed.')
  }
  if (!hasRecoveryCode(ks)) {
    throw new Error('Add a recovery code to your vault key first (Settings → Security). It is how this app’s data comes '
      + 'back if you lose your passkey: canopy cannot open it for you.')
  }
  return ownTarget(ks)
}

/** Make the app's first key: a copy for me alone. Everyone else waits until I let them in, one by one. */
export async function setUpAppVault(ref: AppRef, state: AppVault, me: Unlocked): Promise<AppVault> {
  const mine = await myTarget(me)
  const id = state.zk.agent_id
  const vk = randomBytes(32)
  return enableAppVault(ref.workspace, ref.key, {
    kv: 1, wraps: [await wrapTo(vk, id, 1, mine)],
    values: [
      { name: dataKeyName(1), value_zk: await encryptValue(vk, id, dataKeyName(1), 1, b64u(randomBytes(32))) },
      { name: APPROVED, value_zk: await encryptValue(vk, id, APPROVED, 1, versionJson(state.version.number)) },
    ],
  })
}

/** Open the app's key with mine. */
export async function openAppVault(state: AppVault, me: Unlocked): Promise<OpenApp> {
  const { agent_id: id, kv } = state.zk
  const vk = await openVk(state.zk, me)
  const dataKeys = new Map<number, Uint8Array>()
  let approvedVersion = 0
  for (const [name, stored] of Object.entries(state.zk.values ?? {})) {
    const plain = await decryptValue(vk, id, name, kv, stored)
    const n = /^~data-key-(\d+)$/.exec(name)?.[1]
    if (n) dataKeys.set(Number(n), unb64u(plain))
    else if (name === APPROVED) approvedVersion = Number((JSON.parse(plain) as { version?: unknown }).version) || 0
  }
  // The highest one opened, whatever canopy-web says is current: it cannot move new records to an older key.
  const current = Math.max(0, ...dataKeys.keys())
  if (!current) throw new Error('This app’s key opened, but it holds no data key.')
  return { vk, kv, bindingId: id, dataKeys, current, approvedVersion }
}

/** Trusted here already, or confirmed now against the fingerprint they read out. False when I declined. */
async function trusted(t: { target: string; publicJwk: Target['publicJwk'] }, email: string, me: Unlocked,
                       confirm: ConfirmPerson): Promise<boolean> {
  const verdict = await trustPerson({ user_id: t.target, public_jwk: t.publicJwk, jkt: await jkt(t.publicJwk) },
    { self: { userId: me.userId, publicJwk: me.publicJwk } })
  if (verdict.status === 'self' || verdict.status === 'pinned') return true
  if (verdict.status === 'bad') throw new Error(`The key canopy sent for ${email} does not match its fingerprint. Nothing was shared.`)
  if (!(await confirm({ email, verdict, what: 'the key to this app’s data' }))) return false
  pinPerson(t.target, verdict.jkt, email)
  return true
}

/** Give one waiting person their copy of the app's key. Null when I did not confirm whose key it is. */
export async function letIn(ref: AppRef, state: AppVault, who: Waiting, me: Unlocked, confirm: ConfirmPerson): Promise<AppVault | null> {
  const t = targetOf(who)
  if (!t || t.kind !== 'member') throw new Error('They have no vault key that can take a copy yet.')
  if (!(await trusted(t, who.email ?? '', me, confirm))) return null
  const vk = await openVk(state.zk, me)
  return addAppVaultWraps(ref.workspace, ref.key, { kv: state.zk.kv, wraps: [await wrapTo(vk, state.zk.agent_id, state.zk.kv, t)], endorsements: [] })
}

/** A new vault key and a new data key, for me and the holders who still qualify; someone who lost the role is left
 *  out. Records then move to the new data key (`resealAll`). Null when I did not confirm a holder's key. */
export async function changeAppKey(ref: AppRef, state: AppVault, me: Unlocked, confirm: ConfirmPerson): Promise<AppVault | null> {
  const mine = await myTarget(me)
  const { agent_id: id } = state.zk
  const was = await openVk(state.zk, me)
  const kv = state.zk.kv + 1
  const vk = randomBytes(32)
  const wraps = [await wrapTo(vk, id, kv, mine)]
  for (const w of state.zk.wraps) {
    if (w.kv !== state.zk.kv || !w.current || w.target === me.userId) continue
    const t = targetOf(w)
    if (!t || t.kind !== 'member') continue
    if (!(await trusted(t, w.label, me, confirm))) return null
    wraps.push(await wrapTo(vk, id, kv, t))
  }
  const values = []
  for (const [name, stored] of Object.entries(state.zk.values ?? {})) {
    values.push({ name, value_zk: await encryptValue(vk, id, name, kv, await decryptValue(was, id, name, state.zk.kv, stored)) })
  }
  const next = dataKeyName(state.data_key + 1)
  values.push({ name: next, value_zk: await encryptValue(vk, id, next, kv, b64u(randomBytes(32))) })
  return rotateAppVault(ref.workspace, ref.key, { new_kv: kv, wraps, values })
}

/** Let the live version open the data, for every holder. */
export async function approveVersion(ref: AppRef, state: AppVault, open: OpenApp, version: number): Promise<AppVault> {
  return approveAppVersion(ref.workspace, ref.key, { kv: open.kv, values: [{
    name: APPROVED, value_zk: await encryptValue(open.vk, open.bindingId, APPROVED, open.kv, versionJson(version)),
    expect: await valueDigest(state.zk.values?.[APPROVED] ?? ''),
  }] })
}

/** Move every record saved before its collection was encrypted, or under an earlier data key, to the current one.
 *  Stops when nothing is left, or when a pass moves nothing (someone else is at it). Returns what is left. */
export async function resealAll(ref: AppRef, open: AppKey, onLeft?: (left: number) => void): Promise<number> {
  for (;;) {
    const todo = await getAppReseal(ref.workspace, ref.key)
    if (!todo.length) return 0
    const records = await Promise.all(todo.map(async (r) => {
      const data = r.data as Record<string, unknown>
      const was = isSealedRecord(data) ? data as unknown as SealedRecord : null
      const plain = was ? await openRecord(open, r.collection, was) : data
      return { id: r.id, input: { ...await sealRecord(open, r.collection, plain, was?._uid), _updated_at: r.updated_at } }
    }))
    let out = { done: 0, clear: 0, stale: 0 }
    // A few at a time: a record may be large, and a request body has a limit.
    for (const batch of batches(records)) {
      const r = await postAppReseal(ref.workspace, ref.key, { records: batch })
      out = { done: out.done + r.done, clear: r.clear, stale: r.stale }
    }
    const left = out.clear + out.stale
    onLeft?.(left)
    if (!left || !out.done) return left
  }
}

const BATCH_CHARS = 1_500_000

function batches<T extends { input: { _sealed: string } }>(records: T[]): T[][] {
  const out: T[][] = []
  let size = 0
  for (const r of records) {
    if (!out.length || size + r.input._sealed.length > BATCH_CHARS) {
      out.push([])
      size = 0
    }
    out[out.length - 1].push(r)
    size += r.input._sealed.length
  }
  return out
}
