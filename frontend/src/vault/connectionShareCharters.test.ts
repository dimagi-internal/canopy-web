// A connection lent to agents a fleet runs, when the owner approved that fleet for the organisation
// (a fleet charter): the owner's browser signs the charter into the statement, so the fleet's
// machines are reached with nobody vouching for them, and canopy-web cannot add a charter of its own.
import { beforeAll, describe, expect, it } from 'vitest'
import type { ShareStateOut } from '@/api/connections'
import {
  buildShare,
  checkedCharters,
  leftOut,
  NOT_VOUCHED,
  openForOwner,
  signStatement,
  statementMessage,
  trustFor,
  writerSig,
  ShareRefused,
  type Statement,
  type StatementCharter,
} from './connectionShare'
import type { Unlocked } from './userKey'
import {
  hexToBytes,
  importPrivateScalar,
  jkt,
  publicJwkOfScalar,
  sealValue,
  signCharter,
  unb64u,
  valueDigest,
  type Bytes,
  type PublicJwk,
} from './zk'

const CONNECTION = '0b5c8a52-6a51-4a0e-9a35-5d0f6f0a1c11'
const BINDING = `connection:${CONNECTION}`
const ACCOUNT = '005xx000001Sv6AAAS'
const OWNER = '70007'
const NOVA = '70200'
const ROOT = 'acme-org'
const FLEET = '6f1c2f4e-1d39-4b7e-8d55-2f8f2a1b9c00'
const dec = new TextDecoder()

interface Who { scalar: Bytes; pub: PublicJwk; jkt: string; priv: CryptoKey }

async function who(hex: string): Promise<Who> {
  const scalar = hexToBytes(hex.repeat(32))
  const pub = await publicJwkOfScalar(scalar)
  return { scalar, pub, jkt: await jkt(pub), priv: await importPrivateScalar(scalar, pub) }
}

let owner: Who, stranger: Who, fleetBox: Who, otherFleet: Who, me: Unlocked

beforeAll(async () => {
  ;[owner, stranger, fleetBox, otherFleet] = await Promise.all(['7a', 'be', '5d', '6e'].map(who))
  me = { userId: OWNER, privateKey: owner.priv, publicJwk: owner.pub, scalar: owner.scalar }
})

async function charterOf(by: Who, fleet: Who, over: Partial<StatementCharter> = {}): Promise<StatementCharter> {
  const f = { tree_root: ROOT, fleet_id: FLEET, ecdh_jkt: fleet.jkt, aws_account: '123456789012',
              role_arn: 'arn:aws:iam::123456789012:role/canopy-fleet', owner: 'ops@acme.test',
              issued_at: '2026-12-01T00:00:00Z' }
  const { by_jkt, sig } = await signCharter(by.scalar, by.pub, f, fleet.pub)
  return { ...f, by_jkt, sig, ...over }
}

function refreshPlain(over: Record<string, unknown> = {}) {
  return { v: 1, provider: 'salesforce', refresh_token: 'rt', client_id: 'cid', login_host: 'login.salesforce.com',
           instance_url: 'https://acme.my.salesforce.com', account_id: ACCOUNT, owner_key: owner.jkt,
           issued_at: 1793500000, scopes: 'api', statement_floor: 0, ...over }
}

/** Right after connect: Nova runs on one fleet machine nobody vouched for, which a charter of the owner's covers. */
async function unshared(over: Record<string, unknown> = {}, fleetRow: Record<string, unknown> = {}): Promise<ShareStateOut> {
  const sealed = await sealValue(JSON.stringify(refreshPlain()), BINDING, 'refresh', 0,
    [{ kind: 'member', target: OWNER, publicJwk: owner.pub }])
  return {
    id: CONNECTION, binding: BINDING, provider: 'salesforce', account_id: ACCOUNT, account_label: 'jj@acme.test',
    state: 'unshared', sealed, sealed_sig: null, sealed_digest: await valueDigest(sealed),
    access_sealed: '', access_sig: null, statement: null, statement_sig: '', endorsers: [], owner_agent: null,
    owner: { user_id: OWNER, public_jwk: { ...owner.pub } },
    candidates: [
      { kind: 'member', target: OWNER, public_jwk: { ...owner.pub }, agent_id: '', runner_name: '', mine: true,
        reads_charters: true },
      { kind: 'device', target: fleetBox.jkt, public_jwk: { ...fleetBox.pub }, agent_id: NOVA, runner_name: 'fleet-1',
        mine: false, reads_charters: true, chartered: true, ...fleetRow },
    ],
    endorsements: [],
    agents: [{ id: NOVA, slug: 'nova', name: 'Nova' }],
    my_charters: [await charterOf(owner, fleetBox)],
    charters_min_cli: '0.2.1034',
    ...over,
  } as unknown as ShareStateOut
}

const sealedTargets = (stored: string) =>
  (JSON.parse(dec.decode(unb64u(stored.slice(5)))).r as { kind: string; target: string }[])
    .map((e) => `${e.kind}:${e.target}`).sort()

async function shareOf(state: ShareStateOut) {
  const trust = await trustFor(state, me, { pins: {} })
  return { trust, ...(await buildShare(state, me, { agents: [NOVA], myComputers: [] }, trust)) }
}

describe('a fleet charter in the statement', () => {
  it('reaches the chartered machine nobody vouched for, and the statement carries the charter', async () => {
    const state = await unshared()
    const { share, leftOut: left, trust } = await shareOf(state)
    expect(left).toEqual([])
    expect(leftOut(state, { agents: [NOVA], myComputers: [] }, trust)).toEqual([])
    expect(sealedTargets(share.sealed)).toEqual([`device:${fleetBox.jkt}`, `member:${OWNER}`].sort())
    const st = share.statement as unknown as Statement
    expect(st.charters).toEqual(state.my_charters)
    expect(st.endorsers).toEqual([])
    // Sorted keys, the charter between `canopy_web` and `connection`: Python's bytes.
    expect(statementMessage(st)).toContain('"agents":["70200"],"charters":[{"aws_account":')
  })

  it('carries none when canopy-web does not say the charter is for that agent’s organisation', async () => {
    const { share, leftOut: left } = await shareOf(await unshared({}, { chartered: false }))
    expect((share.statement as unknown as Statement).charters).toBeUndefined()
    expect(left.map((l) => l.why)).toEqual([NOT_VOUCHED])
    expect(sealedTargets(share.sealed)).toEqual([`member:${OWNER}`])
  })

  it('ignores a charter the owner’s key did not sign, whatever canopy-web hands over', async () => {
    for (const forged of [
      await charterOf(stranger, fleetBox),
      { ...(await charterOf(owner, fleetBox)), role_arn: 'arn:aws:iam::999999999999:role/other' },
      { ...(await charterOf(owner, otherFleet)), ecdh_jkt: fleetBox.jkt },
    ]) {
      const { share, leftOut: left } = await shareOf(await unshared({ my_charters: [forged] }))
      expect((share.statement as unknown as Statement).charters).toBeUndefined()
      expect(left.map((l) => l.why)).toEqual([NOT_VOUCHED])
    }
  })

  it('covers only the fleet key it names', async () => {
    const { share, leftOut: left } = await shareOf(await unshared({ my_charters: [await charterOf(owner, otherFleet)] }))
    expect((share.statement as unknown as Statement).charters).toBeUndefined()
    expect(left).toHaveLength(1)
  })

  it('leaves out a chartered machine that can’t read a charter itself, saying which canopy it needs', async () => {
    const { share, leftOut: left } = await shareOf(await unshared({}, { reads_charters: false }))
    expect((share.statement as unknown as Statement).charters).toBeUndefined()
    expect(left[0].why).toContain('0.2.1034')
    expect(sealedTargets(share.sealed)).toEqual([`member:${OWNER}`])
  })

  it('goes ahead while another machine it is sealed to is an old, sleeping laptop, which keeps its place', async () => {
    const laptop = await who('3c')
    const state = await unshared()
    const withLaptop = { ...state, candidates: [...state.candidates,
      { kind: 'device', target: laptop.jkt, public_jwk: { ...laptop.pub }, agent_id: '', runner_name: 'jj-mbp-cdp',
        mine: true, reads_charters: false }] } as unknown as ShareStateOut
    const trust = await trustFor(withLaptop, me, { pins: {} })
    const choice = { agents: [NOVA], myComputers: [laptop.jkt] }
    const { share, leftOut: left } = await buildShare(withLaptop, me, choice, trust)
    expect(left).toEqual([])
    expect((share.statement as unknown as Statement).charters).toEqual(state.my_charters)
    expect((share.statement as unknown as Statement).my_computers).toEqual([laptop.jkt])
    expect(sealedTargets(share.sealed)).toEqual([`device:${fleetBox.jkt}`, `device:${laptop.jkt}`, `member:${OWNER}`].sort())
  })

  it('opens an envelope the chartered machine wrote, while the charter is live', async () => {
    const charter = await charterOf(owner, fleetBox)
    const statement: Statement = { account_id: ACCOUNT, agents: [NOVA], charters: [charter], connection: CONNECTION,
                                   endorsers: [], my_computers: [], v: 1, version: 2 }
    const recipients = [{ kind: 'member' as const, target: OWNER, publicJwk: owner.pub },
                        { kind: 'device' as const, target: fleetBox.jkt, publicJwk: fleetBox.pub }]
    const sealed = await sealValue(JSON.stringify(refreshPlain({ statement_floor: 2 })), BINDING, 'refresh', 0, recipients)
    const base = await unshared({ my_charters: [charter] })  // ECDSA is randomised: the same signature
    const sealed_sig = await writerSig(BINDING, 'refresh', base.sealed_digest, sealed,
      { kind: 'device', target: fleetBox.jkt, privateKey: fleetBox.priv, publicJwk: fleetBox.pub }, recipients)
    const state = { ...base, state: 'active', statement, statement_sig: await signStatement(statement, owner.scalar, owner.pub),
                    sealed, sealed_sig, sealed_digest: await valueDigest(sealed) } as unknown as ShareStateOut
    const opened = await openForOwner(state, me)
    expect((opened.statement as Statement).charters).toEqual([charter])
    // Withdrawn (canopy-web no longer lists it as live): the machine's write is no longer the owner's word.
    await expect(openForOwner({ ...state, my_charters: [] } as ShareStateOut, me)).rejects.toSatisfy(
      (e: unknown) => e instanceof ShareRefused && e.code === 'bad-writer')
  })
})

describe('checkedCharters', () => {
  it('takes only the exact shape, sorted by signature, once each', async () => {
    const a = await charterOf(owner, fleetBox)
    const b = await charterOf(owner, otherFleet)
    const sorted = [a, b].sort((x, y) => (x.sig < y.sig ? -1 : 1))
    expect(checkedCharters(sorted)).toEqual(sorted)
    expect(() => checkedCharters([...sorted].reverse())).toThrow(ShareRefused)
    expect(() => checkedCharters([a, a])).toThrow(ShareRefused)
    expect(() => checkedCharters([{ ...a, extra: 'x' }])).toThrow(ShareRefused)
    expect(() => checkedCharters([{ ...a, tree_root: 'a|b' }])).toThrow(ShareRefused)
    expect(() => checkedCharters([{ ...a, tree_root: '' }])).toThrow(ShareRefused)
    expect(() => checkedCharters(Array(17).fill(a))).toThrow(ShareRefused)
  })
})
