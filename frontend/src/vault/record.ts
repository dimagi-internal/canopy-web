/**
 * The vault's signed record (record v2): who a vault trusts, kept inside the vault.
 *
 * canopy-web stores it as `Vault.keeper_pins_zk`: a `zk1` value under the vault key (name
 * `~keeper-pins`), which it can neither read nor change. Version 2 is also SIGNED by an
 * owner or admin of the vault, so a holder of the key who is not one cannot change it:
 *
 *   {v: 2, body: {binding, seq, people: {uid: {jkt, email, role, jwk}}, charters: [...]},
 *    by, by_jkt, sig, revoked: [charter sig, ...]}
 *
 * `sig` is the writer's P-256 signature over
 * `canopy-vault/v1/record|<binding>|<seq>|<b64u(sha256(canon(body)))>`; canopy's keeper
 * (`orchestrator/vault_record.py`) makes the same bytes and checks it, and checks that each
 * version is signed by an owner or admin of the one before. A fleet charter counts for a
 * vault only inside its record. `revoked` (outside the signature) only takes trust away.
 */
import { ApiError } from '@/api/problem'
import { getKeyset, type ZkStateOut, type ZkTargetOut } from '@/api/vault'

import type { Unlocked } from './userKey'
import { charterRsaMsg } from './charterRsa'
import { b64u, charterMsg, decryptValue, encryptValue, jkt, signWithScalar, successionReaches, verifySignature } from './zk'

type Jwk = { kty?: string; crv?: string; x?: string; y?: string }

export const RECORD_NAME = '~keeper-pins'
export const ADMIN_ROLES = ['owner', 'admin']

export interface RecordPerson { jkt: string; email: string; role: string; jwk?: Jwk }
export interface RecordCharter {
  tree_root: string; fleet_id: string; ecdh_jkt: string; aws_account: string; role_arn: string; owner: string
  issued_at: string; scope: string; by: string; by_email: string; by_jkt: string; by_public_jwk: Jwk; sig: string
  /** The fleet's RSA key the signer approved too, and their signature over `charterRsaMsg`. */
  rsa_kid?: string; rsa_sig?: string
}
export interface RecordBody {
  binding: string; seq: number; people: Record<string, RecordPerson>; charters: RecordCharter[]
}
export interface SignedRecord { v: 2; body: RecordBody; by: string; by_jkt: string; sig: string; revoked: string[] }

/** JSON with sorted keys and no spaces: Python's `json.dumps(sort_keys=True, separators=(",", ":"),
 *  ensure_ascii=False)`. */
export function canon(x: unknown): string {
  if (x === null || typeof x !== 'object') return JSON.stringify(x)
  if (Array.isArray(x)) return `[${x.map(canon).join(',')}]`
  const o = x as Record<string, unknown>
  return `{${Object.keys(o).filter((k) => o[k] !== undefined).sort()
    .map((k) => `${JSON.stringify(k)}:${canon(o[k])}`).join(',')}}`
}

export async function recordMsg(binding: string, seq: number, body: RecordBody): Promise<string> {
  const d = new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(canon(body))))
  return `canopy-vault/v1/record|${binding}|${seq}|${b64u(d)}`
}

const minimal = (j: Jwk): Jwk => ({ kty: 'EC', crv: 'P-256', x: j.x, y: j.y })

/** Does `r` verify: signed by an owner or admin it names, whose key has the thumbprint claimed? */
export async function verifyRecord(r: SignedRecord, binding: string): Promise<boolean> {
  const b = r?.body
  if (!b || b.binding !== binding || !Number.isInteger(b.seq)) return false
  const signer = b.people?.[r.by]
  if (!signer?.jwk || !ADMIN_ROLES.includes(signer.role) || signer.jkt !== r.by_jkt) return false
  if ((await jkt(signer.jwk)) !== r.by_jkt) return false
  return verifySignature(signer.jwk, r.sig, await recordMsg(binding, b.seq, b))
}

/** What the vault's record says now, as a writer starts from it: a verified v2 record as is;
 *  an older (unsigned) one's people, as members; anything else, nothing. */
export async function readRecord(vk: Uint8Array, binding: string, kv: number,
                                 rec: { value?: string; kv?: number } | null | undefined): Promise<
  { body: RecordBody; revoked: string[]; signed: boolean }> {
  const empty = { body: { binding, seq: 0, people: {}, charters: [] }, revoked: [], signed: false }
  if (!rec?.value || rec.kv !== kv) return empty
  const data = JSON.parse(await decryptValue(vk, binding, RECORD_NAME, kv, rec.value)) as
    Partial<SignedRecord> & { people?: Record<string, { jkt?: string; email?: string }> }
  if (data.v === 2) {
    if (!(await verifyRecord(data as SignedRecord, binding))) return empty
    return { body: data.body!, revoked: data.revoked ?? [], signed: true }
  }
  const people: Record<string, RecordPerson> = {}
  for (const [uid, p] of Object.entries(data.people ?? {})) {
    if (p?.jkt) people[uid] = { jkt: p.jkt, email: p.email ?? '', role: 'member' }
  }
  return { ...empty, body: { ...empty.body, people } }
}

/** A person granted a copy, as the record holds them (their role from canopy-web's member list). */
export async function personOf(t: ZkTargetOut): Promise<[string, RecordPerson] | null> {
  if (t.kind !== 'member' || !t.target || !t.public_jwk) return null
  const role = ADMIN_ROLES.includes(t.role ?? '') ? t.role! : 'member'
  return [t.target, { jkt: await jkt(t.public_jwk as Jwk), email: t.email ?? '', role,
                      jwk: minimal(t.public_jwk as Jwk) }]
}

export type PinsBody = { kv: number; expected_version: number; value: string }

/** The sequence number of the next signed version. Keepers remember the last one they accepted
 *  and refuse a lower one, or the same one with another body. When the stored record is not a
 *  signed one (it never was, or it was replaced by an unsigned one) its own sequence says
 *  nothing, so start above the stored version, which goes up on every write and so is never
 *  below any sequence a keeper has seen. */
export function nextSeq(recordSeq: number, storedVersion: number | undefined): number {
  return Math.max(recordSeq, storedVersion ?? 0) + 1
}

/**
 * Write a new version of the vault's record: read it, change it with `change`, add me as an
 * admin (an existing owner stays owner), sign it with my vault key and store it over the
 * version read (once more after a race). Refuses (false) when a signed record does not name
 * me as an owner or admin: keepers would not accept my signature, so an admin already in it
 * must add me first. An earlier key of mine the record names counts as me when my own key
 * successions lead from it to my key now (each signed by the key it replaced: keepers check
 * the same links). Best effort: false on any failure, the caller's grant stands.
 */
export async function writeRecord(
  state: Pick<ZkStateOut, 'kv' | 'agent_id' | 'pins'>, vk: Uint8Array, me: Unlocked,
  change: (body: RecordBody, revoked: string[]) => Promise<void> | void,
  put: (b: PinsBody) => Promise<unknown>, reread: () => Promise<Pick<ZkStateOut, 'kv' | 'agent_id' | 'pins'>>,
): Promise<boolean> {
  if (!me.scalar) return false
  try {
    const myJkt = await jkt(me.publicJwk)
    for (let attempt = 0; attempt < 2; attempt++) {
      const s = attempt ? await reread() : state
      if (!s.kv) return false
      const { body, revoked, signed } = await readRecord(vk, s.agent_id, s.kv, s.pins)
      const mine = body.people[me.userId]
      if (signed && !(mine && ADMIN_ROLES.includes(mine.role) && await isMine(mine.jkt, myJkt, me.userId))) return false
      const next: RecordBody = { binding: s.agent_id, seq: nextSeq(body.seq, s.pins?.version), people: { ...body.people },
                                 charters: [...body.charters] }
      const rev = [...revoked]
      await change(next, rev)
      next.charters = next.charters.filter((c) => !rev.includes(c.sig))
      next.people[me.userId] = { jkt: myJkt, email: mine?.email ?? '',
                                 role: mine?.role === 'owner' ? 'owner' : 'admin', jwk: minimal(me.publicJwk) }
      const sig = await signWithScalar(me.scalar, me.publicJwk, await recordMsg(s.agent_id, next.seq, next))
      const out: SignedRecord = { v: 2, body: next, by: me.userId, by_jkt: myJkt, sig, revoked: rev.sort() }
      const value = await encryptValue(vk, s.agent_id, RECORD_NAME, s.kv, JSON.stringify(out))
      try {
        await put({ kv: s.kv, expected_version: s.pins?.version ?? 0, value })
        return true
      } catch (e) {
        if (!(e instanceof ApiError && e.code === 'keeper_pins_stale')) return false
      }
    }
  } catch {
    // The record did not open, or the write failed: keepers report it; the grant stands.
  }
  return false
}

/** Is `recorded` my key now, or one my successions lead from to it? */
async function isMine(recorded: string, myJkt: string, userId: string): Promise<boolean> {
  if (recorded === myJkt) return true
  const links = ((await getKeyset().catch(() => null))?.successions ?? []) as Record<string, unknown>[]
  return successionReaches(recorded, myJkt, userId, links)
}

/** Add the people just granted (and me). */
export const addPeople = (granted: readonly ZkTargetOut[]) => async (body: RecordBody) => {
  for (const t of granted) {
    const p = await personOf(t)
    if (p && !(body.people[p[0]] && ADMIN_ROLES.includes(body.people[p[0]].role) && p[1].role === 'member')) {
      body.people[p[0]] = { ...p[1], role: body.people[p[0]]?.role === 'owner' ? 'owner' : p[1].role }
    }
  }
}

/** Add a fleet charter (replacing one by the same signer for the same fleet key). */
export const addCharter = (c: RecordCharter) => (body: RecordBody) => {
  body.charters = [...body.charters.filter((x) => !(x.by === c.by && x.ecdh_jkt === c.ecdh_jkt)), c]
}

/** My own approvals as a new vault's record holds them: only those my key really signed
 *  (canopy-web hands them over, so each is checked here), with my public key added. The RSA key a
 *  row names is kept only when my key signed for that too. */
export async function myCharters(me: Unlocked, rows: readonly Omit<RecordCharter, 'by_public_jwk'>[]):
  Promise<RecordCharter[]> {
  const myJkt = await jkt(me.publicJwk)
  const out: RecordCharter[] = []
  for (const r of rows) {
    if (r.by !== me.userId || r.by_jkt !== myJkt) continue
    if (!(await verifySignature(me.publicJwk, r.sig, charterMsg(r)))) continue
    const { rsa_kid, rsa_sig, ...charter } = r
    const rsa = !!rsa_kid && !!rsa_sig && await verifySignature(me.publicJwk, rsa_sig, charterRsaMsg(r, rsa_kid))
    out.push({ ...charter, by_public_jwk: minimal(me.publicJwk), ...(rsa ? { rsa_kid, rsa_sig } : {}) })
  }
  return out
}

/** Add each of `charters`. */
export const addCharters = (charters: readonly RecordCharter[]) => (body: RecordBody) => {
  for (const c of charters) addCharter(c)(body)
}
