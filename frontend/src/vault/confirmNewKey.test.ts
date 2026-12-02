// Confirming a person's new vault key across vaults, with the REAL crypto module: one
// unlock for every vault; only that person is granted, and only to the key confirmed;
// a vault naming another key for them is refused; re-running grants nothing new.
import { afterEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getZkState: vi.fn(), getWorkspaceVaultZk: vi.fn(), addZkWraps: vi.fn(), addWorkspaceVaultWraps: vi.fn(),
  putAgentZkPins: vi.fn(), putWorkspaceVaultPins: vi.fn(), addZkEndorsements: vi.fn(),
  getKeyset: vi.fn(), putZkValues: vi.fn(), enableZk: vi.fn(),
}))
vi.mock('@/api/vault', () => api)

const zk = await import('./zk')
const { confirmNewKeyAndGrant } = await import('./confirmNewKey')

const ME = '7'
const ED = '38'
const VAULT = '7f6c0c55-0000-4000-8000-000000000001'

afterEach(() => vi.clearAllMocks())

async function world() {
  const me = await zk.generateKeyPair()
  const ed = await zk.generateKeyPair()
  const other = await zk.generateKeyPair()
  const box = await zk.generateKeyPair()
  const vk = zk.randomBytes(32)
  const state = async (agentId: string, edPub = ed.publicJwk) => ({
    agent: 'x', agent_id: agentId, enabled: true, kv: 2, sealed: [], values: {}, rotation_recommended: false,
    wraps: [{ kind: 'member', kv: 2, target: ME, public_jwk: me.publicJwk, current: true,
              wrap: await zk.wrapEcdhEs(vk, me.publicJwk, zk.memberInfo(agentId, 2, ME)) }],
    pending: [
      { kind: 'member', target: ED, public_jwk: edPub, email: 'ed@dimagi.com' },
      { kind: 'device', target: 'dev-1', public_jwk: box.publicJwk, ecdh_jkt: await zk.jkt(box.publicJwk) },
    ],
  })
  const unlocked = { userId: ME, privateKey: me.privateKey, publicJwk: me.publicJwk }
  return { me, ed, other, vk, state, unlocked, edJkt: await zk.jkt(ed.publicJwk) }
}

describe('confirmNewKeyAndGrant', () => {
  it('grants that one person every vault, to the confirmed key, with one unlock', async () => {
    const w = await world()
    api.getZkState.mockImplementation(async () => w.state('agent-uuid'))
    api.getWorkspaceVaultZk.mockImplementation(async () => w.state(`vault:${VAULT}`))
    api.addZkWraps.mockResolvedValue({})
    api.addWorkspaceVaultWraps.mockResolvedValue({})
    const unlock = vi.fn(async () => w.unlocked as never)

    const out = await confirmNewKeyAndGrant({ userId: 38, email: 'ed@dimagi.com', jkt: w.edJkt }, [
      { kind: 'agent', agent: 'eva', vault_id: 'v-eva', name: 'eva' },
      { kind: 'workspace', vault_id: VAULT, name: 'Shared' },
    ], unlock)

    expect(out.map((r) => r.outcome)).toEqual(['granted', 'granted'])
    expect(unlock).toHaveBeenCalledTimes(1)
    const [, agentBody] = api.addZkWraps.mock.calls[0]
    expect(agentBody.wraps.map((x: { kind: string; target: string }) => `${x.kind}:${x.target}`)).toEqual([`member:${ED}`])
    const opened = await zk.unwrapEcdhEs(agentBody.wraps[0].wrap, w.ed.privateKey, w.ed.publicJwk,
      zk.memberInfo('agent-uuid', 2, ED))
    expect(Array.from(opened)).toEqual(Array.from(w.vk))
    const [id, wsBody] = api.addWorkspaceVaultWraps.mock.calls[0]
    expect(id).toBe(VAULT)
    expect(wsBody.wraps.map((x: { target: string }) => x.target)).toEqual([ED])
  })

  it('refuses a vault that names a different key for them, and grants nothing there', async () => {
    const w = await world()
    api.getZkState.mockImplementation(async () => w.state('agent-uuid', w.other.publicJwk))
    const out = await confirmNewKeyAndGrant({ userId: 38, email: 'ed@dimagi.com', jkt: w.edJkt },
      [{ kind: 'agent', agent: 'eva', vault_id: 'v-eva', name: 'eva' }], async () => w.unlocked as never)
    expect(out[0].outcome).toBe('failed')
    expect(out[0].error).toContain('different key')
    expect(api.addZkWraps).not.toHaveBeenCalled()
  })

  it('grants nothing in a vault where they no longer wait', async () => {
    const w = await world()
    api.getZkState.mockImplementation(async () => ({ ...(await w.state('agent-uuid')), pending: [] }))
    const unlock = vi.fn(async () => w.unlocked as never)
    const out = await confirmNewKeyAndGrant({ userId: 38, email: 'ed@dimagi.com', jkt: w.edJkt },
      [{ kind: 'agent', agent: 'eva', vault_id: 'v-eva', name: 'eva' }], unlock)
    expect(out[0].outcome).toBe('already')
    expect(unlock).toHaveBeenCalledTimes(1)   // the one touch is taken first: it is also the step-up
    expect(api.addZkWraps).not.toHaveBeenCalled()
  })
})
