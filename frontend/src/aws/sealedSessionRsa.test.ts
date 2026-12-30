// The session an approver's browser seals to an agent's machines, per machine
// (docs/architecture/vault-crypto.md § Writers): RSA-4096 to a machine whose RSA key a trusted person
// endorsed (v3), P-256 to one without, in one zks3; zks1 while a machine's CLI cannot read
// zk-v3. The vectors' RSA key stands in for the machine's: no RSA key is generated here.
import { beforeEach, describe, expect, it, vi } from 'vitest'
import zkRaw from '../../../docs/vault/zk-v3/zk_v3_vectors.json?raw'
import type { AwsSealedHolder, AwsSealing } from '@/api/awsSealed'
import type { ZkRecipientsOut } from '@/api/vault'
import { bindRsaKey, rsaKeyFromPkcs8 } from '@/vault/keysetV3'
import { endorseMsgV3, openSealedValue } from '@/vault/registry'
import type { Unlocked } from '@/vault/userKey'
import { sealTo } from '@/vault/writers'
import { charterRsaMsg } from '@/vault/charterRsa'
import { charterMsg, endorse, generateKeyPair, jkt, openSealedValue as openZks1, sealValue, signCharter, signWithScalar, unb64u } from '@/vault/zk'
import { approveSealedGrant, holderTarget, machinesToSealTo, makeSealedSession, vouchForMachineKeys, type ApproveDeps } from './sealedSession'
import type * as VaultApi from '@/api/vault'

// STS is not what this suite is about (sts.test.ts is): the session it answers is fixed.
vi.mock('./sts', () => ({
  assumeRole: vi.fn(async () => ({ Version: 1, AccessKeyId: 'ASIAMINTED', SecretAccessKey: 's', SessionToken: 't',
                                   Expiration: '2030-01-01T01:00:00Z' })),
}))

const addZkEndorsements = vi.fn<typeof VaultApi.addZkEndorsements>()
vi.mock(import('@/api/vault'), async (real) => ({ ...(await real()), addZkEndorsements: (...a) => addZkEndorsements(...a) }))

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const I = (JSON.parse(zkRaw) as { inputs: Record<string, any> }).inputs
const BOTH = ['rsa-oaep-4096', 'ecdh-es']
const AGENT = '42'

async function world(reads: { rsaBox: boolean; ecBox: boolean }) {
  const me = await generateKeyPair()
  const unlocked = { userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar } as Unlocked
  const rsa = await rsaKeyFromPkcs8(unb64u(I.rsa_device_pkcs8_b64u))
  const rsaBox = await generateKeyPair()
  const ecBox = await generateKeyPair()
  const [rsaJkt, ecJkt] = [await jkt(rsaBox.publicJwk), await jkt(ecBox.publicJwk)]
  const by = { by: '7', by_email: 'jj@dimagi.com', by_public_jwk: me.publicJwk }
  const machines = {
    agent: 'ace', agent_id: AGENT, kv: 0, declared: [], stored: [],
    recipients: [
      { kind: 'device', target: rsaJkt, label: 'cloud', public_jwk: rsaBox.publicJwk, key_jkt: rsaJkt,
        rsa_public_jwk: rsa.publicJwk, rsa_kid: rsa.kid, kem_algs: BOTH, reads_v3: reads.rsaBox },
      { kind: 'device', target: ecJkt, label: 'mbp', public_jwk: ecBox.publicJwk, key_jkt: ecJkt,
        kem_algs: BOTH, reads_v3: reads.ecBox },
    ],
    endorsements: [
      { ...(await endorse(me.scalar, me.publicJwk, AGENT, 'device', rsaJkt, rsaBox.publicJwk)), ...by },
      { ...(await endorse(me.scalar, me.publicJwk, AGENT, 'device', ecJkt, ecBox.publicJwk)), ...by },
      { kind: 'device', target: rsa.kid, key_jkt: rsa.kid, by_jkt: await jkt(me.publicJwk), v: 3,
        key_alg: 'rsa-oaep-4096', sig_alg: 'es256', ...by,
        sig: await signWithScalar(me.scalar, me.publicJwk,
                                  endorseMsgV3(AGENT, 'device', rsa.kid, 'rsa-oaep-4096', rsa.kid, 'es256')) },
    ],
  }
  const sealing = {
    grant: 5, role: 'labs-readwrite', key_binding: 'aws-role:labs-readwrite', key_name: 'AWS_ACCESS_KEY', kv: 0,
    key_value_zk: await sealValue(JSON.stringify({ AccessKeyId: 'AKIAROLEKEY', SecretAccessKey: 'role-secret' }),
                                  'aws-role:labs-readwrite', 'AWS_ACCESS_KEY', 0,
                                  [{ kind: 'member', target: '7', publicJwk: me.publicJwk }]),
    session_binding: 'aws-grant:5', session_name: 'AWS_SESSION', grant_expires_at: null, limits: [], machines,
    sts: { role_arn: 'arn:aws:iam::1:role/r', role_session_name: 'canopy-ace', source_identity: 'canopy-agent-ace',
           tags: [], duration_seconds: 3600, region: 'us-east-1' },
  } as unknown as AwsSealing
  const decided = await machinesToSealTo(machines as unknown as ZkRecipientsOut, { userId: '7', publicJwk: me.publicJwk },
                                         new Set())
  if (!('to' in decided)) throw new Error('expected machines to seal to')
  const { valueZk } = await makeSealedSession(sealing, unlocked, decided.to)
  return { rsa, rsaBox, ecBox, ecJkt, rsaJkt, valueZk }
}

describe('sealing an AWS session to the agent\'s machines', () => {
  it('zks3 with two algs: RSA to the endorsed RSA key, P-256 to the other; each opens its own', async () => {
    const w = await world({ rsaBox: true, ecBox: true })
    expect(w.valueZk.startsWith('zks3:')).toBe(true)
    const r = (JSON.parse(new TextDecoder().decode(unb64u(w.valueZk.slice(5)))) as { r: { target: string; alg: string }[] }).r
    expect(Object.fromEntries(r.map((e) => [e.target, e.alg]))).toEqual({ [w.rsa.kid]: 'rsa-oaep-4096', [w.ecJkt]: 'ecdh-es' })
    const viaRsa = await openSealedValue(w.valueZk, 'aws-grant:5', 'AWS_SESSION', 'device', w.rsa.kid,
                                         { kty: 'RSA', privateKey: w.rsa.privateKey, publicJwk: w.rsa.publicJwk })
    expect(JSON.parse(viaRsa)).toMatchObject({ AccessKeyId: 'ASIAMINTED' })
    const viaEc = await openSealedValue(w.valueZk, 'aws-grant:5', 'AWS_SESSION', 'device', w.ecJkt,
                                        { privateKey: w.ecBox.privateKey, publicJwk: w.ecBox.publicJwk })
    expect(JSON.parse(viaEc)).toMatchObject({ AccessKeyId: 'ASIAMINTED' })
    expect(w.valueZk).not.toContain('role-secret')
  })

  it('stays zks1 while a machine among them runs a CLI that cannot read zk-v3', async () => {
    const w = await world({ rsaBox: true, ecBox: false })
    expect(w.valueZk.startsWith('zks1:')).toBe(true)
    expect(JSON.parse(await openZks1(w.valueZk, 'aws-grant:5', 'AWS_SESSION', 'device', w.rsaJkt, w.rsaBox.privateKey)))
      .toMatchObject({ AccessKeyId: 'ASIAMINTED' })
  })
})

describe('sealing a role key to its approvers', () => {
  async function approver(userId: string) {
    const ec = await generateKeyPair()
    const rsa = await rsaKeyFromPkcs8(unb64u(I.rsa_user_pkcs8_b64u))
    const binding = await bindRsaKey(ec.scalar, ec.publicJwk, userId, rsa.kid)
    const holder = { user_id: userId, email: `${userId}@x`, public_jwk: ec.publicJwk, jkt: await jkt(ec.publicJwk),
                     rsa_public_jwk: rsa.publicJwk, rsa_kid: rsa.kid, rsa_binding: binding, kem_algs: BOTH } as unknown as AwsSealedHolder
    return { ec, rsa, holder, me: { privateKey: ec.privateKey, publicJwk: ec.publicJwk, rsa } }
  }

  it('RSA to an approver whose binding verifies, P-256 to one without an RSA key: one zks3, each opens their own', async () => {
    const jj = await approver('7')
    const bo = await generateKeyPair()
    const plain = { user_id: '9', email: 'bo@x', public_jwk: bo.publicJwk, jkt: await jkt(bo.publicJwk),
                    kem_algs: BOTH } as unknown as AwsSealedHolder
    const value = await sealTo('{"AccessKeyId":"AKIA"}', 'aws-role:r', 'AWS_ACCESS_KEY', 0,
                               [holderTarget(jj.holder), holderTarget(plain)])
    expect(value.startsWith('zks3:')).toBe(true)
    const r = (JSON.parse(new TextDecoder().decode(unb64u(value.slice(5)))) as { r: { target: string; alg: string }[] }).r
    expect(Object.fromEntries(r.map((e) => [e.target, e.alg]))).toEqual({ 7: 'rsa-oaep-4096', 9: 'ecdh-es' })
    expect(await openSealedValue(value, 'aws-role:r', 'AWS_ACCESS_KEY', 'member', '7', jj.me)).toBe('{"AccessKeyId":"AKIA"}')
    expect(await openSealedValue(value, 'aws-role:r', 'AWS_ACCESS_KEY', 'member', '9',
                                 { privateKey: bo.privateKey, publicJwk: bo.publicJwk })).toBe('{"AccessKeyId":"AKIA"}')
  })

  it('a binding that does not verify leaves the RSA key unused', async () => {
    const jj = await approver('7')
    const forged = { ...jj.holder, rsa_binding: { sig_alg: 'es256', by_kid: 'x', sig: 'y' } } as AwsSealedHolder
    const value = await sealTo('k', 'aws-role:r', 'AWS_ACCESS_KEY', 0, [holderTarget(forged)])
    expect(value.startsWith('zks1:')).toBe(true)
  })
})

// A fleet: two machines, one shared key pair, whose P-256 key the approver vouched for (directly or
// by charter) before the RSA key existed. canopy-web refuses a P-256 copy to it (the downgrade guard).
describe('a trusted machine whose RSA key nobody has vouched for', () => {
  beforeEach(() => { addZkEndorsements.mockReset().mockResolvedValue({ stored: 1 }) })

  async function fleet(opts: { by?: 'endorsement' | 'charter'; readsV3?: boolean } = {}) {
    const me = await generateKeyPair()
    const unlocked = { userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar } as Unlocked
    const rsa = await rsaKeyFromPkcs8(unb64u(I.rsa_device_pkcs8_b64u))
    const box = await generateKeyPair()
    const target = await jkt(box.publicJwk)
    const by = { by: '7', by_email: 'jj@dimagi.com', by_public_jwk: me.publicJwk }
    const row = (name: string) => ({
      kind: 'device', target, label: `${name} · ${name} (fleet runner key)`, public_jwk: box.publicJwk, key_jkt: target,
      rsa_public_jwk: rsa.publicJwk, rsa_kid: rsa.kid, kem_algs: BOTH, reads_v3: opts.readsV3 ?? true })
    const fields = { tree_root: 'dimagi', fleet_id: 'f', ecdh_jkt: target, aws_account: '1', role_arn: 'arn', owner: 'jj@dimagi.com',
                     issued_at: '2026-12-10T12:19:27Z' }
    const charter = await signCharter(me.scalar, me.publicJwk, fields, box.publicJwk)
    const machines = {
      agent: 'ada', agent_id: AGENT, kv: 0, declared: [], stored: [], recipients: [row('fleet-1'), row('fleet-2')],
      endorsements: opts.by === 'charter' ? []
        : [{ ...(await endorse(me.scalar, me.publicJwk, AGENT, 'device', target, box.publicJwk)), ...by }] as object[],
      tree_root: 'dimagi', charters: opts.by === 'charter' ? [{ statement: charterMsg(fields), ...by, ...charter }] : [],
    }
    const decide = (confirmed = new Set<string>()) =>
      machinesToSealTo(machines as unknown as ZkRecipientsOut, { userId: '7', publicJwk: me.publicJwk }, new Set(), confirmed)
    /** A fresh charter of the approver's that also names `rsaKid`. */
    const chartered = async (rsaKid: string) => {
      const c = await signCharter(me.scalar, me.publicJwk, fields, box.publicJwk)
      const rsa_sig = await signWithScalar(me.scalar, me.publicJwk, charterRsaMsg({ ...fields, sig: c.sig }, rsaKid))
      return { statement: charterMsg(fields), ...by, ...c, rsa_kid: rsaKid, rsa_sig }
    }
    return { me, unlocked, rsa, target, by, machines, decide, chartered }
  }

  it.each(['endorsement', 'charter'] as const)('vouched for by %s: asks once for the shared key, then seals RSA to it', async (by) => {
    const w = await fleet({ by })
    expect(await w.decide()).toEqual({ keys: [{ kid: w.rsa.kid, machines: ['fleet-1', 'fleet-2'] }] })
    const then = await w.decide(new Set([w.rsa.kid]))
    if (!('to' in then)) throw new Error('expected machines to seal to')
    expect(then.vouch).toEqual([w.rsa.kid])
    const value = await sealTo('{}', 'aws-grant:5', 'AWS_SESSION', 0, then.to)
    expect(value.startsWith('zks3:')).toBe(true)
    expect(await openSealedValue(value, 'aws-grant:5', 'AWS_SESSION', 'device', w.rsa.kid,
                                 { kty: 'RSA', privateKey: w.rsa.privateKey, publicJwk: w.rsa.publicJwk })).toBe('{}')
  })

  it.each(['endorsement', 'charter'] as const)('vouched for by %s: the stored endorsement means it is not asked again', async (by) => {
    const w = await fleet({ by })
    await vouchForMachineKeys(w.machines as unknown as ZkRecipientsOut, w.unlocked, [w.rsa.kid])
    const [slug, items] = addZkEndorsements.mock.calls[0] as [string, object[]]
    expect(slug).toBe('ada')
    w.machines.endorsements.push(...items.map((e) => ({ ...e, ...w.by })))
    const out = await w.decide()
    expect('to' in out && [out.vouch, out.to.map((t) => t.rsa?.kid)]).toEqual([[], [w.rsa.kid]])
  })

  it.each(['endorsement', 'charter'] as const)('vouched for by %s: a charter that names the shared key means nobody is asked', async (by) => {
    const w = await fleet({ by })
    const signed = await w.chartered(w.rsa.kid)
    w.machines.charters = [signed]
    const out = await w.decide()
    expect('to' in out && [out.vouch, out.to.map((t) => t.rsa?.kid)]).toEqual([[], [w.rsa.kid]])
    // Signed for another key, for another charter, or altered: asked, as before.
    for (const bad of [await w.chartered('another-kid'), { ...signed, rsa_sig: (await w.chartered('another-kid')).rsa_sig },
                       { ...(await w.chartered(w.rsa.kid)), rsa_sig: signed.rsa_sig }]) {
      w.machines.charters = [bad]
      expect(await w.decide()).toHaveProperty('keys')
    }
  })

  it('confirming one key never lets canopy-web swap in another', async () => {
    const w = await fleet()
    expect(await w.decide(new Set(['some-other-kid']))).toHaveProperty('keys')
  })

  it('is not asked while a machine cannot read zks3: canopy-web takes zks1 then', async () => {
    const w = await fleet({ readsV3: false })
    expect(await w.decide()).toMatchObject({ vouch: [], to: [{ target: w.target }] })
  })

  it('is asked before any challenge or touch', async () => {
    const w = await fleet()
    const begin = vi.fn()
    const out = await approveSealedGrant(9, '', new Set(), {
      keyset: async () => ({ user_id: '7', public_jwk: w.me.publicJwk }), sealing: async () => ({ machines: w.machines, limits: [] }), begin,
    } as unknown as ApproveDeps)
    expect(out).toMatchObject({ kind: 'keys', keys: [{ kid: w.rsa.kid }] })
    expect(begin).not.toHaveBeenCalled()
  })

  it('names the fleet the machines are in, as canopy-web says it', async () => {
    const w = await fleet()
    const f = { id: 'f1', name: 'dimagi-fleet-1', workspace: 'dimagi' }
    w.machines.recipients.forEach((r) => Object.assign(r, { fleet: f }))
    expect(await w.decide()).toMatchObject({ keys: [{ kid: w.rsa.kid, fleet: f }] })
  })

  it('a confirmed key is vouched for by the approval itself: one touch, no call of its own', async () => {
    const w = await fleet()
    const roleKey = await sealTo(JSON.stringify({ AccessKeyId: 'AKIA', SecretAccessKey: 's' }), 'aws-role:r', 'AWS_ACCESS_KEY', 0,
                                 [{ kind: 'member', target: '7', publicJwk: w.me.publicJwk }])
    const touch = vi.fn().mockResolvedValue({ credential: {}, cred: 'c', prf: new Uint8Array(32) })
    const finish = vi.fn().mockResolvedValue({ id: 9, status: 'done' })
    const out = await approveSealedGrant(9, '', new Set(), {
      keyset: async () => ({ user_id: '7', public_jwk: w.me.publicJwk, seals: [{ alg: 'prf', cred: 'c' }] }),
      sealing: async () => ({ machines: w.machines, role: 'r', key_value_zk: roleKey, key_binding: 'aws-role:r', key_name: 'AWS_ACCESS_KEY',
                              sts: {}, session_binding: 'aws-grant:5', session_name: 'AWS_SESSION', kv: 0, limits: [] }),
      begin: vi.fn().mockResolvedValue({}), touch, unlock: async () => w.unlocked, finish,
    } as unknown as ApproveDeps, new Set([w.rsa.kid]))
    expect(out).toMatchObject({ kind: 'approved' })
    expect(touch).toHaveBeenCalledTimes(1)
    expect(addZkEndorsements).not.toHaveBeenCalled()
    const { attachment } = finish.mock.calls[0][2] as { attachment: { value_zk: string; endorsements: object[] } }
    expect(attachment.value_zk.startsWith('zks3:')).toBe(true)
    // What it carried is what stops the next approval asking.
    w.machines.endorsements.push(...attachment.endorsements.map((e) => ({ ...e, ...w.by })))
    expect(await w.decide()).toMatchObject({ vouch: [] })
  })

  it('an endorsement canopy-web refuses does not undo the approval', async () => {
    const w = await fleet()
    addZkEndorsements.mockRejectedValue(new Error('403'))
    await expect(vouchForMachineKeys(w.machines as unknown as ZkRecipientsOut, w.unlocked, [w.rsa.kid])).resolves.toBeUndefined()
  })
})
