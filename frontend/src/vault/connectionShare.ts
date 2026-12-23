/**
 * The owner's browser shares a connection: it opens the refresh token sealed to their
 * vault key, signs a grant statement and re-seals the token to the machines the statement
 * allows. canopy-web signs nothing, and opens an envelope only if the statement names it
 * (`canopy_web`, the "Project screens and apps" box), which only the owner can sign.
 *
 * The NORMATIVE definition of every byte is `docs/vault/zk-v1/connections_v1_reference.py`;
 * `connectionShare.test.ts` reproduces its vectors and writes the share that
 * `tests/test_connections_browser_share.py` puts through the real route and the reference.
 *
 * Everything in `ShareStateOut` is canopy-web's claim, so it is checked here:
 *  - a stored statement counts only under the owner's signature, whoever wrote the envelope:
 *    it sets the floor check, the next version and what callers show as today's choices;
 *  - an envelope is read only with its writer's MAC, from the owner's key or a machine the
 *    statement allows. The one exception is canopy-web's first seal, while `unshared` (R4);
 *  - a device is sealed to only when `vault/trust.ts` trusts an endorsement of its exact key
 *    for a chosen agent, or the owner chose it as their own (R14); the candidates only narrow;
 *  - the owner's key is the one the scalar in hand has, whatever the server named.
 *
 * Plaintext tokens stay inside this module: `openForOwner` answers only the account and
 * the verified statement. Read a stored statement from there, never from `state.statement`.
 *
 * Connections v3 (RSA-4096, `docs/vault/connections-v3/`; the v3 primitives are
 * `connectionShareV3.ts`): a stored v3 statement is verified by the owner's RSA key, the one this
 * unlock holds (`Unlocked.rsa`); a `zks3` envelope is read under its v3 writer signature. A share
 * is written as v3 when everything it reaches can take it (`shareFormat`), else as v1 exactly as
 * before; once the stored statement is v3 it is always v3, leaving out what cannot read it.
 *
 * Fleet charters (v1 only): an agent's machine nobody vouched for is reached when a fleet charter
 * the owner signed names its exact ECDH key (`state.my_charters`, each checked here against the
 * owner's own key) and canopy-web says it is for that agent's organisation (`chartered`). The
 * charter then goes into the statement the owner signs (`charters`), so canopy-web cannot add one,
 * for each chartered machine that reads such a statement (`reads_charters`). Any other machine sealed
 * to that cannot read it yet blocks nothing: it stays sealed to and allowed, and reads the same
 * statement once its canopy is updated (canopy-web's `needs_update`).
 */
import { breather } from './breathe'
import type { ShareIn, ShareStateOut } from '@/api/connections'
import type { ZkRecipientsOut } from '@/api/vault'
import {
  checkedSigV3,
  checkedStatementV3,
  isV3Value,
  machineAllowedV3,
  ownerWriter,
  sealedEntriesV3,
  signStatementV3,
  v3EndorserJkt,
  verifyStatementV3,
  writerSigV3,
  writerSigVerifies,
  type SealedEntryV3,
  type StatementV3,
} from './connectionShareV3'
import { verifyRsaBinding } from './keysetV3'
import { assess, loadPins, type Assessment, type Endorser, type Pins } from './trust'
import type { Unlocked } from './userKey'
import { sealTo, type WriteTarget } from './writers'
import {
  b64u,
  ecdhZ,
  hkdf,
  importPublic,
  jkt,
  publicJwk,
  publicJwkOfScalar,
  sealValue,
  SEALED_PREFIX,
  sha256,
  signWithScalar,
  unb64u,
  valueDigest,
  verifySignature,
  bytesToHex,
  charterMsg,
  type Bytes,
  type PublicJwk,
  type Recipient,
  type SealedEntry,
} from './zk'
import { ECDH_ES, RSA_OAEP_4096, kid, openSealedValue, verifyEndorsement, type RsaJwk } from './registry'

type Jwk = { x?: string; y?: string }
type Json = Record<string, unknown>
type Name = 'refresh' | 'access'

const enc = new TextEncoder()
const dec = new TextDecoder()

const STATEMENT_PREFIX = 'canopy-connections/v1/grant|'
const KV = 0
export const MAX_LISTED = 64

export const ACCOUNT_ID = /^[\x21\x23-\x5b\x5d-\x7e]{1,255}$/
export const DECIMAL_ID = /^[1-9][0-9]*$/
export const THUMBPRINT = /^[A-Za-z0-9_-]{43}$/
export const DIGEST = /^[0-9a-f]{64}$/
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const DNS_LABELS = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/
const LOGIN_HOSTS = ['login.salesforce.com', 'test.salesforce.com']
const MY_DOMAIN = '.my.salesforce.com'

const REFRESH_KEYS = ['account_id', 'client_id', 'instance_url', 'issued_at', 'login_host', 'owner_key', 'provider',
  'refresh_token', 'scopes', 'statement_floor', 'v']
const ACCESS_KEYS = ['access_token', 'account_id', 'expires_at', 'instance_url', 'owner_key', 'scope',
  'statement_floor', 'v']
const STATEMENT_KEYS = ['account_id', 'agents', 'connection', 'endorsers', 'my_computers', 'v', 'version']
/** `canopy_web` is optional: present only when the owner named canopy-web, never null or empty. */
// The optional members (`canopy_web`, `charters`), each present or not.
const STATEMENT_KEY_SETS = new Set([[], ['canopy_web'], ['charters'], ['canopy_web', 'charters']]
  .map((extra) => [...STATEMENT_KEYS, ...extra].sort().join()))
/** A statement's charter, as canopy `connections/wire.py` checks it: these keys and no other. */
const CHARTER_KEYS = ['aws_account', 'by_jkt', 'ecdh_jkt', 'fleet_id', 'issued_at', 'owner', 'role_arn', 'sig',
                      'tree_root'] as const
export const MAX_CHARTERS = 16
const CHARTER_TEXT = /^[\x21\x23-\x5b\x5d-\x7b\x7d\x7e]{0,255}$/
const SIG64 = /^[A-Za-z0-9_-]{86}$/

/** This browser will not read or write what it was handed. `code` says why; never a secret. */
export class ShareRefused extends Error {
  readonly code: string

  constructor(code: string, detail: string) {
    super(detail)
    this.name = 'ShareRefused'
    this.code = code
  }
}

export interface Statement {
  account_id: string
  agents: string[]
  connection: string
  endorsers: string[]
  my_computers: string[]
  v: 1
  version: number
  /** The thumbprint of the canopy-web key the owner lets use this connection. Absent when none. */
  canopy_web?: string
  /** Fleet charters the owner signed, whose fleet machines this connection reaches. Absent when none. */
  charters?: StatementCharter[]
}

/** A fleet charter as a statement carries it: the charter's fields, its signer's key and signature. */
export interface StatementCharter {
  aws_account: string; by_jkt: string; ecdh_jkt: string; fleet_id: string; issued_at: string; owner: string
  role_arn: string; sig: string; tree_root: string
}

export type { StatementV3 }
/** A stored statement, by its format: v1 (P-256) or v3 (RSA-4096). */
export type AnyStatement = Statement | StatementV3

export interface OpenedAccount { account_id: string; instance_url: string; provider: string }
/** `canopyWeb`: the owner lets canopy-web use this connection itself, with nobody present. */
export interface ShareChoice { agents: string[]; myComputers: string[]; canopyWeb?: boolean }
export interface LeftOut { target: string; runner_name: string; agent_id: string; why: string }

/** A writer, for `writerSig`: only the owner's member key in production. */
export interface Writer { kind: 'device' | 'member'; target: string; privateKey: CryptoKey; publicJwk: Jwk }

interface OwnerKey { userId: string; publicJwk: PublicJwk; jkt: string }

/** Who this browser trusts for this connection's candidates: read once, then used to choose. */
export interface Trust {
  owner: OwnerKey
  /** Candidate keys whose thumbprint matched and that are points on the curve. */
  keys: Map<string, Jwk>
  /** Agent id → its `vault/trust.ts` verdict on that agent's machines. */
  assessments: Map<string, Assessment>
  /** What a v3 share could seal to, checked once here so choosing stays synchronous. */
  v3: TrustV3
  /** The owner's own live fleet charters (`state.my_charters`) whose signature this browser checked
   *  with the owner's key, by the fleet ECDH thumbprint they name. */
  charters: Map<string, StatementCharter[]>
}

/** The keys a v3 share needs, each checked by this browser (connections v3). */
export interface TrustV3 {
  /** The owner's RSA key in hand (`Unlocked.rsa`), when it is the one canopy-web names for them
   *  (`owner_rsa`) and their P-256 key binds it; why not otherwise. */
  owner: { kid: string; publicJwk: RsaJwk; binding: Record<string, unknown> } | { why: string; code: string }
  /** canopy-web's RSA recipient and signing keys, each matching its kid; null when it has none usable. */
  server: { kid: string; publicJwk: RsaJwk; signerKid: string } | null
  /** Each of the owner's own computers by ECDH thumbprint: its approved RSA key (kid checked),
   *  null when it has none, `bad` when the key does not match its kid. */
  computers: Map<string, { kid: string; publicJwk: RsaJwk } | null | 'bad'>
  /** Valid endorsements v3 of a machine's key, by a person this browser trusts (or the owner). */
  vouches: { agentId: string; target: string; jkt: string }[]
}

// ---- the grant statement (contract §0.3) ------------------------------------------------

export const badStatement = (detail: string) => new ShareRefused('bad-statement', `The grant statement ${detail}.`)

export function sortedUnique(items: unknown, pattern: RegExp, what: string): string[] {
  if (!Array.isArray(items) || items.length > MAX_LISTED) throw badStatement(`lists more than ${MAX_LISTED} ${what}`)
  if (!items.every((i) => typeof i === 'string' && pattern.test(i))) throw badStatement(`has a malformed entry in ${what}`)
  const want = [...new Set(items as string[])].sort()
  if (want.length !== items.length || want.some((x, i) => x !== items[i])) throw badStatement(`must keep ${what} sorted, once each`)
  return want
}

/** A statement's `charters`, exactly its shape (canopy `wire._charters_shape`), each rebuilt with its
 *  keys in sorted order so the signed text is Python's. Says nothing of whether one counts. */
export function checkedCharters(items: unknown): StatementCharter[] {
  if (!Array.isArray(items) || items.length > MAX_CHARTERS) throw badStatement(`lists more than ${MAX_CHARTERS} charters`)
  const out = items.map((c): StatementCharter => {
    const r = c as Json
    if (!r || typeof r !== 'object' || Array.isArray(r) || Object.keys(r).sort().join() !== CHARTER_KEYS.join()
        || !CHARTER_KEYS.every((k) => typeof r[k] === 'string')) throw badStatement('has a malformed charter')
    const f = r as unknown as StatementCharter
    if (!THUMBPRINT.test(f.ecdh_jkt) || !THUMBPRINT.test(f.by_jkt) || !SIG64.test(f.sig)
        || !(['aws_account', 'fleet_id', 'issued_at', 'owner', 'role_arn', 'tree_root'] as const)
          .every((k) => CHARTER_TEXT.test(f[k]))
        || !f.tree_root || !f.fleet_id || !f.role_arn || !f.issued_at) throw badStatement('has a malformed charter')
    return { aws_account: f.aws_account, by_jkt: f.by_jkt, ecdh_jkt: f.ecdh_jkt, fleet_id: f.fleet_id,
             issued_at: f.issued_at, owner: f.owner, role_arn: f.role_arn, sig: f.sig, tree_root: f.tree_root }
  })
  const sigs = out.map((c) => c.sig)
  if (new Set(sigs).size !== sigs.length || sigs.some((x, i) => i > 0 && sigs[i - 1] >= x)) {
    throw badStatement('must keep its charters sorted by signature, once each')
  }
  return out
}

/** Is `c` a charter the owner's key signed? Never throws. */
export async function charterSignedBy(c: StatementCharter, owner: { publicJwk: Jwk; jkt: string }): Promise<boolean> {
  if (c.by_jkt !== owner.jkt) return false
  try {
    return await verifySignature(owner.publicJwk, c.sig, charterMsg(c))
  } catch {
    return false
  }
}

function checkedStatement(st: unknown): Statement {
  const s = st as Json
  const keys = s && typeof s === 'object' ? Object.keys(s).sort().join() : ''
  if (!STATEMENT_KEY_SETS.has(keys)) throw badStatement('does not have exactly its fields')
  if ('canopy_web' in s && (typeof s.canopy_web !== 'string' || !THUMBPRINT.test(s.canopy_web))) {
    throw badStatement('names a malformed canopy-web key')
  }
  if (s.v !== 1) throw badStatement('is not v1')
  if (!Number.isSafeInteger(s.version) || (s.version as number) < 1) throw badStatement('has no valid version')
  if (typeof s.account_id !== 'string' || !ACCOUNT_ID.test(s.account_id)) throw badStatement('names a malformed account')
  if (typeof s.connection !== 'string' || !UUID.test(s.connection)) throw badStatement('names a malformed connection')
  return {
    account_id: s.account_id,
    agents: sortedUnique(s.agents, DECIMAL_ID, 'agents'),
    // Sorted between `agents` and `connection`, and only when named.
    ...('canopy_web' in s ? { canopy_web: s.canopy_web as string } : {}),
    ...('charters' in s ? { charters: checkedCharters(s.charters) } : {}),
    connection: s.connection,
    endorsers: sortedUnique(s.endorsers, THUMBPRINT, 'endorsers'),
    my_computers: sortedUnique(s.my_computers, THUMBPRINT, 'computers'),
    v: 1,
    version: s.version as number,
  }
}

/** The text the owner signs. Keys in sorted order, and every value is ASCII, so this is
 *  byte for byte what Python's `json.dumps(sort_keys=True, ensure_ascii=True)` writes. */
export function statementMessage(st: Statement): string {
  return STATEMENT_PREFIX + JSON.stringify(checkedStatement(st))
}

export async function signStatement(st: Statement, scalar: Uint8Array, signerPub: Jwk): Promise<string> {
  return signWithScalar(scalar, signerPub, statementMessage(st))
}

export async function verifyStatement(st: Statement, sig: string, signerPub: Jwk): Promise<boolean> {
  return verifySignature(signerPub, sig, statementMessage(st))
}

// ---- writer MACs (contract §0.4) --------------------------------------------------------

/** `json.dumps(v, sort_keys=True, separators=(",", ":"))`: sorted keys, and non-ASCII escaped. */
export function pythonJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(pythonJson).join(',')}]`
  if (value && typeof value === 'object') {
    const o = value as Json
    return `{${Object.keys(o).sort().map((k) => `${pythonJson(k)}:${pythonJson(o[k])}`).join(',')}}`
  }
  return JSON.stringify(value).replace(/[\u0080-￿]/g,
    (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`)
}

export async function entryDigest(entry: SealedEntry): Promise<string> {
  return bytesToHex(await sha256(enc.encode(pythonJson(entry))))
}

export async function envelopeMsg(binding: string, name: string, expect: string, entry: SealedEntry): Promise<string> {
  return `canopy-connections/v1/envelope|${binding}|${name}|${expect}|${await entryDigest(entry)}`
}

export const envelopeMacInfo = (binding: string, name: string, kind: string, target: string) =>
  `canopy-connections/v1/envelope-mac|${binding}|${name}|${kind}:${target}`

async function macKey(binding: string, name: string, entry: SealedEntry, own: CryptoKey, peer: Jwk, usage: KeyUsage) {
  const z = await ecdhZ(own, peer)
  const raw = await hkdf(z, new Uint8Array(0), envelopeMacInfo(binding, name, entry.kind, entry.target))
  return globalThis.crypto.subtle.importKey('raw', raw, { name: 'HMAC', hash: 'SHA-256' }, false, [usage])
}

/** The MAC over one entry, keyed by ECDH(own static key, peer's): the writer computes it
 *  against the recipient's key, the recipient against the writer's. */
export async function envelopeMac(binding: string, name: string, expect: string, entry: SealedEntry,
                                  own: CryptoKey, peer: Jwk): Promise<string> {
  const key = await macKey(binding, name, entry, own, peer, 'sign')
  const msg = enc.encode(await envelopeMsg(binding, name, expect, entry))
  return b64u(new Uint8Array(await globalThis.crypto.subtle.sign('HMAC', key, msg)))
}

/** Constant time, by WebCrypto's own HMAC verify. */
async function macChecks(binding: string, name: string, expect: string, entry: SealedEntry, mac: string,
                         own: CryptoKey, peer: Jwk): Promise<boolean> {
  const key = await macKey(binding, name, entry, own, peer, 'verify')
  const msg = enc.encode(await envelopeMsg(binding, name, expect, entry))
  return globalThis.crypto.subtle.verify('HMAC', key, unb64u(mac) as Bytes, msg)
}

const badEnvelope = () => new ShareRefused('bad-envelope', 'This connection’s envelope is malformed.')

function sealedEntries(stored: string): SealedEntry[] {
  if (typeof stored !== 'string' || !stored.startsWith(SEALED_PREFIX)) throw badEnvelope()
  let body: { kv?: unknown; r?: unknown }
  try {
    body = JSON.parse(dec.decode(unb64u(stored.slice(SEALED_PREFIX.length))))
  } catch {
    throw badEnvelope()
  }
  if (body?.kv !== KV || !Array.isArray(body.r) || body.r.length < 1 || body.r.length > MAX_LISTED) throw badEnvelope()
  const seen = new Set<string>()
  for (const e of body.r as Json[]) {
    if (!e || typeof e !== 'object' || Object.keys(e).sort().join() !== 'ct,epk,kind,target'
        || typeof e.kind !== 'string' || typeof e.target !== 'string') throw badEnvelope()
    seen.add(`${e.kind}:${e.target}`)
  }
  if (seen.size !== body.r.length) throw badEnvelope()
  return body.r as SealedEntry[]
}

/** The sig stored beside an envelope: one MAC per entry, in entry order. `recipients` must
 *  hold every entry's key. */
export async function writerSig(binding: string, name: string, expect: string, stored: string, writer: Writer,
                                recipients: Recipient[]): Promise<Json> {
  const keys = new Map(recipients.map((r) => [`${r.kind}:${r.target}`, r.publicJwk]))
  const macs = []
  for (const e of sealedEntries(stored)) {
    const peer = keys.get(`${e.kind}:${e.target}`)
    if (!peer) throw badEnvelope()
    macs.push({ kind: e.kind, target: e.target, mac: await envelopeMac(binding, name, expect, e, writer.privateKey, peer) })
  }
  return { by: { kind: writer.kind, target: writer.target, public_jwk: publicJwk(writer.publicJwk) }, expect, macs }
}

// ---- reading what canopy-web hands over ---------------------------------------------------

const badSig = (detail: string) => new ShareRefused('bad-sig', `The writer’s signature ${detail}.`)

interface By { kind: string; target: string; public_jwk: Jwk }

async function checkedSig(sig: unknown, entries: SealedEntry[]): Promise<{ by: By; expect: string; macs: Map<string, string> }> {
  const s = sig as Json
  if (!s || typeof s !== 'object' || Object.keys(s).sort().join() !== 'by,expect,macs') throw badSig('is malformed')
  const by = s.by as By
  if (!by || typeof by !== 'object' || Object.keys(by).sort().join() !== 'kind,public_jwk,target'
      || typeof by.target !== 'string' || typeof by.kind !== 'string') throw badSig('names its writer badly')
  const jwk = by.public_jwk as Json
  if (!jwk || typeof jwk !== 'object' || Object.keys(jwk).sort().join() !== 'crv,kty,x,y'
      || jwk.kty !== 'EC' || jwk.crv !== 'P-256') throw badSig('does not carry exactly a P-256 public key')
  try {
    await importPublic(by.public_jwk)
  } catch {
    throw badSig('carries a key that is not on P-256')
  }
  if (typeof s.expect !== 'string' || !(s.expect === '' || DIGEST.test(s.expect))) throw badSig('names a malformed digest')
  if (!Array.isArray(s.macs)) throw badSig('has no MAC list')
  const macs = new Map<string, string>()
  for (const m of s.macs as Json[]) {
    if (!m || typeof m !== 'object' || Object.keys(m).sort().join() !== 'kind,mac,target'
        || typeof m.mac !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(m.mac)) throw badSig('has a malformed MAC')
    macs.set(`${m.kind}:${m.target}`, m.mac)
  }
  const want = entries.map((e) => `${e.kind}:${e.target}`)
  if (macs.size !== s.macs.length || macs.size !== want.length || !want.every((k) => macs.has(k))) {
    throw badSig('does not cover exactly this envelope’s recipients')
  }
  return { by, expect: s.expect, macs }
}

/** A device the stored statement allows: one of `my_computers`, or an endorsement of its
 *  exact key for an agent it lists, by the owner or someone it names. The statement says
 *  who may vouch here, not this browser's pins: this is the check every machine makes.
 *  `stored` has passed `storedStatement`, so it is the owner's own word. */
async function deviceAllowed(thumb: string, state: ShareStateOut, stored: AnyStatement | null,
                             owner: OwnerKey): Promise<boolean> {
  // A v3 statement names machines by the keys v3 writers sign with (`authenticateV3`): a v1 MAC
  // from a machine counts under it only while unshared, as any device writer's does.
  if (!stored || stored.v !== 1) return false
  if (stored.canopy_web === thumb) return true
  if (stored.my_computers.includes(thumb)) return true
  // A fleet machine a charter in the statement names, signed by the owner's key and still live
  // (canopy-web lists it among the owner's charters: a withdrawn one is not).
  const live = new Set((state.my_charters ?? []).map((c) => c.sig))
  for (const c of stored.charters ?? []) {
    if (c.ecdh_jkt === thumb && live.has(c.sig) && await charterSignedBy(c, owner)) return true
  }
  const vouchers = new Set([owner.jkt, ...stored.endorsers])
  for (const e of state.endorsements ?? []) {
    if (e.kind !== 'device' || e.target !== thumb || e.key_jkt !== thumb || !e.by_public_jwk) continue
    if (!stored.agents.includes(String(e.agent_id))) continue
    const signer = e.by_public_jwk as Jwk
    if (vouchers.has(await jkt(signer)) && await verifyEndorsement(e as unknown as Record<string, unknown>,
      String(e.agent_id), signer)) return true
  }
  return false
}

/** While the row is `unshared` the owner has signed nothing yet, so a device writer is accepted
 *  on its MAC alone (`authenticate` checked it by the writer's own key), as the unsigned first seal
 *  is: canopy-web's seal after sign-in, whether or not it can report its key just now. Once shared,
 *  only a statement the owner signed that names the writer admits it (`deviceAllowed`);
 *  `server.thumbprint` never does. */
const whileUnshared = (state: ShareStateOut): boolean => state.state === 'unshared'

/** Refuse unless `sig` proves who wrote this recipient's entry, and they may have. */
async function authenticate(state: ShareStateOut, stored: AnyStatement | null, owner: OwnerKey, me: Unlocked, name: Name,
                            entries: SealedEntry[], entry: SealedEntry, sig: unknown): Promise<void> {
  const { by, expect, macs } = await checkedSig(sig, entries)
  const thumb = await jkt(by.public_jwk)
  if (by.kind === 'device' ? by.target !== thumb : !(by.kind === 'member' && DECIMAL_ID.test(by.target))) {
    throw badSig('names its writer by the wrong key')
  }
  const mac = macs.get(`${entry.kind}:${entry.target}`) as string
  if (!(await macChecks(state.binding, name, expect, entry, mac, me.privateKey, by.public_jwk))) {
    throw new ShareRefused('bad-mac', 'Whoever wrote this connection’s envelope cannot be proven.')
  }
  const allowed = by.kind === 'member'
    ? by.target === owner.userId && thumb === owner.jkt
    : whileUnshared(state) || await deviceAllowed(thumb, state, stored, owner)
  if (!allowed) throw new ShareRefused('bad-writer', 'This connection’s envelope was written by someone it does not allow.')
}

const noRsa = () => new ShareRefused('no-rsa',
  'This connection is sealed with your RSA-4096 key, which this unlock did not open. Unlock your vault key again.')

/** `authenticate` for a `zks3` envelope (connections v3 §4): `sig` is a v3 writer signature that
 *  lists the owner's own entry as stored and verifies, by a writer the statement allows: the owner
 *  by the RSA key in hand; canopy-web by the two kids the owner's v3 statement names; a machine by
 *  its own key, one of `my_computers` or vouched for by endorsement v3. A device writer needs a v3
 *  statement the owner signed: there is no unsigned exception for a v3 envelope. */
async function authenticateV3(state: ShareStateOut, stored: AnyStatement | null, owner: OwnerKey, me: Unlocked,
                              name: Name, value: string, entry: SealedEntryV3, sig: unknown): Promise<void> {
  const s = await checkedSigV3(sig)
  if (!(await writerSigVerifies(state.binding, name, value, s, entry.kind, entry.target))) {
    throw new ShareRefused('bad-mac', 'Whoever wrote this connection’s envelope cannot be proven.')
  }
  const writerKid = await kid(s.by.public_jwk)
  let allowed: boolean
  if (s.by.kind === 'member') {
    if (!me.rsa) throw noRsa()
    allowed = s.by.target === owner.userId && writerKid === me.rsa.kid
  } else if (!stored || stored.v !== 3) {
    allowed = false
  } else if (stored.canopy_web && s.by.target === stored.canopy_web) {
    allowed = writerKid === stored.canopy_web_signer
  } else {
    allowed = writerKid === s.by.target && await machineAllowedV3(s.by.target, state, stored, owner.jkt)
  }
  if (!allowed) throw new ShareRefused('bad-writer', 'This connection’s envelope was written by someone it does not allow.')
}

function myDomain(host: string): boolean {
  return host.endsWith(MY_DOMAIN) && host.length <= 253 && DNS_LABELS.test(host.slice(0, -MY_DOMAIN.length))
}

function instanceOk(url: string): boolean {
  return url.startsWith('https://') && myDomain(url.slice('https://'.length).replace(/\/$/, ''))
}

function checkHosts(provider: unknown, loginHost: unknown, instanceUrl: unknown): void {
  const ok = provider === 'salesforce'
    ? typeof loginHost === 'string' && (LOGIN_HOSTS.includes(loginHost) || myDomain(loginHost))
      && typeof instanceUrl === 'string' && instanceOk(instanceUrl)
    // A provider with no hosts of its own (Google): both are "" in the plaintext.
    : loginHost === '' && instanceUrl === ''
  if (!ok) throw new ShareRefused('bad-host', 'This connection names a host its provider does not use.')
}

const badPlaintext = (name: Name) => new ShareRefused('bad-plaintext', `The ${name} envelope does not hold what it should.`)

function parsed(text: string, name: Name): Json {
  try {
    const plain = JSON.parse(text) as Json
    if (plain && typeof plain === 'object') return plain
  } catch {
    // reported below, without the text
  }
  throw badPlaintext(name)
}

function checkFloor(plain: Json, name: Name, stored: AnyStatement | null): void {
  if (!Number.isSafeInteger(plain.statement_floor) || (plain.statement_floor as number) < 0) throw badPlaintext(name)
  if ((stored?.version ?? 0) < (plain.statement_floor as number)) {
    throw new ShareRefused('statement-below-floor',
      `This connection’s stored statement is older than the ${name} envelope allows: canopy-web may be replaying an old one.`)
  }
}

interface Opened { owner: OwnerKey; stored: AnyStatement | null; refresh: Json; access: Json | null }

/** The stored statement, once it is the owner's: about this connection and account, and
 *  signed by the key in hand. `readRefresh` then refuses any envelope whose sealed
 *  `owner_key` is not that key's thumbprint, and nothing leaves `readAll` before both pass.
 *  A real row always has both: a share writes them together and a reconnect leaves them.
 *  A v3 statement is the owner's RSA key's word: the one this unlock holds, which must be
 *  the one canopy-web names for them and the one the statement says signed it. */
async function storedStatement(state: ShareStateOut, owner: OwnerKey, me: Unlocked): Promise<AnyStatement | null> {
  if (!state.statement) return null
  const v3 = (state.statement as Json).v === 3
  const st: AnyStatement = v3 ? checkedStatementV3(state.statement) : checkedStatement(state.statement)
  if (st.connection !== state.id) throw badStatement('names another connection')
  if (st.account_id !== state.account_id) throw badStatement('names another account')
  let ok: boolean
  if (st.v === 3) {
    if (!me.rsa) throw noRsa()
    if (st.by_kid !== me.rsa.kid || state.owner_rsa?.kid !== me.rsa.kid) {
      throw new ShareRefused('bad-owner-rsa', 'canopy-web names another RSA key as yours for this connection.')
    }
    ok = !!state.statement_sig && await verifyStatementV3(st, state.statement_sig, me.rsa.publicJwk)
  } else {
    ok = !!state.statement_sig && await verifyStatement(st, state.statement_sig, owner.publicJwk)
  }
  if (!ok) {
    throw new ShareRefused('bad-statement-sig', 'You did not sign the grant statement canopy-web shows for this connection.')
  }
  return st
}

/** Prove the writer of `value`'s entry for the owner, by its format: a `zks3` value by its v3
 *  writer signature, anything else by v1's MACs. Returns false when the owner has no entry. */
async function provenForOwner(state: ShareStateOut, stored: AnyStatement | null, owner: OwnerKey, me: Unlocked,
                              name: Name, value: string, sig: unknown, unsignedOk: boolean): Promise<boolean> {
  if (isV3Value(value)) {
    const entry = sealedEntriesV3(value).find((e) => e.kind === 'member' && e.target === owner.userId)
    if (!entry) return false
    if (entry.alg === RSA_OAEP_4096 && !me.rsa) throw noRsa()
    if (!sig) throw new ShareRefused('unsigned', `Nobody vouches for this connection’s ${name} envelope.`)
    await authenticateV3(state, stored, owner, me, name, value, entry, sig)
    return true
  }
  const entries = sealedEntries(value)
  const entry = entries.find((e) => e.kind === 'member' && e.target === owner.userId)
  if (!entry) return false
  if (sig) {
    await authenticate(state, stored, owner, me, name, entries, entry, sig)
  } else if (!unsignedOk) {
    throw new ShareRefused('unsigned', name === 'refresh'
      ? 'Nobody vouches for this connection’s envelope, and it is already shared.'
      : 'Nobody vouches for this connection’s access envelope.')
  }
  return true
}

async function readRefresh(state: ShareStateOut, stored: AnyStatement | null, owner: OwnerKey, me: Unlocked): Promise<Json> {
  if (!(await provenForOwner(state, stored, owner, me, 'refresh', state.sealed, state.sealed_sig,
                             state.state === 'unshared'))) {
    throw new ShareRefused('not-for-me', 'This connection is not sealed to your vault key.')
  }
  let text: string
  try {
    text = await openSealedValue(state.sealed, state.binding, 'refresh', 'member', owner.userId, me)
  } catch {
    throw new ShareRefused('cannot-open', 'Your vault key does not open this connection.')
  }
  const plain = parsed(text, 'refresh')
  if (Object.keys(plain).sort().join() !== REFRESH_KEYS.join() || plain.v !== 1) throw badPlaintext('refresh')
  if (plain.provider !== state.provider) throw badPlaintext('refresh')
  if (typeof plain.refresh_token !== 'string' || !plain.refresh_token
      || typeof plain.client_id !== 'string' || !plain.client_id) throw badPlaintext('refresh')
  checkHosts(plain.provider, plain.login_host, plain.instance_url)
  if (plain.owner_key !== owner.jkt) throw new ShareRefused('bad-owner-key', 'This connection names another key as its owner.')
  if (plain.account_id !== state.account_id) throw new ShareRefused('account-mismatch', 'This connection opened to another account.')
  checkFloor(plain, 'refresh', stored)
  return plain
}

/** The opened `access`, or null when there is none for the owner to re-seal. What the owner
 *  cannot open is left out of a share; what they can, but that does not belong, is refused. */
async function readAccess(state: ShareStateOut, stored: AnyStatement | null, owner: OwnerKey, me: Unlocked,
                          refresh: Json): Promise<Json | null> {
  if (!state.access_sealed) return null
  try {
    if (isV3Value(state.access_sealed)) sealedEntriesV3(state.access_sealed)
    else sealedEntries(state.access_sealed)
  } catch {
    return null
  }
  if (!(await provenForOwner(state, stored, owner, me, 'access', state.access_sealed, state.access_sig, false))) return null
  let text: string
  try {
    text = await openSealedValue(state.access_sealed, state.binding, 'access', 'member', owner.userId, me)
  } catch {
    return null
  }
  const plain = parsed(text, 'access')
  if (Object.keys(plain).sort().join() !== ACCESS_KEYS.join() || plain.v !== 1) throw badPlaintext('access')
  if (typeof plain.access_token !== 'string' || !plain.access_token || !Number.isSafeInteger(plain.expires_at)) throw badPlaintext('access')
  if (plain.owner_key !== refresh.owner_key || plain.account_id !== refresh.account_id) {
    throw new ShareRefused('access-mismatch', 'This connection’s access envelope belongs to another owner or account.')
  }
  checkHosts(refresh.provider, refresh.login_host, plain.instance_url)
  checkFloor(plain, 'access', stored)
  return plain
}

/** The owner's key as the scalar in hand has it; the server's copy is only compared. */
async function ownerOf(state: ShareStateOut, me: Unlocked): Promise<OwnerKey> {
  let pub: PublicJwk
  try {
    pub = me.scalar ? await publicJwkOfScalar(me.scalar, me.publicJwk) : publicJwk(me.publicJwk)
  } catch {
    throw new ShareRefused('bad-owner-key', 'Your vault key’s public half does not match it.')
  }
  const thumb = await jkt(pub)
  if (state.owner.user_id !== me.userId || (await jkt(state.owner.public_jwk as Jwk)) !== thumb) {
    throw new ShareRefused('bad-owner-key', 'canopy-web names another key as this connection’s owner.')
  }
  return { userId: me.userId, publicJwk: pub, jkt: thumb }
}

async function readAll(state: ShareStateOut, me: Unlocked): Promise<Opened> {
  const owner = await ownerOf(state, me)
  if (!UUID.test(state.id) || state.binding !== `connection:${state.id}`) {
    throw new ShareRefused('bad-binding', 'This connection’s binding is not its own.')
  }
  const stored = await storedStatement(state, owner, me)
  const refresh = await readRefresh(state, stored, owner, me)
  return { owner, stored, refresh, access: await readAccess(state, stored, owner, me, refresh) }
}

/** Open the connection enough to say which account it is and what its owner last signed
 *  (null before the first share). The token stays in here: `buildShare` opens it again
 *  with the same unlocked key. A v3 statement names the owner's computers by their v3 keys:
 *  `signedComputers` says which candidates those are. */
export async function openForOwner(state: ShareStateOut, me: Unlocked):
    Promise<{ account: OpenedAccount; statement: AnyStatement | null }> {
  const { refresh, stored } = await readAll(state, me)
  return { account: { account_id: refresh.account_id as string, instance_url: refresh.instance_url as string,
                      provider: refresh.provider as string },
           statement: stored }
}

/** The owner's computers a signed statement names, as the candidates call them (their ECDH
 *  thumbprint, what `ShareChoice.myComputers` holds). A v3 statement names one by its RSA kid,
 *  or by its ECDH thumbprint while it has no RSA key; one no candidate matches is kept as named. */
export function signedComputers(state: ShareStateOut, statement: { v?: number; my_computers: string[] } | null): string[] {
  if (!statement) return []
  if (statement.v !== 3) return [...statement.my_computers]
  const mine = state.candidates.filter((c) => c.kind === 'device' && !c.agent_id && c.mine)
  return statement.my_computers.map((k) => mine.find((c) => (c.rsa_kid || c.target) === k)?.target ?? k)
}

// ---- who may read it (contract §0.5, R14) ------------------------------------------------

async function keyMatches(target: string, jwk: Jwk): Promise<boolean> {
  try {
    await importPublic(jwk)
    return (await jkt(jwk)) === target
  } catch {
    return false
  }
}

/** Read every candidate's key and every agent's endorsements through `vault/trust.ts`, for
 *  the page to show and `buildShare` to seal by. `pins`: this browser's, unless a test says otherwise. */
export async function trustFor(state: ShareStateOut, me: Unlocked, opts: { pins?: Pins; accept?: Set<string> } = {}): Promise<Trust> {
  const owner = await ownerOf(state, me)
  const keys = new Map<string, Jwk>()
  const byAgent = new Map<string, ZkRecipientsOut['recipients'][number][]>()
  const breathe = breather()
  for (const c of state.candidates) {
    await breathe()
    if (c.kind !== 'device' || !(await keyMatches(c.target, c.public_jwk as Jwk))) continue
    keys.set(c.target, c.public_jwk as Jwk)
    if (!c.agent_id) continue
    const rows = byAgent.get(c.agent_id) ?? []
    // A machine's RSA key goes to `assess` too: it is trusted (`sealTo[].rsa`) only through an
    // endorsement v3 of that exact key by someone trusted (connections v3 §3).
    rows.push({ kind: 'device', target: c.target, label: c.runner_name, public_jwk: c.public_jwk, key_jkt: c.target,
                ...(c.rsa_kid && c.rsa_public_jwk ? { rsa_kid: c.rsa_kid, rsa_public_jwk: c.rsa_public_jwk } : {}),
                ...(c.kem_algs?.length ? { kem_algs: c.kem_algs } : {}),
                ...(c.reads_connections_v3 != null ? { reads_v3: c.reads_connections_v3 } : {}) } as never)
    byAgent.set(c.agent_id, rows)
  }
  const pins = opts.pins ?? loadPins()
  const assessments = new Map<string, Assessment>()
  for (const a of state.agents) {
    const data = { agent: a.slug, agent_id: a.id, kv: KV, recipients: byAgent.get(a.id) ?? [],
                   endorsements: (state.endorsements ?? []).filter((e) => e.agent_id === a.id), declared: [], stored: [] }
    assessments.set(a.id, await assess(data as unknown as ZkRecipientsOut,
      { self: { userId: owner.userId, publicJwk: owner.publicJwk }, pins, accept: opts.accept, breathe }))
  }
  const charters = new Map<string, StatementCharter[]>()
  if (state.statement_v !== 3) {
    let mine: StatementCharter[] = []
    try {
      mine = checkedCharters([...(state.my_charters ?? [])].sort((a, b) => (a.sig < b.sig ? -1 : a.sig > b.sig ? 1 : 0)))
    } catch {
      mine = []  // a malformed list is canopy-web's mistake: the share then carries none
    }
    for (const c of mine) {
      if (!(await charterSignedBy(c, owner))) continue
      charters.set(c.ecdh_jkt, [...(charters.get(c.ecdh_jkt) ?? []), c])
    }
  }
  return { owner, keys, assessments, v3: await trustV3(state, me, owner, assessments, breathe), charters }
}

async function rsaMatches(target: string, jwk: unknown): Promise<RsaJwk | null> {
  try {
    const pub = jwk as RsaJwk
    return (await kid(pub)) === target ? { kty: 'RSA', n: pub.n, e: pub.e } : null
  } catch {
    return null
  }
}

/** The v3 half of `trustFor`: every key a v3 share would seal or sign by, checked here. */
async function trustV3(state: ShareStateOut, me: Unlocked, owner: OwnerKey,
                       assessments: Map<string, Assessment>, breathe: () => Promise<void>): Promise<TrustV3> {
  let ownerRsa: TrustV3['owner']
  const named = state.owner_rsa
  const member = state.candidates.find((c) => c.kind === 'member' && c.target === owner.userId)
  if (!me.rsa) {
    ownerRsa = { code: 'no-rsa', why: 'this unlock did not open your RSA-4096 key' }
  } else if (!named || named.kid !== me.rsa.kid || !(await rsaMatches(me.rsa.kid, named.public_jwk))
             || (named.public_jwk as unknown as RsaJwk).n !== me.rsa.publicJwk.n) {
    ownerRsa = { code: 'bad-owner-rsa', why: 'canopy-web does not name your RSA-4096 key as yours' }
  } else if (!(await verifyRsaBinding(owner.userId, owner.publicJwk, me.rsa.publicJwk, named.binding))) {
    ownerRsa = { code: 'bad-owner-rsa', why: 'your vault key does not vouch for the RSA-4096 key canopy-web names' }
  } else if (member?.kem_algs?.length && !member.kem_algs.includes(RSA_OAEP_4096)) {
    ownerRsa = { code: 'policy', why: 'the policy allows no RSA-4096 for you' }
  } else {
    ownerRsa = { kid: me.rsa.kid, publicJwk: me.rsa.publicJwk, binding: named.binding as Record<string, unknown> }
  }

  const sv = state.server
  let server: TrustV3['server'] = null
  if (sv?.rsa && sv.provider_calls && sv.statements_enabled && THUMBPRINT.test(sv.rsa.kid) && THUMBPRINT.test(sv.rsa.signer_kid)) {
    const recipient = await rsaMatches(sv.rsa.kid, sv.rsa.public_jwk)
    const signer = await rsaMatches(sv.rsa.signer_kid, sv.rsa.signer_public_jwk)
    if (recipient && signer) server = { kid: sv.rsa.kid, publicJwk: recipient, signerKid: sv.rsa.signer_kid }
  }

  const computers: TrustV3['computers'] = new Map()
  for (const c of state.candidates) {
    if (c.kind !== 'device' || c.agent_id || !c.mine) continue
    if (!c.rsa_kid) computers.set(c.target, null)
    else {
      const pub = await rsaMatches(c.rsa_kid, c.rsa_public_jwk)
      computers.set(c.target, pub ? { kid: c.rsa_kid, publicJwk: pub } : 'bad')
    }
  }

  // Who vouched (endorsement v3) for a machine's RSA key, so the statement can name them as v1 names
  // the endorsers of its P-256 key: only people this browser trusts for that agent, and the owner.
  const vouches: TrustV3['vouches'] = []
  for (const e of state.endorsements ?? []) {
    if (e.v !== 3) continue
    await breathe()
    const agentId = String(e.agent_id)
    const signer = await v3EndorserJkt(e, agentId)
    if (!signer) continue
    const trusted = signer === owner.jkt || !!assessments.get(agentId)?.endorsers.some((en) => en.by === e.by
      && en.jkt === signer && (en.status === 'self' || en.status === 'pinned' || en.status === 'accepted'))
    if (trusted) vouches.push({ agentId, target: e.target, jkt: signer })
  }
  return { owner: ownerRsa, server, computers, vouches }
}

/** Why `leftOut` names an agent's machine its owner can vouch for (`ownerShare.vouchForMachines`). */
export const NOT_VOUCHED = 'not vouched for by anyone you trust'

/** Where `decide` files a machine it leaves out: one of the owner's computers by its key, a lent one by agent and key. */
const leftKey = (l: LeftOut) => (l.agent_id ? `${l.agent_id}:${l.target}` : l.target)

/** `charters`: the fleet keys a share reaches for an agent only through a charter (the statement
 *  then carries it, and the share is v1). */
interface Decision {
  sealTo: Map<string, Recipient>; computers: string[]; agentDevices: Set<string>; leftOut: Map<string, LeftOut>
  charters: Set<string>
}

const chartersTooOld = (state: ShareStateOut) => 'its canopy CLI can’t read a fleet approval in a connection yet'
  + (state.charters_min_cli ? ` (needs canopy ${state.charters_min_cli} or later)` : '')

function decide(state: ShareStateOut, choice: ShareChoice, trust: Trust): Decision {
  const agents = new Set(choice.agents)
  const computers = new Set(choice.myComputers)
  const sealTo = new Map<string, Recipient>()
  const mine = new Set<string>()
  const agentDevices = new Set<string>()
  // Keyed by `leftKey`: a lent machine once per agent, since a box opens it for an agent only by an
  // endorsement for THAT agent. Several agents (and several runners of one fleet) share one key, and
  // that key being reached for one agent says nothing about another.
  const out = new Map<string, LeftOut>()
  const offered = new Set<string>()
  // A lent machine nobody vouched for that agent, that a charter of the owner's covers for it: reached
  // (and the charter signed in) when it reads a statement with charters itself. It may be vouched for
  // another agent too: the charter is what reaches it for this one.
  const chartered = new Map<string, LeftOut>()
  for (const c of state.candidates) {
    if (c.kind !== 'device') continue
    const own = !c.agent_id && computers.has(c.target)
    const lent = !!c.agent_id && agents.has(c.agent_id)
    if (!own && !lent) continue
    if (own) offered.add(c.target)
    const key = trust.keys.get(c.target)
    const vouched = lent && !!trust.assessments.get(c.agent_id)?.sealTo.some((r) => r.target === c.target)
    const why = !key ? 'its key does not match its thumbprint'
      : own && !c.mine ? 'it is not one of your computers'
        : lent && !vouched ? NOT_VOUCHED
          : ''
    const left = { target: c.target, runner_name: c.runner_name, agent_id: c.agent_id, why }
    if (key && why === NOT_VOUCHED && c.chartered && trust.charters.has(c.target)) {
      chartered.set(leftKey(left), left)
      continue
    }
    if (why || !key) {
      out.set(leftKey(left), left)
      continue
    }
    sealTo.set(c.target, { kind: 'device', target: c.target, publicJwk: key })
    if (own) mine.add(c.target)
    else agentDevices.add(c.target)
  }
  for (const target of computers) {
    if (!offered.has(target)) out.set(target, { target, runner_name: '', agent_id: '', why: 'not one of your enrolled computers' })
  }
  // A machine reached only through a charter must read it. Any other machine sealed to that can't read it yet
  // keeps its place and reads it once updated, so it never holds the charter back from the rest.
  const charters = new Set<string>()
  if (chartered.size) {
    const reads = (t: string) => {
      const rows = state.candidates.filter((c) => c.kind === 'device' && c.target === t)
      return rows.length > 0 && rows.every((c) => c.reads_charters === true)
    }
    for (const [k, left] of chartered) {
      const t = left.target
      if (!reads(t)) {
        out.set(k, { ...left, why: `${NOT_VOUCHED}, and ${chartersTooOld(state)}` })
        continue
      }
      sealTo.set(t, { kind: 'device', target: t, publicJwk: trust.keys.get(t)! })
      agentDevices.add(t)
      charters.add(t)
    }
  }
  // One of the owner's own computers left out is reached anyway when it is sealed to for an agent. A lent
  // machine left out for an agent stays left out for that agent, however many others it is sealed for.
  for (const [k, left] of out) if (!left.agent_id && sealTo.has(left.target)) out.delete(k)
  return { sealTo, computers: [...mine], agentDevices, leftOut: out, charters }
}

/** Who a share with `choice` is sealed to besides canopy-web: the owner, and each chosen machine
 *  this browser will vouch for. Why the rest were left out is `leftOut`. `choice.canopyWeb` is not
 *  read here: `buildShare` adds canopy-web (`serverRecipient`) to both envelopes when it is ticked. */
export function chooseRecipients(state: ShareStateOut, choice: ShareChoice, trust: Trust): Recipient[] {
  const owner: Recipient = { kind: 'member', target: trust.owner.userId, publicJwk: trust.owner.publicJwk }
  return [owner, ...decide(state, choice, trust).sealTo.values()]
}

/** The chosen machines a share with `choice` will not seal to, each named with why: those
 *  `chooseRecipients` leaves out, and under a v3 share the ones that cannot take v3. */
export function leftOut(state: ShareStateOut, choice: ShareChoice, trust: Trust): LeftOut[] {
  const d = decide(state, choice, trust)
  // A machine is left out for v3's sake only when the share must be v3: otherwise it is v1 and reaches it.
  if (!mustBeV3(state, null)) return [...d.leftOut.values()]
  const format = planV3(state, choice, trust, d, true)
  return [...d.leftOut.values(), ...(format.v === 3 && 'plan' in format ? format.plan.leftOut : [])]
}

// ---- v1 or v3 (connections v3) ------------------------------------------------------------

/** A machine a v3 share seals to: its ECDH thumbprint (as candidates name it), its v3 key (what
 *  `my_computers` and its entry name it by) and how it is sealed to. */
interface MachineV3 { ecdh: string; v3Key: string; own: boolean; target: WriteTarget }
interface PlanV3 { machines: MachineV3[]; server: TrustV3['server']; leftOut: LeftOut[] }
type Format = { v: 1; why: string } | { v: 3; plan: PlanV3 } | { v: 3; refused: ShareRefused; why: string }

/** Once the stored statement is v3 a share is always v3 (canopy-web refuses a v1 one,
 *  `statement_downgrade`). `stored`: the verified one, when the caller has it. */
function mustBeV3(state: ShareStateOut, stored: AnyStatement | null): boolean {
  return state.statement_v === 3 || stored?.v === 3 || (state.statement as Json | null | undefined)?.v === 3
}

const cliTooOld = (state: ShareStateOut) => 'its canopy CLI can’t read RSA-4096 connections yet'
  + (state.connections_v3_min_cli ? ` (needs canopy ${state.connections_v3_min_cli} or later)` : '')

/** Can a share with `choice` be v3, and how. Conservative, so a working connection never breaks:
 *  v3 needs the owner's RSA key (`trust.v3.owner`), canopy-web's RSA keys when it is chosen, and
 *  every machine sealed to reading connections v3, with a key v3 may seal to: an agent's machine
 *  its RSA key vouched for by someone trusted (`assess`), one of the owner's computers its
 *  approved RSA key, or its ECDH key (`ecdh-es`) while it has none. Short of that the share is v1,
 *  unless it must be v3 (`mustV3`): then the machines that cannot take it are left out, and a
 *  missing owner or canopy-web key refuses the share. */
function planV3(state: ShareStateOut, choice: ShareChoice, trust: Trust, d: Decision, mustV3: boolean): Format {
  // Only a v1 statement carries fleet charters: a share that reaches a machine through one stays v1.
  if (d.charters.size && !mustV3) return { v: 1, why: 'a fleet approval reaches a machine, and only a v1 share carries it' }
  const owner = trust.v3.owner
  let blocked: { code: string; why: string } | null = 'why' in owner ? owner : null
  if (!blocked && choice.canopyWeb && !trust.v3.server) {
    blocked = { code: 'server-unavailable', why: 'canopy-web has no RSA-4096 key to use it with yet' }
  }
  const machines: MachineV3[] = []
  const left: LeftOut[] = []
  for (const [t, r] of d.sealTo) {
    const rows = state.candidates.filter((c) => c.kind === 'device' && c.target === t)
    const row = rows.find((c) => !c.agent_id && c.mine) ?? rows[0]
    const own = d.computers.includes(t)
    let machine: MachineV3 | null = null
    let why = ''
    if (!rows.length || !rows.every((c) => c.reads_connections_v3 === true)) {
      why = rows.find((c) => c.reads_connections_v3 !== true && c.v3_why)?.v3_why ?? cliTooOld(state)
    } else if (own) {
      const k = trust.v3.computers.get(t)
      if (k === 'bad') why = 'its RSA key does not match its thumbprint'
      else if (k) {
        machine = { ecdh: t, v3Key: k.kid, own, target: { kind: 'device', target: t, publicJwk: r.publicJwk,
          rsa: { publicJwk: k.publicJwk, kid: k.kid }, kemAlgs: [RSA_OAEP_4096], readsV3: true } }
      } else if (row.kem_algs?.length && !row.kem_algs.includes(ECDH_ES)) {
        why = 'it has no RSA key, and the policy allows it nothing else'
      } else {
        machine = { ecdh: t, v3Key: t, own, target: { kind: 'device', target: t, publicJwk: r.publicJwk,
          kemAlgs: [ECDH_ES], readsV3: true } }
      }
    } else {
      const rsa = choice.agents.map((a) => trust.assessments.get(a)?.sealTo.find((s) => s.target === t)?.rsa)
        .find((x) => !!x)
      if (!rsa) why = 'no RSA key vouched for by anyone you trust'
      else {
        machine = { ecdh: t, v3Key: rsa.kid, own, target: { kind: 'device', target: t, publicJwk: r.publicJwk,
          rsa: { publicJwk: rsa.publicJwk, kid: rsa.kid }, kemAlgs: [RSA_OAEP_4096], readsV3: true } }
      }
    }
    if (machine) machines.push(machine)
    else left.push({ target: t, runner_name: row?.runner_name ?? '', agent_id: row?.agent_id ?? '', why })
  }
  if (blocked || left.length) {
    if (!mustV3) {
      return { v: 1, why: blocked ? blocked.why
        : `${left[0].runner_name || 'a machine you chose'} can’t take RSA-4096 yet: ${left[0].why}` }
    }
    if (blocked) {
      const refused = blocked.code === 'no-rsa' ? noRsa()
        : blocked.code === 'server-unavailable'
          ? new ShareRefused('server-unavailable', 'canopy-web cannot use this connection for you right now: nothing was sent.')
          : new ShareRefused(blocked.code, `This connection is shared as RSA-4096, and ${blocked.why}: nothing was sent.`)
      return { v: 3, refused, why: blocked.why }
    }
  }
  return { v: 3, plan: { machines, server: choice.canopyWeb ? trust.v3.server : null, leftOut: left } }
}

/** What a share with `choice` will be: v3 (RSA-4096) or v1 (classical, P-256), and why v1. */
export function shareFormat(state: ShareStateOut, choice: ShareChoice, trust: Trust): { v: 1 | 3; why?: string } {
  const format = planV3(state, choice, trust, decide(state, choice, trust), mustBeV3(state, null))
  if (format.v === 1) return { v: 1, why: format.why }
  return 'refused' in format ? { v: 3, why: `It can’t be shared now: ${format.why}.` } : { v: 3 }
}

/** A person whose key changed under a chosen agent: what a substituted key looks like. */
export function changedEndorser(trust: Trust, choice: ShareChoice): Endorser | undefined {
  for (const a of choice.agents) {
    const hit = trust.assessments.get(a)?.endorsers.find((e) => e.status === 'changed')
    if (hit) return hit
  }
  return undefined
}

/** People this browser has not decided about, vouching under a chosen agent for a machine
 *  nobody it trusts vouches for: what stands between the owner and that machine (R14). Each
 *  once. The owner accepts one by name and fingerprint; `vault/trust.ts` pins them. */
export function vouchersToDecide(trust: Trust, choice: ShareChoice): Endorser[] {
  const out = new Map<string, Endorser>()
  for (const a of choice.agents) {
    const verdict = trust.assessments.get(a)
    const trusted = new Set(verdict?.sealTo.map((r) => `${r.kind}:${r.target}`))
    for (const e of verdict?.endorsers ?? []) {
      if (e.status === 'new' && e.covers.some((c) => !trusted.has(c))) out.set(e.by, e)
    }
  }
  return [...out.values()]
}

/** The people, besides the owner, whose endorsements this browser trusts for the machines
 *  it is sealing to. Nobody else: the statement is what every machine will believe. */
function trustedEndorsers(choice: ShareChoice, trust: Trust, sealedTo: Set<string>): string[] {
  const out = new Set<string>()
  for (const a of choice.agents) {
    for (const e of trust.assessments.get(a)?.endorsers ?? []) {
      if (e.status !== 'pinned' && e.status !== 'accepted') continue
      if (e.jkt !== trust.owner.jkt && e.covers.some((c) => sealedTo.has(c.slice('device:'.length)))) out.add(e.jkt)
    }
  }
  return [...out].sort()
}

/** canopy-web as a recipient, when the owner ticked it. The key is canopy-web's claim, so its
 *  thumbprint is computed here and must be the one it reported; a statement never names it
 *  otherwise. Null when the owner did not tick the box. */
async function serverRecipient(state: ShareStateOut, choice: ShareChoice): Promise<Recipient | null> {
  if (!choice.canopyWeb) return null
  const sv = state.server
  if (!sv?.available || !sv.provider_calls || !sv.statements_enabled || !sv.public_jwk || !THUMBPRINT.test(sv.thumbprint)) {
    throw new ShareRefused('server-unavailable', 'canopy-web cannot use this connection for you right now: nothing was sent.')
  }
  const key = sv.public_jwk as Jwk
  if (!(await keyMatches(sv.thumbprint, key))) {
    throw new ShareRefused('server-key', 'The key canopy-web gave does not match its fingerprint: nothing was sent.')
  }
  return { kind: 'device', target: sv.thumbprint, publicJwk: key as PublicJwk }
}

// ---- the share ---------------------------------------------------------------------------

/** Everything `PUT /api/connections/{id}/share` needs, for `choice`, and the chosen machines
 *  it did not seal to. `trust` is the one the page showed (`trustFor`), so what is signed
 *  is never wider than what the owner saw. Needs the private scalar: only a key opened in
 *  this flow signs. */
export async function buildShare(state: ShareStateOut, me: Unlocked, choice: ShareChoice,
                                 trust: Trust): Promise<{ share: ShareIn; leftOut: LeftOut[] }> {
  if (!me.scalar) throw new ShareRefused('no-scalar', 'Unlock your vault key to share this connection.')
  const { owner, stored, refresh, access } = await readAll(state, me)
  if (trust.owner.jkt !== owner.jkt) throw new ShareRefused('bad-owner-key', 'This list of machines was read for another vault key.')
  const changed = changedEndorser(trust, choice)
  if (changed) {
    throw new ShareRefused('key-changed', `${changed.email || 'Someone'}’s vault key changed since this browser last `
      + 'trusted it. Confirm with them before sharing: nothing was sent.')
  }
  const decision = decide(state, choice, trust)
  const format = planV3(state, choice, trust, decision, mustBeV3(state, stored))
  if (format.v === 3) {
    if ('refused' in format) throw format.refused
    return buildShareV3(state, me, choice, trust, decision, format.plan, { owner, stored, refresh, access })
  }
  const { sealTo, computers, agentDevices, leftOut: dropped } = decision
  const server = await serverRecipient(state, choice)
  const recipients = [{ kind: 'member' as const, target: owner.userId, publicJwk: owner.publicJwk }, ...sealTo.values(),
                      ...(server && !sealTo.has(server.target) ? [server] : [])]
  if (recipients.length > MAX_LISTED) throw new ShareRefused('too-many', `A connection can reach at most ${MAX_LISTED} recipients.`)

  const version = (stored?.version ?? 0) + 1
  // The charters that reach a machine here, each one the owner's key signed (`trustFor`), by signature.
  const charters = [...decision.charters].flatMap((t) => trust.charters.get(t) ?? [])
    .filter((c, i, all) => all.findIndex((x) => x.sig === c.sig) === i)
    .sort((a, b) => (a.sig < b.sig ? -1 : a.sig > b.sig ? 1 : 0))
  const statement = checkedStatement({
    account_id: refresh.account_id,
    agents: [...new Set(choice.agents)].sort(),
    ...(server ? { canopy_web: server.target } : {}),
    ...(charters.length ? { charters } : {}),
    connection: state.id,
    endorsers: trustedEndorsers(choice, trust, agentDevices),
    my_computers: [...computers].sort(),
    v: 1,
    version,
  })
  const writer: Writer = { kind: 'member', target: owner.userId, privateKey: me.privateKey, publicJwk: owner.publicJwk }
  const seal = async (plain: Json, name: Name, expect: string) => {
    const value = await sealValue(JSON.stringify({ ...plain, statement_floor: version }), state.binding, name, KV, recipients)
    return { value, sig: await writerSig(state.binding, name, expect, value, writer, recipients) }
  }
  const sealed = await seal(refresh, 'refresh', state.sealed_digest)
  const share: ShareIn = {
    statement: statement as unknown as ShareIn['statement'],
    sig: await signStatement(statement, me.scalar, owner.publicJwk),
    by_jkt: owner.jkt,
    sealed: sealed.value,
    sealed_sig: sealed.sig,
    expect: state.sealed_digest,
  }
  const left = [...dropped.values()]
  if (!access) return { share, leftOut: left }
  const again = await seal(access, 'access', await valueDigest(state.access_sealed))
  return { share: { ...share, access_sealed: again.value, access_sig: again.sig }, leftOut: left }
}

const entryName = (t: WriteTarget, rsa: boolean) =>
  `${t.kind}:${t.kind === 'device' && rsa ? t.rsa!.kid : t.target}:${rsa ? RSA_OAEP_4096 : ECDH_ES}`

/** `buildShare` as connections v3 (reference §2-§4): a v3 statement signed rsa-pss-4096 by the
 *  owner's RSA key, `zks3` envelopes to the owner's RSA key, each machine by `plan` and canopy-web's
 *  RSA recipient key, and the owner's v3 writer signature over every entry as written. */
async function buildShareV3(state: ShareStateOut, me: Unlocked, choice: ShareChoice, trust: Trust, d: Decision,
                            plan: PlanV3, opened: Opened): Promise<{ share: ShareIn; leftOut: LeftOut[] }> {
  const { owner, stored, refresh, access } = opened
  const ownerRsa = trust.v3.owner
  if (!me.rsa) throw noRsa()
  if ('why' in ownerRsa || ownerRsa.kid !== me.rsa.kid) {
    throw new ShareRefused('bad-owner-rsa', 'This list of machines was read for another RSA key.')
  }
  const server = plan.server
  const targets: WriteTarget[] = [
    { kind: 'member', target: owner.userId, publicJwk: owner.publicJwk,
      rsa: { publicJwk: me.rsa.publicJwk, kid: me.rsa.kid, binding: ownerRsa.binding }, kemAlgs: [RSA_OAEP_4096] },
    ...plan.machines.map((m) => m.target),
    // canopy-web's entry is named by and sealed to its RSA recipient key; it has no P-256 key here.
    ...(server ? [{ kind: 'device' as const, target: server.kid, publicJwk: {},
                    rsa: { publicJwk: server.publicJwk, kid: server.kid }, kemAlgs: [RSA_OAEP_4096], readsV3: true }] : []),
  ]
  const want = targets.map((t) => entryName(t, !!t.rsa)).sort()
  if (new Set(want.map((w) => w.split(':').slice(0, 2).join(':'))).size !== want.length) {
    throw new ShareRefused('bad-envelope', 'Two recipients of this share name the same key: nothing was sent.')
  }
  if (targets.length > MAX_LISTED) throw new ShareRefused('too-many', `A connection can reach at most ${MAX_LISTED} recipients.`)

  // The people the statement trusts to vouch: v1's, over the agents' machines sealed to, and
  // whoever this browser trusts that vouched (endorsement v3) for the RSA key one is sealed to by.
  const sealed = new Set(plan.machines.map((m) => m.ecdh))
  const agentSealed = new Set([...d.agentDevices].filter((t) => sealed.has(t)))
  const agentKeys = new Set(plan.machines.filter((m) => agentSealed.has(m.ecdh)).map((m) => m.v3Key))
  const endorsers = new Set(trustedEndorsers(choice, trust, agentSealed))
  for (const v of trust.v3.vouches) {
    if (choice.agents.includes(v.agentId) && agentKeys.has(v.target) && v.jkt !== owner.jkt) endorsers.add(v.jkt)
  }

  const version = (stored?.version ?? 0) + 1
  const statement = checkedStatementV3({
    account_id: refresh.account_id,
    agents: [...new Set(choice.agents)].sort(),
    by_kid: me.rsa.kid,
    ...(server ? { canopy_web: server.kid, canopy_web_signer: server.signerKid } : {}),
    connection: state.id,
    endorsers: [...endorsers].sort(),
    my_computers: [...new Set(plan.machines.filter((m) => m.own).map((m) => m.v3Key))].sort(),
    sig_alg: 'rsa-pss-4096',
    v: 3,
    version,
  })
  const writer = await ownerWriter(owner.userId, me.rsa)
  const seal = async (plain: Json, name: Name, expect: string) => {
    const value = await sealTo(JSON.stringify({ ...plain, statement_floor: version }), state.binding, name, KV, targets)
    // Never a mixed share: a v3 statement goes only with zks3 envelopes made exactly as planned.
    const got = isV3Value(value) ? sealedEntriesV3(value).map((e) => `${e.kind}:${e.target}:${e.alg}`).sort() : []
    if (got.join() !== want.join()) {
      throw new ShareRefused('not-v3', 'This share could not be sealed with RSA-4096 for everyone it reaches: nothing was sent.')
    }
    return { value, sig: await writerSigV3(state.binding, name, expect, value, writer) }
  }
  const refreshSealed = await seal(refresh, 'refresh', state.sealed_digest)
  const share: ShareIn = {
    statement: statement as unknown as ShareIn['statement'],
    sig: await signStatementV3(statement, me.rsa),
    by_jkt: owner.jkt,
    sealed: refreshSealed.value,
    sealed_sig: refreshSealed.sig as unknown as ShareIn['sealed_sig'],
    expect: state.sealed_digest,
  }
  const left = [...d.leftOut.values(), ...plan.leftOut]
  if (!access) return { share, leftOut: left }
  const again = await seal(access, 'access', await valueDigest(state.access_sealed))
  return { share: { ...share, access_sealed: again.value, access_sig: again.sig as unknown as ShareIn['access_sig'] },
           leftOut: left }
}
