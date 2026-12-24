// Server-minted values (`zks1`, sealed to recipients) in the
// browser flows: converting them under the vault key, writing before a vault key
// exists (kv 0), creating the first vault key from sealed values, and approving
// a device key + granting it in ONE passkey touch. The REAL crypto module runs;
// only the REST calls and the WebAuthn ceremony are mocked.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as VaultApi from '@/api/vault'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import type { ZkStateOut } from '@/api/vault'
import { sent } from '@/testing/vault'
import type { RecoveryWrap, VaultWrap } from './zk'
import { partial, type DeepPartial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  getKeyset: vi.fn<typeof VaultApi.getKeyset>(), putKeyset: vi.fn<typeof VaultApi.putKeyset>(), getZkState: vi.fn<typeof VaultApi.getZkState>(), enableZk: vi.fn<typeof VaultApi.enableZk>(), addZkWraps: vi.fn<typeof VaultApi.addZkWraps>(),
  putZkValues: vi.fn<typeof VaultApi.putZkValues>(), rotateZk: vi.fn<typeof VaultApi.rotateZk>(), addZkEndorsements: vi.fn<typeof VaultApi.addZkEndorsements>(), addMyZkWraps: vi.fn<typeof VaultApi.addMyZkWraps>(),
}))
vi.mock(import('@/api/vault'), () => api)
const { approveRunnerDeviceKey } = vi.hoisted(() => ({ approveRunnerDeviceKey: vi.fn<typeof DeviceKeysApi.approveRunnerDeviceKey>() }))
vi.mock(import('@/api/deviceKeys'), () => ({ approveRunnerDeviceKey }))
const prf = vi.hoisted(() => ({ assertWithPrf: vi.fn() }))
vi.mock('@/vault/prf', async (orig) => ({ ...(await orig<typeof import('./prf')>()), ...prf }))

const zk = await import('./zk')
const ops = await import('./operations')

const USER = '7'
const AGENT_ID = '42'

async function principal() {
  const k = await zk.generateKeyPair()
  return { ...k, jkt: await zk.jkt(k.publicJwk) }
}

function unlocked(me: Awaited<ReturnType<typeof principal>>) {
  return async () => ({ userId: USER, privateKey: me.privateKey, publicJwk: me.publicJwk })
}

function baseState(over: DeepPartial<ZkStateOut> = {}) {
  return partial<ZkStateOut>({ agent: 'eva', agent_id: AGENT_ID, enabled: true, kv: 1, rotation_recommended: false, values: null,
           wraps: [], pending: [], sealed: [], ...over })
}

beforeEach(() => {
  api.putZkValues.mockResolvedValue({ kv: 1, names: [] })
})

afterEach(() => {
  vi.clearAllMocks()
})

describe('convertLocked', () => {
  it('re-encrypts a value locked to me under the vault key, compare-and-swap on what it read', async () => {
    const me = await principal()
    const vk = zk.randomBytes(32)
    const stored = await zk.sealValue('minted-token', AGENT_ID, 'gog-token', 1,
      [{ kind: 'member', target: USER, publicJwk: me.publicJwk }])
    const myWrap = await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(AGENT_ID, 1, USER))
    api.getZkState.mockResolvedValue(baseState({
      wraps: [{ kind: 'member', kv: 1, target: USER, current: true, wrap: myWrap }],
      values: { 'gog-token': stored, other: 'zk1:AAAA' }, sealed: ['gog-token'] }))
    expect(await ops.convertLocked('eva', unlocked(me))).toEqual({ converted: ['gog-token'], left: [] })
    const { kv, values } = api.putZkValues.mock.calls[0][1]
    expect(kv).toBe(1)
    expect(values).toHaveLength(1)  // only the sealed one
    expect(values[0].expect).toBe(await zk.valueDigest(stored))
    expect(await zk.decryptValue(vk, AGENT_ID, 'gog-token', 1, values[0].value_zk)).toBe('minted-token')
  })

  it('leaves a value locked only to others, and writes nothing when none is mine', async () => {
    const me = await principal(), device = await principal()
    const vk = zk.randomBytes(32)
    const myWrap = await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(AGENT_ID, 1, USER))
    const stored = await zk.sealValue('x', AGENT_ID, 'gog-token', 1,
      [{ kind: 'device', target: device.jkt, publicJwk: device.publicJwk }])
    api.getZkState.mockResolvedValue(baseState({
      wraps: [{ kind: 'member', kv: 1, target: USER, current: true, wrap: myWrap }],
      values: { 'gog-token': stored }, sealed: ['gog-token'] }))
    expect(await ops.convertLocked('eva', unlocked(me))).toEqual({ converted: [], left: ['gog-token'] })
    expect(api.putZkValues).not.toHaveBeenCalled()
  })

  it('a refused write is an error, not a quiet zero', async () => {
    const me = await principal()
    const vk = zk.randomBytes(32)
    const stored = await zk.sealValue('t', AGENT_ID, 'CANOPY_WEB_PAT', 1,
      [{ kind: 'member', target: USER, publicJwk: me.publicJwk }])
    const myWrap = await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(AGENT_ID, 1, USER))
    api.getZkState.mockResolvedValue(baseState({
      wraps: [{ kind: 'member', kv: 1, target: USER, current: true, wrap: myWrap }],
      values: { CANOPY_WEB_PAT: stored }, sealed: ['CANOPY_WEB_PAT'] }))
    api.putZkValues.mockRejectedValue(new Error('changed since you read it'))
    await expect(ops.convertLocked('eva', unlocked(me))).rejects.toThrow('changed since you read it')
  })

  it('Grant pending no longer touches locked values', async () => {
    const me = await principal()
    const stored = await zk.sealValue('t', AGENT_ID, 'gog-token', 1,
      [{ kind: 'member', target: USER, publicJwk: me.publicJwk }])
    api.getZkState.mockResolvedValue(baseState({ values: { 'gog-token': stored }, sealed: ['gog-token'] }))
    const unlock = vi.fn()
    await ops.grantPending('eva', unlock)
    expect(unlock).not.toHaveBeenCalled()
    expect(api.putZkValues).not.toHaveBeenCalled()
  })
})

describe('born zero-knowledge (kv 0)', () => {
  it('a value saved before the vault key exists is sealed to every recipient', async () => {
    const me = await principal(), device = await principal()
    api.getZkState.mockResolvedValue(baseState({ kv: 0, pending: [
      { kind: 'device', target: 'dk1', public_jwk: device.publicJwk, ecdh_jkt: device.jkt },
      { kind: 'member', target: USER, public_jwk: me.publicJwk }] }))
    const unlock = vi.fn()
    await ops.setZkValue('eva', 'kindora', 'kin', unlock)
    expect(unlock).not.toHaveBeenCalled()  // nothing to unlock: sealing needs only public keys
    const { kv, values } = api.putZkValues.mock.calls[0][1]
    expect(kv).toBe(0)
    expect(await zk.openSealedValue(values[0].value_zk, AGENT_ID, 'kindora', 'device', device.jkt,
      device.privateKey)).toBe('kin')
    expect(await zk.openSealedValue(values[0].value_zk, AGENT_ID, 'kindora', 'member', USER,
      me.privateKey)).toBe('kin')
  })

  it('creating the vault key opens each sealed value with my keyset', async () => {
    const me = await principal()
    const stored = await zk.sealValue('kin', AGENT_ID, 'kindora', 0, [{ kind: 'member', target: USER, publicJwk: me.publicJwk }])
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, seals: [], passkeys: [] }))
    api.getZkState.mockResolvedValue(baseState({ kv: 0, values: { kindora: stored }, sealed: ['kindora'],
      pending: [{ kind: 'member', target: USER, public_jwk: me.publicJwk }] }))
    api.enableZk.mockResolvedValue(baseState())
    const ready = await ops.prepareTurnOnZk('eva', ['kindora'], unlocked(me))
    const code = ready.code
    await ready.commit()
    const body = api.enableZk.mock.calls[0][1]
    const rec = sent<RecoveryWrap>(body.wraps.find((w) => w.kind === 'recovery')?.wrap)
    const vk = await zk.unwrapRecovery(rec, AGENT_ID, 1, zk.parseRecoveryCode(code))
    expect(await zk.decryptValue(vk, AGENT_ID, 'kindora', 1, body.values[0].value_zk)).toBe('kin')
  })

  it('makeFirstKey wraps the new key to everyone who read the kv-0 values, so nobody is locked out', async () => {
    const me = await principal(), device = await principal()
    const stored = await zk.sealValue('kin', AGENT_ID, 'kindora', 0, [
      { kind: 'member', target: USER, publicJwk: me.publicJwk },
      { kind: 'device', target: device.jkt, publicJwk: device.publicJwk }])
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, seals: [], passkeys: [] }))
    api.getZkState.mockResolvedValue(baseState({ kv: 0, values: { kindora: stored }, sealed: ['kindora'],
      pending: [{ kind: 'device', target: 'dk1', public_jwk: device.publicJwk, ecdh_jkt: device.jkt },
                { kind: 'member', target: USER, public_jwk: me.publicJwk }] }))
    api.enableZk.mockResolvedValue(baseState())
    api.addZkEndorsements.mockResolvedValue({ stored: 2 })
    const withScalar = async () => ({ ...(await unlocked(me)()), scalar: me.scalar })
    expect(await ops.makeFirstKey('eva', withScalar)).toBe(true)
    const body = api.enableZk.mock.calls[0][1]
    // Me and the machine that read the kv-0 value; no recovery code shown (mine covers it).
    expect(body.wraps.map((w) => `${w.kind}:${w.target ?? ''}`).sort())
      .toEqual(['device:dk1', `member:${USER}`])
    // The machine opens the new key with its own key, and reads the value under it.
    const devWrap = sent<VaultWrap>(body.wraps.find((w) => w.kind === 'device')?.wrap)
    const vkDevice = await zk.unwrapEcdhEs(devWrap, device.privateKey, device.publicJwk, zk.deviceInfo(AGENT_ID, 1, device.jkt))
    expect(await zk.decryptValue(vkDevice, AGENT_ID, 'kindora', 1, body.values[0].value_zk)).toBe('kin')
    // What I wrapped to, I vouch for (zk-v1 §7), as Grant pending does.
    expect(JSON.stringify(api.addZkEndorsements.mock.calls)).toContain(device.jkt)
    const mine = body.wraps.find((w) => w.kind === 'member')
    const vk = await ops.openVk({ ...baseState(), wraps: [{ ...mine, kv: 1, current: true }] } as never,
      await unlocked(me)() as never)
    expect(await zk.decryptValue(vk, AGENT_ID, 'kindora', 1, body.values[0].value_zk)).toBe('kin')
  })

  it('makeFirstKey leaves a vault that has a key alone', async () => {
    api.getZkState.mockResolvedValue(baseState({ kv: 1 }))
    expect(await ops.makeFirstKey('eva', vi.fn())).toBe(false)
    expect(api.enableZk).not.toHaveBeenCalled()
  })
})

describe('approve = wrap', () => {
  it('one passkey touch steps up, opens my keyset, approves, then wraps', async () => {
    const me = await principal(), device = await principal()
    const vk = zk.randomBytes(32)
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: ['eva'] }))
    const myWrap = await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(AGENT_ID, 1, USER))
    const state = baseState({
      wraps: [{ kind: 'member', kv: 1, target: USER, current: true, wrap: myWrap }],
      pending: [{ kind: 'device', target: 'dk1', public_jwk: device.publicJwk, ecdh_jkt: device.jkt }] })
    api.getZkState.mockResolvedValue(state)
    api.addZkWraps.mockResolvedValue({ ...state, pending: [] })
    const prompt = vi.fn()
    const out = await ops.approveAndGrant('dk1', ['eva'], prompt)
    expect(prf.assertWithPrf).toHaveBeenCalledTimes(1)
    expect(prompt).not.toHaveBeenCalled()  // no second prompt, no passphrase
    expect(prf.assertWithPrf.mock.invocationCallOrder[0]).toBeLessThan(approveRunnerDeviceKey.mock.invocationCallOrder[0])
    expect(out).toMatchObject({ granted: ['eva'], failed: [] })
    const { wraps } = api.addZkWraps.mock.calls[0][1]
    expect(Array.from(await zk.unwrapEcdhEs(sent<VaultWrap>(wraps[0].wrap), device.privateKey, device.publicJwk,
      zk.deviceInfo(AGENT_ID, 1, device.jkt)))).toEqual(Array.from(vk))
  })

  it('approving a machine also gives a born agent (kv 0) its vault key — same touch, no per-agent step', async () => {
    const me = await principal(), device = await principal()
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal, { alg: 'recovery' }], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: ['eva'] }))
    const stored = await zk.sealValue('kin', AGENT_ID, 'kindora', 0,
      [{ kind: 'member', target: USER, publicJwk: me.publicJwk }])
    const devicePending = { kind: 'device' as const, target: 'dk1', public_jwk: device.publicJwk, ecdh_jkt: device.jkt }
    api.getZkState.mockResolvedValueOnce(baseState({ kv: 0, values: { kindora: stored }, sealed: ['kindora'],
      pending: [{ kind: 'member', target: USER, public_jwk: me.publicJwk }, devicePending] }))
    api.getZkState.mockResolvedValueOnce(baseState({ kv: 0, values: { kindora: stored }, sealed: ['kindora'],
      pending: [{ kind: 'member', target: USER, public_jwk: me.publicJwk }, devicePending] }))
    api.enableZk.mockResolvedValue(baseState())
    api.getZkState.mockResolvedValue(baseState())  // after: nothing waiting
    const out = await ops.approveAndGrant('dk1', ['eva'], vi.fn())
    expect(prf.assertWithPrf).toHaveBeenCalledTimes(1)
    expect(out).toMatchObject({ granted: ['eva'], failed: [] })
    const body = api.enableZk.mock.calls[0][1]
    expect(body.wraps.map((w) => w.kind).sort()).toEqual(['device', 'member'])  // no per-agent code
    const dw = body.wraps.find((w) => w.kind === 'device')
    const vk = await zk.unwrapEcdhEs(sent<VaultWrap>(dw?.wrap), device.privateKey, device.publicJwk, zk.deviceInfo(AGENT_ID, 1, device.jkt))
    expect(await zk.decryptValue(vk, AGENT_ID, 'kindora', 1, body.values[0].value_zk)).toBe('kin')
  })

  it('an approver who holds no copy of the vault key still vouches for the machine, for a keeper', async () => {
    const me = await principal(), device = await principal()
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: ['eva'],
                                               ecdh_jkt: device.jkt, ecdh_public_jwk: device.publicJwk }))
    // kv 1 and no wrap of mine: I cannot open the vault key, so the grant fails.
    api.getZkState.mockResolvedValue(baseState({
      pending: [{ kind: 'device', target: 'dk1', public_jwk: device.publicJwk, ecdh_jkt: device.jkt }] }))
    api.addZkEndorsements.mockResolvedValue({ stored: 1 })
    const out = await ops.approveAndGrant('dk1', ['eva'], vi.fn())
    expect(out).toMatchObject({ granted: [], failed: ['eva'] })
    expect(api.addZkWraps).not.toHaveBeenCalled()
    const [slug, items] = api.addZkEndorsements.mock.calls[0]
    expect(slug).toBe('eva')
    expect(items).toHaveLength(1)
    expect(items[0]).toMatchObject({ kind: 'device', target: device.jkt, key_jkt: device.jkt })
  })

  it('a box the listing named nothing for still gets its person\'s signature when the approved key lists one', async () => {
    // DIM-SA-W175: it runs only a kv-0 agent its person owns, under a zk workspace vault.
    // The pre-approval listing named nothing; the approved key names the agent to sign under.
    const me = await principal(), device = await principal()
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: [],
      zk_vouch_agents: [{ slug: 'gshubdesk', agent_id: AGENT_ID }],
      ecdh_jkt: device.jkt, ecdh_public_jwk: device.publicJwk }))
    api.addZkEndorsements.mockResolvedValue({ stored: 1 })
    const out = await ops.approveAndGrant('dk1', [], vi.fn())
    expect(out.vouched).toEqual(['gshubdesk'])
    const [slug, items] = api.addZkEndorsements.mock.calls[0]
    expect(slug).toBe('gshubdesk')
    expect(items[0]).toMatchObject({ kind: 'device', target: device.jkt, key_jkt: device.jkt })
  })

  it('a member hands their own machine the key from their own copy, in the same touch', async () => {
    // Nobody else is asked: the approval returns MY member wrap, my browser opens it and
    // wraps the vault key to the machine, which then opens it with its own key.
    const me = await principal(), device = await principal()
    const vk = zk.randomBytes(32)
    const myWrap = await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(AGENT_ID, 1, USER))
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: [],
      zk_vouch_agents: [{ slug: 'eva', agent_id: AGENT_ID, kv: 1, my_wrap: myWrap }],
      ecdh_jkt: device.jkt, ecdh_public_jwk: device.publicJwk }))
    api.addZkEndorsements.mockResolvedValue({ stored: 1 })
    api.addMyZkWraps.mockResolvedValue({ granted: 1 })
    const out = await ops.approveAndGrant('dk1', [], vi.fn())
    expect(out.vouched).toEqual(['eva'])
    expect(api.addZkWraps).not.toHaveBeenCalled()          // the managers' grant is not used
    const [slug, body] = api.addMyZkWraps.mock.calls[0]
    expect(slug).toBe('eva')
    expect(body.kv).toBe(1)
    expect(body.wraps).toHaveLength(1)
    expect(body.wraps[0]).toMatchObject({ kind: 'device', target: 'dk1' })
    const opened = await zk.unwrapEcdhEs(sent<VaultWrap>(body.wraps[0].wrap), device.privateKey, device.publicJwk,
      zk.deviceInfo(AGENT_ID, 1, device.jkt))
    expect(Array.from(opened)).toEqual(Array.from(vk))
  })

  it('without my own copy the machine is only signed for, and the keeper grants it', async () => {
    const me = await principal(), device = await principal()
    const prfOut = zk.randomBytes(32)
    const seal = await zk.sealUserKey(me.scalar, USER, 'cred-1', prfOut)
    api.getKeyset.mockResolvedValue(partial({ user_id: USER, exists: true, public_jwk: me.publicJwk, prf_input: 'cHJm',
                                      seals: [seal], passkeys: [] }))
    prf.assertWithPrf.mockResolvedValue({ cred: 'cred-1', prf: prfOut })
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: [],
      zk_vouch_agents: [{ slug: 'eva', agent_id: AGENT_ID, kv: 1, my_wrap: null }],
      ecdh_jkt: device.jkt, ecdh_public_jwk: device.publicJwk }))
    api.addZkEndorsements.mockResolvedValue({ stored: 1 })
    const out = await ops.approveAndGrant('dk1', [], vi.fn())
    expect(out.vouched).toEqual(['eva'])
    expect(api.addMyZkWraps).not.toHaveBeenCalled()
  })

  it('a key no zero-knowledge agent waits on is just approved', async () => {
    approveRunnerDeviceKey.mockResolvedValue(partial({ id: 'dk1', status: 'active', zk_pending_agents: [] }))
    const out = await ops.approveAndGrant('dk1', [], vi.fn())
    expect(out.granted).toEqual([])
    expect(prf.assertWithPrf).not.toHaveBeenCalled()
    expect(api.getKeyset).not.toHaveBeenCalled()
  })
})
