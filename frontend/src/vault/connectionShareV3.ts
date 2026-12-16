/**
 * Connections v3 in the owner's browser: the RSA-4096 grant statement, `zks3` envelopes and the
 * writer signatures that replace v1's writer MACs. `connectionShare.ts` dispatches here when the
 * stored statement or envelope is v3, and when a share can be (or must be) written as v3.
 *
 * The NORMATIVE definition of every byte is `docs/vault/connections-v3/connections_v3_reference.py`
 * (vectors beside it), checked by `connectionShareV3.test.ts`; design:
 * docs/architecture/vault-crypto.md § Connections v3. What is not here is v1's: the plaintexts, the
 * binding, the floor, who may vouch (now by endorsement v3).
 *
 * Nothing here is new crypto: RSA-OAEP / RSA-PSS go through `registry.ts`, the per-entry seal
 * through `writers.sealTo`, the person's RSA key through `keysetV3.ts`.
 */
import type { ShareStateOut } from '@/api/connections'
import {
  ACCOUNT_ID,
  DECIMAL_ID,
  DIGEST,
  MAX_LISTED,
  THUMBPRINT,
  UUID,
  badStatement,
  pythonJson,
  ShareRefused,
  sortedUnique,
} from './connectionShare'
import { rsaSigningKey, verifyRsaBinding, type RsaKey } from './keysetV3'
import {
  ES256,
  KEMS,
  RSA_PSS_4096,
  SEALED_V3_PREFIX,
  checkRsaJwk,
  isRsaJwk,
  kid,
  signRsaPss,
  verify,
  verifyEndorsement,
  type AnyJwk,
  type RsaJwk,
} from './registry'
import { bytesToHex, importPublic, jkt, sha256, unb64u } from './zk'

type Json = Record<string, unknown>
type Jwk = { x?: string; y?: string }

const enc = new TextEncoder()
const dec = new TextDecoder()

export const STATEMENT_PREFIX_V3 = 'canopy-connections/v3/grant|'
export const ENVELOPE_PREFIX_V3 = 'canopy-connections/v3/envelope|'

const STATEMENT_KEYS_V3 = ['account_id', 'agents', 'by_kid', 'connection', 'endorsers', 'my_computers', 'sig_alg',
  'v', 'version']
/** canopy-web's recipient and signing keys: both or neither, each a thumbprint, never "" or null. */
const STATEMENT_KEYS_V3_WITH_SERVER = [...STATEMENT_KEYS_V3, 'canopy_web', 'canopy_web_signer'].sort()

export interface StatementV3 {
  account_id: string
  agents: string[]
  by_kid: string
  /** canopy-web's RSA recipient key's kid; present only with `canopy_web_signer`. */
  canopy_web?: string
  /** canopy-web's RSA signing key's kid; present only with `canopy_web`. */
  canopy_web_signer?: string
  connection: string
  endorsers: string[]
  /** The owner's own machines by their v3 key: an RSA kid, or an ECDH thumbprint while it has none. */
  my_computers: string[]
  sig_alg: typeof RSA_PSS_4096
  v: 3
  version: number
}

// ---- the grant statement (reference §3) -------------------------------------------------

/** `st` as a well-formed v3 statement, or ShareRefused('bad-statement'). Its signature is
 *  `verifyStatementV3`'s, and which connection it is about the caller's. */
export function checkedStatementV3(st: unknown): StatementV3 {
  const s = st as Json
  const keys = s && typeof s === 'object' ? Object.keys(s).sort().join() : ''
  const withServer = keys === STATEMENT_KEYS_V3_WITH_SERVER.join()
  if (keys !== STATEMENT_KEYS_V3.join() && !withServer) throw badStatement('does not have exactly its fields')
  if (s.v !== 3) throw badStatement('is not v3')
  if (s.sig_alg !== RSA_PSS_4096) throw badStatement(`is not signed ${RSA_PSS_4096}`)
  if (typeof s.by_kid !== 'string' || !THUMBPRINT.test(s.by_kid)) throw badStatement('names its signer badly')
  if (withServer && !(typeof s.canopy_web === 'string' && THUMBPRINT.test(s.canopy_web)
                      && typeof s.canopy_web_signer === 'string' && THUMBPRINT.test(s.canopy_web_signer))) {
    throw badStatement('names a malformed canopy-web key')
  }
  if (!Number.isSafeInteger(s.version) || (s.version as number) < 1) throw badStatement('has no valid version')
  if (typeof s.account_id !== 'string' || !ACCOUNT_ID.test(s.account_id)) throw badStatement('names a malformed account')
  if (typeof s.connection !== 'string' || !UUID.test(s.connection)) throw badStatement('names a malformed connection')
  return {
    account_id: s.account_id,
    agents: sortedUnique(s.agents, DECIMAL_ID, 'agents'),
    by_kid: s.by_kid,
    ...(withServer ? { canopy_web: s.canopy_web as string, canopy_web_signer: s.canopy_web_signer as string } : {}),
    connection: s.connection,
    endorsers: sortedUnique(s.endorsers, THUMBPRINT, 'endorsers'),
    my_computers: sortedUnique(s.my_computers, THUMBPRINT, 'computers'),
    sig_alg: RSA_PSS_4096,
    v: 3,
    version: s.version as number,
  }
}

/** `"canopy-connections/v3/grant|" + json.dumps(st, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`. */
export function statementMessageV3(st: StatementV3): string {
  return STATEMENT_PREFIX_V3 + pythonJson(checkedStatementV3(st))
}

export async function signStatementV3(st: StatementV3, rsa: RsaKey): Promise<string> {
  if (st.by_kid !== rsa.kid) throw badStatement('names another key as its signer')
  return signRsaPss(await rsaSigningKey(rsa), statementMessageV3(st))
}

/** Is `sig` the owner's over `st`, by `ownerRsa` (the key the READER holds for the owner, never
 *  one the statement names)? Never throws. */
export async function verifyStatementV3(st: unknown, sig: string, ownerRsa: RsaJwk): Promise<boolean> {
  try {
    const checked = checkedStatementV3(st)
    if (checked.by_kid !== (await kid(ownerRsa))) return false
    return await verify(RSA_PSS_4096, ownerRsa, sig, statementMessageV3(checked))
  } catch {
    return false
  }
}

// ---- zks3 envelopes (reference §2) -------------------------------------------------------

export interface SealedEntryV3 { kind: 'device' | 'member'; target: string; alg: string; [field: string]: unknown }

const badEnvelope = () => new ShareRefused('bad-envelope', 'This connection’s envelope is malformed.')

export const isV3Value = (stored: unknown): stored is string =>
  typeof stored === 'string' && stored.startsWith(SEALED_V3_PREFIX)

/** The entries of a `zks3` value, each exactly `{kind, target, alg, <its alg's fields>, n, ct}`, once each. */
export function sealedEntriesV3(stored: string): SealedEntryV3[] {
  if (!isV3Value(stored)) throw badEnvelope()
  let body: { v?: unknown; kv?: unknown; r?: unknown }
  try {
    body = JSON.parse(dec.decode(unb64u(stored.slice(SEALED_V3_PREFIX.length))))
  } catch {
    throw badEnvelope()
  }
  if (!body || typeof body !== 'object' || Object.keys(body).sort().join() !== 'kv,r,v' || body.v !== 3
      || body.kv !== 0 || !Array.isArray(body.r) || body.r.length < 1 || body.r.length > MAX_LISTED) throw badEnvelope()
  const seen = new Set<string>()
  for (const e of body.r as Json[]) {
    if (!e || typeof e !== 'object' || (e.kind !== 'device' && e.kind !== 'member') || typeof e.target !== 'string'
        || typeof e.alg !== 'string' || !Object.prototype.hasOwnProperty.call(KEMS, e.alg)) throw badEnvelope()
    const want = ['alg', 'ct', 'kind', 'n', 'target', ...KEMS[e.alg as keyof typeof KEMS].fields].sort().join()
    if (Object.keys(e).sort().join() !== want) throw badEnvelope()
    seen.add(`${e.kind}:${e.target}`)
  }
  if (seen.size !== body.r.length) throw badEnvelope()
  return body.r as SealedEntryV3[]
}

// ---- writer signatures (reference §4) ----------------------------------------------------

export interface SignedEntry { kind: string; target: string; digest: string }
export interface ByV3 { kind: string; target: string; public_jwk: AnyJwk }
export interface WriterSigV3 { v: 3; by: ByV3; sig_alg: string; expect: string; entries: SignedEntry[]; sig: string }

/** v1's entry digest: sha256 hex of `json.dumps(entry, sort_keys=True, separators=(",", ":"))`. */
export async function entryDigestV3(entry: SealedEntryV3): Promise<string> {
  return bytesToHex(await sha256(enc.encode(pythonJson(entry))))
}

const byKindTarget = (a: { kind: string; target: string }, b: { kind: string; target: string }) =>
  a.kind < b.kind ? -1 : a.kind > b.kind ? 1 : a.target < b.target ? -1 : a.target > b.target ? 1 : 0

/** `[{kind, target, digest}]` of every entry of `stored`, sorted by (kind, target): what a writer signs. */
export async function signedEntriesV3(stored: string): Promise<SignedEntry[]> {
  const out = []
  for (const e of sealedEntriesV3(stored)) out.push({ kind: e.kind, target: e.target, digest: await entryDigestV3(e) })
  return out.sort(byKindTarget)
}

export function envelopeMsgV3(binding: string, name: string, by: ByV3, sigAlg: string, expect: string,
                              entries: SignedEntry[]): string {
  return ENVELOPE_PREFIX_V3 + pythonJson({ binding, by, entries, expect, name, sig_alg: sigAlg, v: 3 })
}

/** Who writes: the owner by their RSA key (production), or a machine's RSA key in a test. */
export interface WriterV3 { kind: 'device' | 'member'; target: string; publicJwk: RsaJwk; signingKey: CryptoKey }

/** The sig stored beside a `zks3` envelope, signed rsa-pss-4096 by `writer`. */
export async function writerSigV3(binding: string, name: string, expect: string, stored: string,
                                  writer: WriterV3): Promise<WriterSigV3> {
  const by: ByV3 = { kind: writer.kind, target: writer.target, public_jwk: checkRsaJwk(writer.publicJwk) }
  const entries = await signedEntriesV3(stored)
  const sig = await signRsaPss(writer.signingKey, envelopeMsgV3(binding, name, by, RSA_PSS_4096, expect, entries))
  return { v: 3, by, sig_alg: RSA_PSS_4096, expect, entries, sig }
}

export const ownerWriter = async (userId: string, rsa: RsaKey): Promise<WriterV3> =>
  ({ kind: 'member', target: userId, publicJwk: rsa.publicJwk, signingKey: await rsaSigningKey(rsa) })

const badSig = (detail: string) => new ShareRefused('bad-sig', `The writer’s signature ${detail}.`)

/** `sig`'s shape: exactly a v3 writer sig whose `by.public_jwk` is a key its `sig_alg` makes. */
export async function checkedSigV3(sig: unknown): Promise<WriterSigV3> {
  const s = sig as Json
  if (!s || typeof s !== 'object' || Object.keys(s).sort().join() !== 'by,entries,expect,sig,sig_alg,v' || s.v !== 3) {
    throw badSig('is malformed')
  }
  const by = s.by as Json
  if (!by || typeof by !== 'object' || Object.keys(by).sort().join() !== 'kind,public_jwk,target'
      || (by.kind !== 'device' && by.kind !== 'member') || typeof by.target !== 'string') throw badSig('names its writer badly')
  const jwk = by.public_jwk as Json
  if (s.sig_alg === RSA_PSS_4096) {
    if (!jwk || typeof jwk !== 'object' || Object.keys(jwk).sort().join() !== 'e,kty,n') throw badSig('does not carry exactly an RSA public key')
    try {
      checkRsaJwk(jwk as unknown as RsaJwk)
    } catch {
      throw badSig('carries an RSA key this registry does not take')
    }
  } else if (s.sig_alg === ES256) {
    if (!jwk || typeof jwk !== 'object' || Object.keys(jwk).sort().join() !== 'crv,kty,x,y' || jwk.kty !== 'EC'
        || jwk.crv !== 'P-256') throw badSig('does not carry exactly a P-256 public key')
    try {
      await importPublic(jwk as Jwk)
    } catch {
      throw badSig('carries a key that is not on P-256')
    }
  } else {
    throw badSig('names an algorithm this browser does not verify')
  }
  if (typeof s.expect !== 'string' || !(s.expect === '' || DIGEST.test(s.expect))) throw badSig('names a malformed digest')
  if (typeof s.sig !== 'string') throw badSig('has no signature')
  const entries = s.entries
  if (!Array.isArray(entries) || entries.length > MAX_LISTED) throw badSig('has no entry list')
  for (const e of entries as Json[]) {
    if (!e || typeof e !== 'object' || Object.keys(e).sort().join() !== 'digest,kind,target'
        || typeof e.kind !== 'string' || typeof e.target !== 'string' || typeof e.digest !== 'string'
        || !DIGEST.test(e.digest)) throw badSig('has a malformed entry')
  }
  const list = entries as SignedEntry[]
  for (let i = 1; i < list.length; i++) {
    if (byKindTarget(list[i - 1], list[i]) >= 0) throw badSig('must list its entries sorted, once each')
  }
  return s as unknown as WriterSigV3
}

/** The reader `(kind, target)`'s check (reference `verify_writer_sig`): its own entry of
 *  `stored` is listed with its digest and the signature verifies under `by.public_jwk`. Who
 *  that key may be is the caller's. Never throws. */
export async function writerSigVerifies(binding: string, name: string, stored: string, sig: WriterSigV3,
                                        kind: string, target: string): Promise<boolean> {
  try {
    const mine = sealedEntriesV3(stored).find((e) => e.kind === kind && e.target === target)
    if (!mine) return false
    const digest = await entryDigestV3(mine)
    if (!sig.entries.some((e) => e.kind === kind && e.target === target && e.digest === digest)) return false
    return await verify(sig.sig_alg, sig.by.public_jwk, sig.sig,
      envelopeMsgV3(binding, name, sig.by, sig.sig_alg, sig.expect, sig.entries))
  } catch {
    return false
  }
}

/** The reference's `verify_writer_sig`, with the writer's trusted kid: for the vectors. */
export async function verifyWriterSigV3(binding: string, name: string, stored: string, sig: unknown, kind: string,
                                        target: string, trustedWriterKid: string): Promise<boolean> {
  try {
    const checked = await checkedSigV3(sig)
    if ((await kid(checked.by.public_jwk)) !== trustedWriterKid) return false
    return await writerSigVerifies(binding, name, stored, checked, kind, target)
  } catch {
    return false
  }
}

// ---- who may vouch (reference §3) --------------------------------------------------------

type Endorsement = NonNullable<ShareStateOut['endorsements']>[number]

/** The thumbprint of the P-256 person key that stands behind a valid endorsement v3 of a
 *  machine's exact key, for `agentId`, or null. es256: the signing key itself; rsa-pss-4096: the
 *  endorser's RSA key, followed to their P-256 key through its binding. Never throws. */
export async function v3EndorserJkt(e: Endorsement, agentId: string): Promise<string | null> {
  try {
    if (e.v !== 3 || e.kind !== 'device' || e.target !== e.key_jkt || !e.key_alg || !e.by_public_jwk) return null
    if (!Object.prototype.hasOwnProperty.call(KEMS, e.key_alg)) return null
    const asV3 = { ...e, key_kid: e.key_jkt, by_kid: e.by_jkt } as unknown as Record<string, unknown>
    if (e.sig_alg === RSA_PSS_4096) {
      const ec = e.by_ec_public_jwk as Jwk | null | undefined
      if (!ec || !(await verifyRsaBinding(e.by, ec, e.by_public_jwk, e.by_rsa_binding))) return null
      if (!(await verifyEndorsement(asV3, agentId, e.by_public_jwk as unknown as RsaJwk))) return null
      return await jkt(ec)
    }
    if (e.sig_alg !== ES256 || isRsaJwk(e.by_public_jwk)) return null
    if (!(await verifyEndorsement(asV3, agentId, e.by_public_jwk as Jwk))) return null
    return await jkt(e.by_public_jwk as Jwk)
  } catch {
    return null
  }
}

/** May the machine named `target` (its key's kid) write, under the owner's v3 statement `st`: one
 *  of `my_computers`, or vouched for by an endorsement v3 of that exact key, for an agent `st`
 *  lists, by the owner or a person `st` names. The statement says who may vouch here, not this
 *  browser's pins: the check every machine makes. */
export async function machineAllowedV3(target: string, state: ShareStateOut, st: StatementV3,
                                       ownerJkt: string): Promise<boolean> {
  if (st.my_computers.includes(target)) return true
  const vouchers = new Set([ownerJkt, ...st.endorsers])
  for (const e of state.endorsements ?? []) {
    if (e.target !== target || !st.agents.includes(String(e.agent_id))) continue
    const by = await v3EndorserJkt(e, String(e.agent_id))
    if (by && vouchers.has(by)) return true
  }
  return false
}
