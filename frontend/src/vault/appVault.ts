/**
 * The key of a workspace app's encrypted collections (docs/architecture/app-encryption.md): made, opened,
 * passed on and changed here, in the browser of someone whose app role reads that data. The vault key is
 * wrapped only to people; under it sit the data keys that seal records and the version of the app allowed to
 * open them. canopy-web stores ciphertext, and what it says about WHO is waiting is never taken on its word:
 * a copy goes to a person only once this browser trusts their key (`trust.ts`).
 */
import { getKeyset } from '@/api/vault'
import {
  addAppVaultWraps, approveAppVersion, enableAppVault, getAppReseal, getAppVault, postAppReseal, rotateAppVault,
  type AppVault,
} from '@/api/workspaceApps'
import { isSealedRecord, openRecord, sealRecord, type AppKey, type SealedRecord } from '@/workspaceApps/sealedCalls'
import { openVk, ownTarget, targetOf, wrapTo, type Target } from './agentVault'
import type { ConfirmPerson } from './PersonTrustPrompt'
import { pinPerson, trustPerson, type Pins } from './trust'
import type { Unlocked } from './userKey'
import { hasRecoveryCode } from './userKeySetup'
import { b64u, decryptValue, encryptValue, jkt, randomBytes, unb64u, valueDigest } from './zk'

const APPROVED = '~approved-version'
const dataKeyName = (n: number) => `~data-key-${n}`

/**
 * What these flows ask of canopy-web, and which people's keys this browser trusts. A live app's is `liveServer`; a
 * test copy's is a stand-in in the page with test keys (`workspaceApps/pageVault.ts`), so the same screens and the
 * same crypto are tried with no real key, trusted person or record anywhere near them.
 */
export interface VaultServer {
  load(): Promise<AppVault>
  keyset(): ReturnType<typeof getKeyset>
  enable(body: Parameters<typeof enableAppVault>[2]): Promise<AppVault>
  addWraps(body: Parameters<typeof addAppVaultWraps>[2]): Promise<AppVault>
  rotate(body: Parameters<typeof rotateAppVault>[2]): Promise<AppVault>
  approve(body: Parameters<typeof approveAppVersion>[2]): Promise<AppVault>
  toReseal(after: number): ReturnType<typeof getAppReseal>
  reseal(body: Parameters<typeof postAppReseal>[2]): ReturnType<typeof postAppReseal>
  /** The people trusted so far (default: this browser's own list). */
  pins?(): Pins
  pin(userId: string, thumb: string, email: string): void
}

export function liveServer(workspace: string, key: string): VaultServer {
  return {
    load: () => getAppVault(workspace, key),
    keyset: () => getKeyset(),
    enable: (body) => enableAppVault(workspace, key, body),
    addWraps: (body) => addAppVaultWraps(workspace, key, body),
    rotate: (body) => rotateAppVault(workspace, key, body),
    approve: (body) => approveAppVersion(workspace, key, body),
    toReseal: (after) => getAppReseal(workspace, key, after),
    reseal: (body) => postAppReseal(workspace, key, body),
    pin: pinPerson,
  }
}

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
async function myTarget(server: VaultServer, me: Unlocked): Promise<Target> {
  const ks = await server.keyset()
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
export async function setUpAppVault(server: VaultServer, state: AppVault, me: Unlocked): Promise<AppVault> {
  const mine = await myTarget(server, me)
  const id = state.zk.agent_id
  const vk = randomBytes(32)
  return server.enable({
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
async function trusted(server: VaultServer, t: { target: string; publicJwk: Target['publicJwk'] }, email: string, me: Unlocked,
                       confirm: ConfirmPerson): Promise<boolean> {
  const verdict = await trustPerson({ user_id: t.target, public_jwk: t.publicJwk, jkt: await jkt(t.publicJwk) },
    { self: { userId: me.userId, publicJwk: me.publicJwk }, pins: server.pins?.() })
  if (verdict.status === 'self' || verdict.status === 'pinned') return true
  if (verdict.status === 'bad') throw new Error(`The key canopy sent for ${email} does not match its fingerprint. Nothing was shared.`)
  if (!(await confirm({ email, verdict, what: 'the key to this app’s data' }))) return false
  server.pin(t.target, verdict.jkt, email)
  return true
}

/** A person's copy, naming the vault key it is made for: refused when they replaced it while I was confirming it. */
async function copyFor(vk: Uint8Array, id: string, kv: number, t: Target) {
  return { ...await wrapTo(vk, id, kv, t), recipient_jkt: await jkt(t.publicJwk) }
}

/** Give one waiting person their copy of the app's key. Null when I did not confirm whose key it is. */
export async function letIn(server: VaultServer, state: AppVault, who: Waiting, me: Unlocked, confirm: ConfirmPerson): Promise<AppVault | null> {
  const t = targetOf(who)
  if (!t || t.kind !== 'member') throw new Error('They have no vault key that can take a copy yet.')
  if (!(await trusted(server, t, who.email ?? '', me, confirm))) return null
  const vk = await openVk(state.zk, me)
  return server.addWraps({ kv: state.zk.kv, wraps: [await copyFor(vk, state.zk.agent_id, state.zk.kv, t)], endorsements: [] })
}

/** A new vault key and a new data key, for me and the holders who still qualify; someone who lost the role is left
 *  out. Records then move to the new data key (`resealAll`). Null when I did not confirm a holder's key. */
export async function changeAppKey(server: VaultServer, state: AppVault, me: Unlocked, confirm: ConfirmPerson): Promise<AppVault | null> {
  const mine = await myTarget(server, me)
  const { agent_id: id } = state.zk
  const was = await openVk(state.zk, me)
  const kv = state.zk.kv + 1
  const vk = randomBytes(32)
  const wraps = [await wrapTo(vk, id, kv, mine)]
  for (const w of state.zk.wraps) {
    if (w.kv !== state.zk.kv || !w.current || w.target === me.userId) continue
    const t = targetOf(w)
    if (!t || t.kind !== 'member') continue
    if (!(await trusted(server, t, w.label, me, confirm))) return null
    wraps.push(await copyFor(vk, id, kv, t))
  }
  const values = []
  for (const [name, stored] of Object.entries(state.zk.values ?? {})) {
    values.push({ name, value_zk: await encryptValue(vk, id, name, kv, await decryptValue(was, id, name, state.zk.kv, stored)) })
  }
  const next = dataKeyName(state.data_key + 1)
  values.push({ name: next, value_zk: await encryptValue(vk, id, next, kv, b64u(randomBytes(32))) })
  return server.rotate({ new_kv: kv, wraps, values })
}

/** Let the live version open the data, for every holder. */
export async function approveVersion(server: VaultServer, state: AppVault, open: OpenApp, version: number): Promise<AppVault> {
  return server.approve({ kv: open.kv, values: [{
    name: APPROVED, value_zk: await encryptValue(open.vk, open.bindingId, APPROVED, open.kv, versionJson(version)),
    expect: await valueDigest(state.zk.values?.[APPROVED] ?? ''),
  }] })
}

/** The largest sealed record canopy-web takes (`encrypted_records.MAX_SEALED`). */
const MAX_SEALED = 1_500_000

/** Move every record saved before its collection was encrypted, or under an earlier data key, to the current one.
 *  One that cannot be moved (it does not open, or is too large to seal) holds up no other. Stops when nothing is left,
 *  or when a whole pass moves nothing (someone else is at it, or only those remain). Returns what is left. */
export async function resealAll(server: VaultServer, open: AppKey, onLeft?: (left: number) => void): Promise<number> {
  let left = 0
  for (;;) {
    let moved = 0
    let stuck = 0
    for (let after = 0; ;) {
      const todo = await server.toReseal(after)
      if (!todo.length) break
      after = Math.max(...todo.map((r) => r.id))
      const tried = await Promise.all(todo.map((r) => resealed(open, r).catch(() => null)))
      const records = tried.filter((r) => r !== null)
      stuck += tried.length - records.length
      // A few at a time: a record may be large, and a request body has a limit.
      for (const batch of batches(records)) {
        const r = await server.reseal({ records: batch })
        moved += r.done
        left = r.clear + r.stale
        onLeft?.(left)
      }
    }
    if (!moved) return Math.max(left, stuck)
    if (!left) return 0
  }
}

async function resealed(open: AppKey, r: Awaited<ReturnType<typeof getAppReseal>>[number]) {
  const data = r.data as Record<string, unknown>
  const was = isSealedRecord(data) ? data as unknown as SealedRecord : null
  const plain = was ? await openRecord(open, r.collection, was) : data
  const input = { ...await sealRecord(open, r.collection, plain, was?._uid), _updated_at: r.updated_at }
  return input._sealed.length > MAX_SEALED ? null : { id: r.id, input }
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
