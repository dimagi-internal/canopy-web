// Connections v3 in the owner's browser, against the NORMATIVE vectors
// (docs/vault/connections-v3/connections_v3_vectors.json, checked from the verify / decrypt side:
// RSA-OAEP and RSA-PSS are randomized) and through `buildShare`'s choice of v1 or v3.
// `connections_v3_browser_share.json` is what this code writes for a first share, checked in so
// tests/test_connections_browser_share_v3.py can put it through the real route. Regenerate it with:
//   cd frontend && VITE_WRITE_SHARE_FIXTURE=1 npx vitest run src/vault/connectionShareV3.test.ts
// Every RSA key here is one of the vectors': nothing generates an RSA-4096 key.
import { beforeAll, describe, expect, it } from 'vitest'
import type { ShareStateOut } from '@/api/connections'
import raw from '../../../docs/vault/connections-v3/connections_v3_vectors.json?raw'
import shareFixture from '../../../docs/vault/connections-v3/connections_v3_browser_share.json?raw'
import { buildShare, openForOwner, shareFormat, signedComputers, trustFor, ShareRefused, type ShareChoice } from './connectionShare'
import {
  checkedStatementV3,
  envelopeMsgV3,
  sealedEntriesV3,
  signedEntriesV3,
  statementMessageV3,
  verifyStatementV3,
  verifyWriterSigV3,
  writerSigV3,
  type StatementV3,
  type WriterSigV3,
} from './connectionShareV3'
import { bindRsaKey, rsaKeyFromPkcs8, type RsaKey } from './keysetV3'
import { endorseMsgV3, importRsaOaepPrivate, importRsaPssPrivate, openSealedValue, type OpenKey, type RsaJwk } from './registry'
import type { Unlocked } from './userKey'
import { sealTo } from './writers'
import {
  endorse,
  hexToBytes,
  importPrivateScalar,
  jkt,
  publicJwkOfScalar,
  sealValue,
  signWithScalar,
  unb64u,
  valueDigest,
  type Bytes,
  type PublicJwk,
} from './zk'

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const V = JSON.parse(raw) as Record<string, any>
const K = V.keys
const E = V.envelope
const CONNECTION = V.statement.statement.connection as string
const ACCOUNT = V.statement.statement.account_id as string
const BINDING = E.binding as string
const OWNER = '7'
const EVA = '12'
const RSA = 'rsa-oaep-4096'
const ECDH = 'ecdh-es'
const MIN_CLI = '0.42.0'
const REFRESH_TOKEN = '5Aep861-browser-v3-refresh-token'
const ACCESS_TOKEN = '00D-browser-v3-access-token'

interface Who { scalar: Bytes; pub: PublicJwk; jkt: string; priv: CryptoKey }

async function who(hex: string): Promise<Who> {
  const scalar = hexToBytes(hex.repeat(32))
  const pub = await publicJwkOfScalar(scalar)
  return { scalar, pub, jkt: await jkt(pub), priv: await importPrivateScalar(scalar, pub) }
}

const pkcs8 = (name: string) => unb64u(K[name].pkcs8_b64u)
const rsaOpener = async (name: string): Promise<OpenKey> =>
  ({ kty: 'RSA', privateKey: await importRsaOaepPrivate(pkcs8(name)), publicJwk: K[name].public_jwk })

let owner: Who, box: Who, computer: Who, ownerRsa: RsaKey, machineRsa: RsaKey
let binding: Record<string, unknown>, me: Unlocked, meNoRsa: Unlocked

beforeAll(async () => {
  owner = await who(K.owner_ec.priv_scalar_hex.slice(0, 2))
  ;[box, computer] = await Promise.all(['8b', 'f3'].map(who))
  ownerRsa = await rsaKeyFromPkcs8(pkcs8('owner'))
  machineRsa = await rsaKeyFromPkcs8(pkcs8('machine'))
  binding = await bindRsaKey(owner.scalar, owner.pub, OWNER, ownerRsa.kid) as unknown as Record<string, unknown>
  meNoRsa = { userId: OWNER, privateKey: owner.priv, publicJwk: owner.pub, scalar: owner.scalar }
  me = { ...meNoRsa, rsa: ownerRsa }
})

function refreshPlain(over: Record<string, unknown> = {}) {
  return { v: 1, provider: 'salesforce', refresh_token: REFRESH_TOKEN, client_id: '3MVG9-test-client-id',
           login_host: 'login.salesforce.com', instance_url: 'https://acme.my.salesforce.com', account_id: ACCOUNT,
           owner_key: owner.jkt, issued_at: 1793500000, scopes: 'api refresh_token id', statement_floor: 0, ...over }
}

function accessPlain(over: Record<string, unknown> = {}) {
  return { v: 1, access_token: ACCESS_TOKEN, expires_at: 1793501800, instance_url: 'https://acme.my.salesforce.com',
           account_id: ACCOUNT, scope: 'api', owner_key: owner.jkt, statement_floor: 0, ...over }
}

const member = () => ({ kind: 'member', target: OWNER, public_jwk: { ...owner.pub }, agent_id: '', runner_name: '', mine: true,
                        rsa_kid: '', rsa_public_jwk: null, kem_algs: [RSA, ECDH], reads_connections_v3: true })

/** The agent eva's machine: its P-256 key `box`, and (unless `rsa` is false) the vectors' machine RSA key. */
const evaBox = (over: Record<string, unknown> = {}, rsa = true) => ({
  kind: 'device', target: box.jkt, public_jwk: { ...box.pub }, agent_id: EVA, runner_name: 'eva-cloud', mine: false,
  rsa_kid: rsa ? K.machine.kid : '', rsa_public_jwk: rsa ? K.machine.public_jwk : null, kem_algs: [RSA, ECDH],
  reads_connections_v3: true, ...over })

/** One of the owner's computers: with the vectors' machine RSA key when `rsa`. */
const myComputer = (rsa: boolean, over: Record<string, unknown> = {}) => ({
  kind: 'device', target: computer.jkt, public_jwk: { ...computer.pub }, agent_id: '', runner_name: 'jj-computer', mine: true,
  rsa_kid: rsa ? K.machine.kid : '', rsa_public_jwk: rsa ? K.machine.public_jwk : null, kem_algs: [RSA, ECDH],
  reads_connections_v3: true, ...over })

/** The owner's endorsement of eva's machine's P-256 key (v1) and of its RSA key (v3, es256). */
async function vouchesForEva() {
  const v1 = await endorse(owner.scalar, owner.pub, EVA, 'device', box.jkt, box.pub)
  const sig = await signWithScalar(owner.scalar, owner.pub, endorseMsgV3(EVA, 'device', K.machine.kid, RSA, K.machine.kid, 'es256'))
  return [
    { ...v1, by: OWNER, by_email: 'jj@x', by_public_jwk: { ...owner.pub }, agent_id: EVA },
    { v: 3, kind: 'device', target: K.machine.kid, key_jkt: K.machine.kid, key_alg: RSA, sig_alg: 'es256', by: OWNER,
      by_email: 'jj@x', by_jkt: owner.jkt, by_public_jwk: { ...owner.pub }, sig, agent_id: EVA },
  ]
}

const serverRsa = () => ({ kid: K.canopy_web.kid, public_jwk: K.canopy_web.public_jwk, signer_kid: K.canopy_web_signer.kid,
                           signer_public_jwk: K.canopy_web_signer.public_jwk })
const serverOf = (over: Record<string, unknown> = {}) => ({
  available: false, thumbprint: '', public_jwk: null, on: false, statements_enabled: true, provider_calls: true,
  reachable: false, rsa: serverRsa(), ...over })

/** What canopy-web answers right after connect: canopy-web's first seal to the owner's P-256 key. */
async function unshared(over: Record<string, unknown> = {}): Promise<ShareStateOut> {
  const sealed = await sealValue(JSON.stringify(refreshPlain()), BINDING, 'refresh', 0,
    [{ kind: 'member', target: OWNER, publicJwk: owner.pub }])
  return {
    id: CONNECTION, binding: BINDING, provider: 'salesforce', account_id: ACCOUNT, account_label: 'jj@acme.test',
    state: 'unshared', sealed, sealed_sig: null, sealed_digest: await valueDigest(sealed),
    access_sealed: '', access_sig: null, statement: null, statement_sig: '', endorsers: [], owner_agent: null,
    owner: { user_id: OWNER, public_jwk: { ...owner.pub } },
    candidates: [member(), evaBox()],
    endorsements: await vouchesForEva(),
    agents: [{ id: EVA, slug: 'eva', name: 'Eva' }],
    server: serverOf(),
    expires_at: null, owner_turns_only: false,
    owner_rsa: { kid: ownerRsa.kid, public_jwk: K.owner.public_jwk, binding },
    statement_v: 0, connections_v3_min_cli: MIN_CLI,
    ...over,
  } as unknown as ShareStateOut
}

/** The row as the share route leaves it after `share`. */
async function applied(state: ShareStateOut, share: Awaited<ReturnType<typeof buildShare>>['share']): Promise<ShareStateOut> {
  const st = share.statement as unknown as { v: number; endorsers: string[] }
  return { ...state, state: 'active', statement: share.statement, statement_sig: share.sig, sealed: share.sealed,
           sealed_sig: share.sealed_sig, sealed_digest: await valueDigest(share.sealed),
           ...(share.access_sealed ? { access_sealed: share.access_sealed, access_sig: share.access_sig } : {}),
           endorsers: st.endorsers, statement_v: st.v } as unknown as ShareStateOut
}

async function shareOf(state: ShareStateOut, choice: ShareChoice, key: Unlocked = me) {
  return buildShare(state, key, choice, await trustFor(state, key, { pins: {} }))
}

const entriesOf = (stored: string) => sealedEntriesV3(stored).map((e) => `${e.kind}:${e.target}:${e.alg}`).sort()

function refused(p: Promise<unknown>, code: string) {
  return expect(p).rejects.toSatisfy((e: unknown) => e instanceof ShareRefused && e.code === code, `refused with ${code}`)
}

const machineWriter = async (name: string, target: string) =>
  ({ kind: 'device' as const, target, publicJwk: K[name].public_jwk as RsaJwk, signingKey: await importRsaPssPrivate(pkcs8(name)) })

// ---- (a) the vectors ---------------------------------------------------------------------

describe('the v3 grant statement against the vectors', () => {
  it('reproduces both messages byte for byte, and both signatures verify by the owner’s RSA key', async () => {
    for (const s of [V.statement, V.statement_canopy_web]) {
      expect(statementMessageV3(s.statement)).toBe(s.msg)
      expect(await verifyStatementV3(s.statement, s.sig, K.owner.public_jwk)).toBe(true)
    }
  })

  it('refuses once a signed field changes, or by another key', async () => {
    const st = V.statement.statement as StatementV3
    const sig = V.statement.sig as string
    for (const bad of [{ ...st, agents: ['12'] }, { ...st, version: 5 }, { ...st, my_computers: [] }, { ...st, connection: 'x' },
                       { ...st, endorsers: [] }, { ...st, v: 1 }, { ...st, sig_alg: 'es256' }, { ...st, by_kid: K.machine.kid }]) {
      expect(await verifyStatementV3(bad, sig, K.owner.public_jwk)).toBe(false)
    }
    expect(await verifyStatementV3(st, sig, K.machine.public_jwk)).toBe(false)
    expect(await verifyStatementV3(V.statement_canopy_web.statement, sig, K.owner.public_jwk)).toBe(false)
  })

  it('refuses every malformed canopy-web naming the vectors list', async () => {
    for (const [what, bad] of Object.entries(V.statement_canopy_web.must_fail as Record<string, unknown>)) {
      expect(() => checkedStatementV3(bad), what).toThrow(ShareRefused)
      expect(await verifyStatementV3(bad, V.statement_canopy_web.sig, K.owner.public_jwk), what).toBe(false)
    }
  })
})

describe('v3 envelopes and writer signatures against the vectors', () => {
  const writers = [['device_writer', 'machine'], ['member_writer', 'owner'], ['canopy_web_writer', 'canopy_web_signer']]

  it('reproduces each entry digest', async () => {
    const want = (E.entries as { kind: string; target: string; digest: string }[])
      .map(({ kind, target, digest }) => ({ kind, target, digest }))
      .sort((a, b) => (a.kind + a.target < b.kind + b.target ? -1 : 1))
    expect(await signedEntriesV3(E.sealed)).toEqual(want)
    for (const [w] of writers) expect(E[w].sig.entries).toEqual(want)
  })

  it('reproduces the device writer’s message', () => {
    const s = E.device_writer.sig as WriterSigV3
    expect(envelopeMsgV3(BINDING, 'refresh', s.by, s.sig_alg, s.expect, s.entries)).toBe(E.device_writer.msg)
  })

  it('accepts each writer for every entry, and refuses once a signed field changes', async () => {
    for (const [w, signer] of writers) {
      const sig = E[w].sig as WriterSigV3
      const trusted = K[signer].kid as string
      for (const e of E.entries) {
        expect(await verifyWriterSigV3(BINDING, 'refresh', E.sealed, sig, e.kind, e.target, trusted), `${w} ${e.target}`).toBe(true)
      }
      const first = sig.entries[0]
      const bad: [string, string, unknown, string, string, string][] = [
        [BINDING, 'access', sig, 'member', OWNER, trusted],
        ['connection:00000000-0000-4000-8000-000000000000', 'refresh', sig, 'member', OWNER, trusted],
        [BINDING, 'refresh', { ...sig, expect: '' }, 'member', OWNER, trusted],
        [BINDING, 'refresh', { ...sig, entries: sig.entries.slice(1) }, first.kind, first.target, trusted],
        [BINDING, 'refresh', { ...sig, by: { ...sig.by, target: 'x' } }, 'member', OWNER, trusted],
        [BINDING, 'refresh', { ...sig, sig_alg: 'es256' }, 'member', OWNER, trusted],
        [BINDING, 'refresh', sig, 'member', OWNER, signer === 'owner' ? K.machine.kid : K.owner.kid],
      ]
      for (const [b, n, s, kind, target, t] of bad) {
        expect(await verifyWriterSigV3(b, n, E.sealed, s, kind, target, t)).toBe(false)
      }
    }
  })

  it('still verifies for the recipients kept by keep_only', async () => {
    const kept = E.kept_for_canopy_web_and_owner as string
    expect(await verifyWriterSigV3(BINDING, 'refresh', kept, E.device_writer.sig, 'device', K.canopy_web.kid, K.machine.kid)).toBe(true)
    expect(await verifyWriterSigV3(BINDING, 'refresh', kept, E.member_writer.sig, 'member', OWNER, K.owner.kid)).toBe(true)
  })

  it('opens the owner’s member entry with the owner’s RSA key, and canopy-web’s with its recipient key', async () => {
    expect(await openSealedValue(E.sealed, BINDING, 'refresh', 'member', OWNER, await rsaOpener('owner'))).toBe(E.plaintext)
    expect(await openSealedValue(E.sealed, BINDING, 'refresh', 'member', OWNER, me)).toBe(E.plaintext)
    expect(await openSealedValue(E.sealed, BINDING, 'refresh', 'device', K.canopy_web.kid, await rsaOpener('canopy_web')))
      .toBe(E.plaintext)
    await expect(openSealedValue(E.sealed, BINDING, 'refresh', 'device', K.canopy_web.kid, await rsaOpener('canopy_web_signer')))
      .rejects.toThrow()
  })
})

// ---- (b) v1 or v3 ------------------------------------------------------------------------

describe('buildShare chooses v1 or v3', () => {
  const lend: ShareChoice = { agents: [EVA], myComputers: [] }

  it('v1 when this unlock has no RSA key', async () => {
    const state = await unshared()
    const { share } = await shareOf(state, lend, meNoRsa)
    expect((share.statement as { v: number }).v).toBe(1)
    expect(share.sealed.startsWith('zks1:')).toBe(true)
    expect(shareFormat(state, lend, await trustFor(state, meNoRsa, { pins: {} })).v).toBe(1)
  })

  it('v1 when canopy-web is chosen and has no RSA keys', async () => {
    const state = await unshared({ server: serverOf({ rsa: null, available: true, thumbprint: box.jkt, public_jwk: { ...box.pub } }) })
    const { share } = await shareOf(state, { agents: [], myComputers: [], canopyWeb: true })
    expect((share.statement as { v: number; canopy_web: string }).v).toBe(1)
  })

  it('v1 when canopy-web is chosen and its RSA key does not match its kid', async () => {
    const state = await unshared({ server: serverOf({ rsa: { ...serverRsa(), kid: K.machine.kid },
                                                      available: true, thumbprint: box.jkt, public_jwk: { ...box.pub } }) })
    const { share } = await shareOf(state, { agents: [], myComputers: [], canopyWeb: true })
    expect((share.statement as { v: number }).v).toBe(1)
  })

  it('v1 when an agent’s machine runs a CLI that cannot read v3', async () => {
    const state = await unshared({ candidates: [member(), evaBox({ reads_connections_v3: false })] })
    const trust = await trustFor(state, me, { pins: {} })
    expect(shareFormat(state, lend, trust)).toEqual({ v: 1, why: expect.stringContaining(`needs canopy ${MIN_CLI}`) })
    const { share } = await buildShare(state, me, lend, trust)
    expect((share.statement as { v: number }).v).toBe(1)
    expect(share.sealed.startsWith('zks1:')).toBe(true)
  })

  it('v1, with canopy-web’s reason, when an agent’s machine cannot sign a v3 write', async () => {
    const why = 'its keys can’t sign a refreshed token'
    const state = await unshared({ candidates: [member(), evaBox({ reads_connections_v3: false, v3_why: why })] })
    const trust = await trustFor(state, me, { pins: {} })
    expect(shareFormat(state, lend, trust)).toEqual({ v: 1, why: expect.stringContaining(why) })
  })

  it('v1 when nobody trusted vouches for an agent’s machine’s RSA key', async () => {
    const [v1] = await vouchesForEva()
    const state = await unshared({ endorsements: [v1] })
    const { share } = await shareOf(state, lend)
    expect((share.statement as { v: number }).v).toBe(1)
  })

  it('v1 when the RSA key canopy-web names for the owner is not the one in hand, or not bound', async () => {
    for (const owner_rsa of [null, { kid: K.machine.kid, public_jwk: K.machine.public_jwk, binding },
                             { kid: ownerRsa.kid, public_jwk: K.owner.public_jwk, binding: { ...binding, sig: 'x' } }]) {
      const { share } = await shareOf(await unshared({ owner_rsa }), lend)
      expect((share.statement as { v: number }).v).toBe(1)
    }
  })

  it('v3 to the owner alone', async () => {
    const state = await unshared()
    const { share, leftOut } = await shareOf(state, { agents: [], myComputers: [] })
    const st = share.statement as unknown as StatementV3
    expect(st).toEqual({ account_id: ACCOUNT, agents: [], by_kid: ownerRsa.kid, connection: CONNECTION, endorsers: [],
                         my_computers: [], sig_alg: 'rsa-pss-4096', v: 3, version: 1 })
    expect(await verifyStatementV3(st, share.sig, K.owner.public_jwk)).toBe(true)
    expect(share.by_jkt).toBe(owner.jkt)
    expect(entriesOf(share.sealed)).toEqual([`member:${OWNER}:${RSA}`])
    expect(await verifyWriterSigV3(BINDING, 'refresh', share.sealed, share.sealed_sig, 'member', OWNER, ownerRsa.kid)).toBe(true)
    expect((share.sealed_sig as unknown as WriterSigV3).expect).toBe(state.sealed_digest)
    expect(JSON.parse(await openSealedValue(share.sealed, BINDING, 'refresh', 'member', OWNER, await rsaOpener('owner'))))
      .toEqual(refreshPlain({ statement_floor: 1 }))
    expect(leftOut).toEqual([])
  })

  it('v3 to the owner and canopy-web, naming both its keys', async () => {
    const state = await unshared()
    const choice = { agents: [], myComputers: [], canopyWeb: true }
    expect(shareFormat(state, choice, await trustFor(state, me, { pins: {} }))).toEqual({ v: 3 })
    const { share } = await shareOf(state, choice)
    const st = share.statement as unknown as StatementV3
    expect([st.canopy_web, st.canopy_web_signer]).toEqual([K.canopy_web.kid, K.canopy_web_signer.kid])
    expect(entriesOf(share.sealed)).toEqual([`device:${K.canopy_web.kid}:${RSA}`, `member:${OWNER}:${RSA}`])
    expect(JSON.parse(await openSealedValue(share.sealed, BINDING, 'refresh', 'device', K.canopy_web.kid,
      await rsaOpener('canopy_web'))).refresh_token).toBe(REFRESH_TOKEN)
    expect(await verifyWriterSigV3(BINDING, 'refresh', share.sealed, share.sealed_sig, 'device', K.canopy_web.kid, ownerRsa.kid))
      .toBe(true)
  })

  it('v3 to an agent’s machine by the RSA key the owner vouched for', async () => {
    const { share } = await shareOf(await unshared(), lend)
    const st = share.statement as unknown as StatementV3
    expect(st.agents).toEqual([EVA])
    expect(st.my_computers).toEqual([])
    expect(entriesOf(share.sealed)).toEqual([`device:${K.machine.kid}:${RSA}`, `member:${OWNER}:${RSA}`])
    expect(JSON.parse(await openSealedValue(share.sealed, BINDING, 'refresh', 'device', K.machine.kid,
      await rsaOpener('machine'))).refresh_token).toBe(REFRESH_TOKEN)
  })

  it('names a trusted person who vouched only for the RSA key among the endorsers', async () => {
    const ada = await who('ad')
    const [v1] = await vouchesForEva()
    const sig = await signWithScalar(ada.scalar, ada.pub, endorseMsgV3(EVA, 'device', K.machine.kid, RSA, K.machine.kid, 'es256'))
    const adaV3 = { v: 3, kind: 'device', target: K.machine.kid, key_jkt: K.machine.kid, key_alg: RSA, sig_alg: 'es256', by: '8',
                    by_email: 'ada@x', by_jkt: ada.jkt, by_public_jwk: { ...ada.pub }, sig, agent_id: EVA }
    const state = await unshared({ endorsements: [v1, adaV3] })
    const pins = { 8: { jkt: ada.jkt, email: 'ada@x', pinned_at: 'then' } }
    const { share } = await buildShare(state, me, lend, await trustFor(state, me, { pins }))
    expect((share.statement as unknown as StatementV3).endorsers).toEqual([ada.jkt])
  })

  it('names the owner’s computer by its RSA kid, or by its ECDH key while it has none', async () => {
    for (const [rsa, key, alg] of [[true, K.machine.kid, RSA], [false, computer.jkt, ECDH]] as const) {
      const state = await unshared({ candidates: [member(), myComputer(rsa)], endorsements: [] })
      const { share } = await shareOf(state, { agents: [], myComputers: [computer.jkt] })
      expect((share.statement as unknown as StatementV3).my_computers).toEqual([key])
      expect(entriesOf(share.sealed)).toEqual([`device:${key}:${alg}`, `member:${OWNER}:${RSA}`])
      expect(signedComputers(state, share.statement as unknown as StatementV3)).toEqual([computer.jkt])
    }
  })

  it('v1 for a computer whose RSA key does not match its kid', async () => {
    const state = await unshared({ candidates: [member(), myComputer(true, { rsa_kid: K.owner.kid })], endorsements: [] })
    const { share } = await shareOf(state, { agents: [], myComputers: [computer.jkt] })
    expect((share.statement as { v: number }).v).toBe(1)
  })
})

describe('a connection already at v3', () => {
  const lend: ShareChoice = { agents: [EVA], myComputers: [] }

  async function atV3(over: Record<string, unknown> = {}) {
    const first = await unshared()
    const { share } = await shareOf(first, { ...lend, canopyWeb: true })
    return { ...(await applied(first, share)), ...over } as ShareStateOut
  }

  it('is read back and re-shared as v3, the version moving on', async () => {
    const state = await atV3()
    const opened = await openForOwner(state, me)
    expect(opened.statement?.v).toBe(3)
    expect(opened.account.account_id).toBe(ACCOUNT)
    const { share } = await shareOf(state, { ...lend, canopyWeb: true })
    const st = share.statement as unknown as StatementV3
    expect([st.v, st.version]).toEqual([3, 2])
    expect((share.sealed_sig as unknown as WriterSigV3).expect).toBe(state.sealed_digest)
    expect(JSON.parse(await openSealedValue(share.sealed, BINDING, 'refresh', 'member', OWNER, me)).statement_floor).toBe(2)
    const again = await applied(state, share)
    expect((await openForOwner(again, me)).statement?.version).toBe(2)
  })

  it('stays v3 and leaves out a machine whose CLI cannot read it', async () => {
    const state = await atV3({ candidates: [member(), evaBox({ reads_connections_v3: false })] })
    const trust = await trustFor(state, me, { pins: {} })
    expect(shareFormat(state, lend, trust)).toEqual({ v: 3 })
    const { share, leftOut } = await buildShare(state, me, lend, trust)
    expect((share.statement as { v: number }).v).toBe(3)
    expect(entriesOf(share.sealed)).toEqual([`member:${OWNER}:${RSA}`])
    expect(leftOut).toEqual([{ target: box.jkt, runner_name: 'eva-cloud', agent_id: EVA,
                               why: `its canopy CLI can’t read RSA-4096 connections yet (needs canopy ${MIN_CLI} or later)` }])
  })

  it('stays v3 for a reconnected row: a first seal under a stored v3 statement', async () => {
    const shared = await atV3()
    const reconnected = { ...(await unshared()), statement: shared.statement, statement_sig: shared.statement_sig,
                          statement_v: 3, candidates: [member(), evaBox({ rsa_kid: '', rsa_public_jwk: null })] } as unknown as ShareStateOut
    expect((await openForOwner(reconnected, me)).statement?.v).toBe(3)
    const { share, leftOut } = await shareOf(reconnected, lend)
    expect((share.statement as { v: number; version: number })).toMatchObject({ v: 3, version: 2 })
    expect(leftOut.map((l) => l.why)).toEqual(['no RSA key vouched for by anyone you trust'])
  })

  it('cannot be read without the RSA key', async () => {
    await refused(openForOwner(await atV3(), meNoRsa), 'no-rsa')
  })

  it('refuses to share with canopy-web while its RSA keys are missing', async () => {
    const state = await atV3({ server: serverOf({ rsa: null, available: true, thumbprint: box.jkt, public_jwk: { ...box.pub } }) })
    await refused(shareOf(state, { ...lend, canopyWeb: true }), 'server-unavailable')
  })

  it('refuses a stored statement the owner’s RSA key did not sign as shown', async () => {
    const state = await atV3()
    const st = state.statement as unknown as StatementV3
    await refused(openForOwner({ ...state, statement: { ...st, agents: [] } } as unknown as ShareStateOut, me), 'bad-statement-sig')
    await refused(openForOwner({ ...state, owner_rsa: { ...state.owner_rsa!, kid: K.machine.kid } } as ShareStateOut, me),
      'bad-owner-rsa')
  })

  it('reads a machine’s write-back the statement allows, and refuses one it does not', async () => {
    const state = await atV3()
    const sig = await writerSigV3(BINDING, 'refresh', 'a'.repeat(64), state.sealed, await machineWriter('machine', K.machine.kid))
    await expect(openForOwner({ ...state, sealed_sig: sig } as unknown as ShareStateOut, me)).resolves.toBeTruthy()
    // A key nobody vouched for, writing under its own name.
    const stranger = await writerSigV3(BINDING, 'refresh', '', state.sealed, await machineWriter('owner', K.owner.kid))
    await refused(openForOwner({ ...state, sealed_sig: stranger } as unknown as ShareStateOut, me), 'bad-writer')
    // The vouched machine's kid, claimed by another key.
    const posing = await writerSigV3(BINDING, 'refresh', '', state.sealed, await machineWriter('canopy_web', K.machine.kid))
    await refused(openForOwner({ ...state, sealed_sig: posing } as unknown as ShareStateOut, me), 'bad-writer')
  })

  it('reads canopy-web’s write by the signing key the statement names, and no other', async () => {
    const state = await atV3()
    const cw = await writerSigV3(BINDING, 'refresh', '', state.sealed, await machineWriter('canopy_web_signer', K.canopy_web.kid))
    await expect(openForOwner({ ...state, sealed_sig: cw } as unknown as ShareStateOut, me)).resolves.toBeTruthy()
    const byRecipientKey = await writerSigV3(BINDING, 'refresh', '', state.sealed, await machineWriter('canopy_web', K.canopy_web.kid))
    await refused(openForOwner({ ...state, sealed_sig: byRecipientKey } as unknown as ShareStateOut, me), 'bad-writer')
  })

  it('refuses a member writer by another RSA key, and a signature over other bytes', async () => {
    const state = await atV3()
    const forged = await writerSigV3(BINDING, 'refresh', '', state.sealed,
      { ...(await machineWriter('machine', OWNER)), kind: 'member' })
    await refused(openForOwner({ ...state, sealed_sig: forged } as unknown as ShareStateOut, me), 'bad-writer')
    const s = state.sealed_sig as unknown as WriterSigV3
    await refused(openForOwner({ ...state, sealed_sig: { ...s, expect: '' } } as unknown as ShareStateOut, me), 'bad-mac')
  })

  it('re-seals an access token a machine wrote as v3, replacing exactly it', async () => {
    const state = await atV3()
    const targets = [
      { kind: 'member' as const, target: OWNER, publicJwk: owner.pub,
        rsa: { publicJwk: ownerRsa.publicJwk, kid: ownerRsa.kid, binding }, kemAlgs: [RSA] },
      { kind: 'device' as const, target: box.jkt, publicJwk: box.pub,
        rsa: { publicJwk: machineRsa.publicJwk, kid: machineRsa.kid }, kemAlgs: [RSA], readsV3: true },
    ]
    const access = await sealTo(JSON.stringify(accessPlain({ statement_floor: 1 })), BINDING, 'access', 0, targets)
    const accessSig = await writerSigV3(BINDING, 'access', '', access, await machineWriter('machine', K.machine.kid))
    const withAccess = { ...state, access_sealed: access, access_sig: accessSig } as unknown as ShareStateOut
    const { share } = await shareOf(withAccess, lend)
    expect(entriesOf(share.access_sealed!)).toEqual([`device:${K.machine.kid}:${RSA}`, `member:${OWNER}:${RSA}`])
    expect((share.access_sig as unknown as WriterSigV3).expect).toBe(await valueDigest(access))
    expect(JSON.parse(await openSealedValue(share.access_sealed!, BINDING, 'access', 'member', OWNER, me)))
      .toEqual(accessPlain({ statement_floor: 2 }))
    // Unsigned, it is nobody's word: refused, as in v1.
    await refused(openForOwner({ ...withAccess, access_sig: null } as unknown as ShareStateOut, me), 'unsigned')
  })
})

// ---- what this code writes, for the Python side ----------------------------------------

/** A first share after connect: canopy-web's first seal to the owner's P-256 key, re-shared to
 *  the owner's RSA key and canopy-web's, naming no machine. */
async function browserShareFixture() {
  const state = await unshared({ candidates: [member()], endorsements: [], agents: [],
                                 server: serverOf({ on: true }) })
  const { share } = await shareOf(state, { agents: [], myComputers: [], canopyWeb: true })
  return {
    format: 'canopy-connections/v3 browser share (written by frontend/src/vault/connectionShareV3.test.ts)',
    connection: CONNECTION, account_id: ACCOUNT, refresh_token: REFRESH_TOKEN, client_id: '3MVG9-test-client-id',
    users: { owner: OWNER },
    keys: {
      owner_ec: { scalar_hex: K.owner_ec.priv_scalar_hex, public_jwk: owner.pub, jkt: owner.jkt },
      owner_rsa: { kid: ownerRsa.kid, public_jwk: K.owner.public_jwk, binding },
      canopy_web: { kid: K.canopy_web.kid }, canopy_web_signer: { kid: K.canopy_web_signer.kid },
    },
    state,
    share,
    msg: statementMessageV3(share.statement as unknown as StatementV3),
  }
}

describe('the v3 share the Python side checks', () => {
  type Written = Awaited<ReturnType<typeof browserShareFixture>>

  it.runIf(import.meta.env.VITE_WRITE_SHARE_FIXTURE)('writes the fixture', async () => {
    const fs = await import(/* @vite-ignore */ 'node:fs' as string)
    fs.writeFileSync('../docs/vault/connections-v3/connections_v3_browser_share.json',
      `${JSON.stringify(await browserShareFixture(), null, 2)}\n`)
  })

  it('this code still writes the checked-in shape, and the checked-in share verifies', async () => {
    const fresh = await browserShareFixture()
    const held = JSON.parse(shareFixture) as Written
    const shapeOf = (x: Written) => JSON.stringify(x, (_k, val) =>
      typeof val === 'string' && (val.length > 40 || /^[A-Za-z0-9_-]{43}$/.test(val)) ? 'x' : val)
    expect(shapeOf(fresh)).toBe(shapeOf(held))
    expect(held.keys.owner_ec.jkt).toBe(owner.jkt)
    expect(owner.jkt).toBe(K.owner_ec.jkt)
    const st = held.share.statement as unknown as StatementV3
    expect(statementMessageV3(st)).toBe(held.msg)
    expect(await verifyStatementV3(st, held.share.sig, K.owner.public_jwk)).toBe(true)
    for (const [kind, target] of [['member', OWNER], ['device', K.canopy_web.kid]]) {
      expect(await verifyWriterSigV3(BINDING, 'refresh', held.share.sealed, held.share.sealed_sig, kind, target, ownerRsa.kid))
        .toBe(true)
    }
    expect(JSON.parse(await openSealedValue(held.share.sealed, BINDING, 'refresh', 'device', K.canopy_web.kid,
      await rsaOpener('canopy_web'))).refresh_token).toBe(REFRESH_TOKEN)
    // The browser's own reader takes what it wrote, once the route stored it.
    const stored = await applied(held.state as unknown as ShareStateOut, held.share)
    expect((await openForOwner(stored, me)).statement?.v).toBe(3)
  })
})

