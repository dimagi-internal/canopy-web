// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from 'vitest'
import type { ZkRecipientsOut } from '@/api/vault'
import { savePins } from '@/vault/trust'
import { charterMsg, generateKeyPair, jkt, signCharter } from '@/vault/zk'
import { charterKey, charteredMachines, type ChartersIn } from './charters'
import { machinesToSealTo, SealedSessionError } from './sealedSession'

// Real keys: the approver, a stranger, and a fleet's KMS ECDH key (a P-256 key like any other).
async function world(opts: { signer?: 'me' | 'stranger'; tree?: string; forge?: boolean } = {}) {
  const me = await generateKeyPair()
  const stranger = await generateKeyPair()
  const fleet = await generateKeyPair()
  const fleetJkt = await jkt(fleet.publicJwk)
  const signer = opts.signer === 'stranger' ? stranger : me
  const fields = { tree_root: opts.tree ?? 'dimagi', fleet_id: 'f-1', ecdh_jkt: fleetJkt, aws_account: '1',
                   role_arn: 'arn:aws:iam::1:role/fleet', owner: 'jj@dimagi.com', issued_at: '2026-12-10T12:19:27Z' }
  const signed = await signCharter(signer.scalar, signer.publicJwk, fields, fleet.publicJwk)
  const charter = { statement: charterMsg(fields), by: opts.signer === 'stranger' ? '9' : '7',
                    by_email: opts.signer === 'stranger' ? 'bo@dimagi.com' : 'jj@dimagi.com',
                    by_jkt: signed.by_jkt, by_public_jwk: signer.publicJwk,
                    sig: opts.forge ? signed.sig.replace(/^./, (c) => (c === 'A' ? 'B' : 'A')) : signed.sig }
  const machines = {
    agent: 'hal', agent_id: '3', kv: 0, declared: [], stored: [], endorsements: [], tree_root: 'dimagi',
    charters: [charter],
    recipients: [{ kind: 'device', target: fleetJkt, label: 'dimagi-fleet-1', public_jwk: fleet.publicJwk, key_jkt: fleetJkt }],
  }
  const self = { userId: '7', publicJwk: me.publicJwk }
  return { machines, self, fleetJkt, stranger, charter }
}

beforeEach(() => localStorage.clear())

describe('fleet charters vouch for fleet machines in a sealed AWS grant', () => {
  it('seals to a fleet machine the approver chartered, though nobody endorsed it per device', async () => {
    const w = await world()
    const out = await machinesToSealTo(w.machines as unknown as ZkRecipientsOut, w.self, new Set())
    expect('to' in out && out.to.map((t) => t.target)).toEqual([w.fleetJkt])
  })

  it('asks the approver about a signer they have not trusted yet, then seals once accepted', async () => {
    const w = await world({ signer: 'stranger' })
    const first = await machinesToSealTo(w.machines as unknown as ZkRecipientsOut, w.self, new Set())
    expect('people' in first && first.people.map((p) => [p.by, p.status])).toEqual([['9', 'new']])
    const then = await machinesToSealTo(w.machines as unknown as ZkRecipientsOut, w.self, new Set(['9']))
    expect('to' in then && then.to.map((t) => t.target)).toEqual([w.fleetJkt])
  })

  it('stops when a pinned signer\'s key changed', async () => {
    const w = await world({ signer: 'stranger' })
    savePins([{ by: '9', jkt: 'some-other-key', email: 'bo@dimagi.com' }])
    await expect(machinesToSealTo(w.machines as unknown as ZkRecipientsOut, w.self, new Set()))
      .rejects.toBeInstanceOf(SealedSessionError)
  })

  it('ignores a charter for another tree, a forged signature, or a key the server misnamed', async () => {
    const other = await world({ tree: 'elsewhere' })
    expect((await charteredMachines(other.machines as unknown as ChartersIn, { self: other.self, pins: {}, accept: new Set() })).to).toEqual([])
    const forged = await world({ forge: true })
    expect((await charteredMachines(forged.machines as unknown as ChartersIn, { self: forged.self, pins: {}, accept: new Set() })).to).toEqual([])
    const lying = await world()
    const decoy = await generateKeyPair()
    lying.machines.recipients[0].public_jwk = decoy.publicJwk  // claims the fleet's thumbprint, carries another key
    expect((await charteredMachines(lying.machines as unknown as ChartersIn, { self: lying.self, pins: {}, accept: new Set() })).to).toEqual([])
  })

  it('reads only a tree charter for the named tree', () => {
    const s = 'canopy-vault/v1/charter|dimagi|f|KEY|1|arn|o|scope=tree|t'
    expect(charterKey(s, 'dimagi')).toBe('KEY')
    expect(charterKey(s, 'other')).toBeNull()
    expect(charterKey(s.replace('scope=tree', 'scope=one'), 'dimagi')).toBeNull()
    expect(charterKey('canopy-vault/v1/endorse|x', 'dimagi')).toBeNull()
  })
})
