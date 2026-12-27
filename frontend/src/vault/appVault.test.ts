// @vitest-environment jsdom
// An app's key, made, passed on and changed with the real crypto against a stand-in for canopy-web. What is
// tested is what canopy-web must not be able to do: name someone else's key as yours or theirs and get a copy.
import { beforeEach, describe, expect, it, vi } from 'vitest'

const seen = vi.hoisted(() => ({ keyset: null as unknown as Awaited<ReturnType<typeof VaultApi.getKeyset>>, state: null as unknown as AppVault, sent: [] as { what: string; body: unknown }[] }))
vi.mock(import('@/api/vault'), async (orig) => ({ ...(await orig()), getKeyset: async () => seen.keyset }))
vi.mock(import('@/api/workspaceApps'), () => {
  const took = (what: string) => async (_w: string, _k: string, body: unknown) => { seen.sent.push({ what, body }); return seen.state }
  return {
  enableAppVault: took('enable'), addAppVaultWraps: took('wraps'), rotateAppVault: took('rotate'), approveAppVersion: took('approve'),
  getAppVault: vi.fn<typeof AppsApi.getAppVault>(), getAppReseal: vi.fn<typeof AppsApi.getAppReseal>(), postAppReseal: vi.fn<typeof AppsApi.postAppReseal>(),
  }
})

import type * as VaultApi from '@/api/vault'
import type * as AppsApi from '@/api/workspaceApps'
import type { AppVault } from '@/api/workspaceApps'
import { getAppReseal, postAppReseal } from '@/api/workspaceApps'
import { approveVersion, changeAppKey, letIn, liveServer, openAppVault, resealAll, setUpAppVault, waitingFor } from './appVault'
import type { Unlocked } from './userKey'
import { generateKeyPair, jkt } from './zk'

const REF = liveServer('w', 'k')
const ID = 'vault:1'

async function person(userId: string) {
  const pair = await generateKeyPair()
  return { me: { userId, privateKey: pair.privateKey, publicJwk: pair.publicJwk } as Unlocked, jwk: pair.publicJwk }
}
type Person = Awaited<ReturnType<typeof person>>
const keyset = (p: Person, jwk = p.jwk) => ({ exists: true, user_id: p.me.userId, prf_input: '', test_key: false, rsa_kid: '', public_jwk: { ...jwk }, seals: [{ alg: 'recovery' }] })
const target = (p: Person, jwk = p.jwk) => ({ kind: 'member', target: p.me.userId, public_jwk: jwk, email: `${p.me.userId}@x`, label: `${p.me.userId}@x` })

/** The app's vault as canopy-web would answer it after `body`. */
function stored(body: { kv?: number; new_kv?: number; wraps: Record<string, unknown>[]; values: { name: string; value_zk: string }[] },
                people: Person[], pending: unknown[] = []): AppVault {
  const kv = body.new_kv ?? body.kv
  return {
    zk: { agent_id: ID, kv, pending, wraps: body.wraps.map((w) => ({ ...target(people.find((p) => p.me.userId === w.target)!), ...w, kv, current: true })),
          values: Object.fromEntries(body.values.map((v) => [v.name, v.value_zk])) },
    data_key: body.values.filter((v) => v.name.startsWith('~data-key-')).length, clear: 0, stale: 0, version: { number: 3 },
  } as unknown as AppVault
}
const empty = { zk: { agent_id: ID, kv: 0, pending: [], wraps: [], values: {} }, data_key: 0, version: { number: 3 } } as unknown as AppVault
const last = () => seen.sent[seen.sent.length - 1].body as Parameters<typeof stored>[0]
const yes = async () => true
const no = async () => false

let a: Person, b: Person, thief: Person, state: AppVault

beforeEach(async () => {
  localStorage.clear()
  seen.sent.length = 0
  ;[a, b, thief] = await Promise.all(['1', '2', '3'].map(person))
  seen.keyset = keyset(a)
  await setUpAppVault(REF, empty, a.me)
  state = stored(last(), [a], [target(b)])
})

describe('an app’s key', () => {
  it('is made for me alone, and opens to a data key and the version I set it up with', async () => {
    expect(last().wraps.map((w) => w.target)).toEqual(['1'])
    const open = await openAppVault(state, a.me)
    expect([open.current, open.dataKeys.size, open.approvedVersion]).toEqual([1, 1, 3])
    await expect(openAppVault(state, b.me)).rejects.toThrow()
  })

  it('is not made for a key canopy names as mine that is not', async () => {
    seen.sent.length = 0
    seen.keyset = keyset(a, thief.jwk)
    await expect(setUpAppVault(REF, empty, a.me)).rejects.toThrow('not the one you just opened')
    await expect(changeAppKey(REF, state, a.me, yes)).rejects.toThrow('not the one you just opened')
    expect(seen.sent).toEqual([])
  })

  it('needs my recovery code first', async () => {
    seen.keyset = { ...keyset(a), seals: [] }
    await expect(setUpAppVault(REF, empty, a.me)).rejects.toThrow('recovery code')
  })

  it('goes to someone waiting only once I confirm whose key it is, and to that key alone', async () => {
    seen.sent.length = 0
    const [who] = waitingFor(state, '1')
    expect(await letIn(REF, state, who, a.me, no)).toBeNull()
    expect(seen.sent).toEqual([])
    seen.state = state
    await letIn(REF, state, who, a.me, yes)
    const after = stored({ kv: 1, wraps: last().wraps, values: Object.entries(state.zk.values ?? {}).map(([name, value_zk]) => ({ name, value_zk })) }, [b])
    expect((await openAppVault(after, b.me)).current).toBe(1)

    // Trusted now, so asked no more; the same person under another key stops and asks, naming the change.
    seen.sent.length = 0
    const ask = vi.fn(no)
    const swapped = { ...who, public_jwk: { ...thief.jwk } }
    expect(await letIn(REF, state, swapped, a.me, ask)).toBeNull()
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ verdict: expect.objectContaining({ status: 'changed' }) }))
    expect(seen.sent).toEqual([])
  })

  it('changes to new keys, keeps the earlier data key to reseal from, and leaves out whoever lost the role', async () => {
    await letIn(REF, state, waitingFor(state, '1')[0], a.me, yes)
    const both = { ...state, zk: { ...state.zk, pending: [], wraps: [...state.zk.wraps, { ...target(b), ...last().wraps[0], kv: 1, current: false }] } } as unknown as AppVault
    const was = await openAppVault(both, a.me)
    await changeAppKey(REF, both, a.me, no)
    expect(last().wraps.map((w) => w.target)).toEqual(['1'])
    const now = await openAppVault(stored(last(), [a]), a.me)
    expect([now.current, now.kv, now.approvedVersion]).toEqual([2, 2, 3])
    expect(now.dataKeys.get(1)).toEqual(was.dataKeys.get(1))
    expect(now.dataKeys.get(2)).not.toEqual(was.dataKeys.get(1))
    expect(now.vk).not.toEqual(was.vk)
  })

  it('does not change while a holder’s key is unconfirmed', async () => {
    await letIn(REF, state, waitingFor(state, '1')[0], a.me, yes)
    const copy = last().wraps[0]
    seen.sent.length = 0
    const swapped = { ...state, zk: { ...state.zk, wraps: [...state.zk.wraps, { ...target(b, thief.jwk), ...copy, kv: 1, current: true }] } } as unknown as AppVault
    expect(await changeAppKey(REF, swapped, a.me, no)).toBeNull()
    expect(seen.sent).toEqual([])
  })

  it('records the version I accept, over the one I read', async () => {
    const open = await openAppVault(state, a.me)
    await approveVersion(REF, state, open, 4)
    const [value] = last().values as { name: string; value_zk: string; expect?: string }[]
    expect(value.expect).toMatch(/^[0-9a-f]{64}$/)
    const next = { ...state, zk: { ...state.zk, values: { ...state.zk.values, [value.name]: value.value_zk } } } as unknown as AppVault
    expect((await openAppVault(next, a.me)).approvedVersion).toBe(4)
  })

  it('names the vault key each copy was made for, so one replaced meanwhile is refused', async () => {
    await letIn(REF, state, waitingFor(state, '1')[0], a.me, yes)
    expect((last().wraps[0] as { recipient_jkt?: string }).recipient_jkt).toBe(await jkt(b.jwk))
  })

  it('seals every earlier record it can, and says how many it cannot', async () => {
    const open = await openAppVault(state, a.me)
    const row = (id: number, data: Record<string, unknown>) => ({ id, collection: 'entry', updated_at: 't', data })
    let rows = [row(1, { t: 'x'.repeat(1_600_000) }), row(2, { _sealed: 'zk1:AAAA', _uid: 'u', _dk: 9 }), row(3, { t: 'ok' })]
    vi.mocked(getAppReseal).mockImplementation(async (_w, _k, after = 0) => rows.filter((r) => r.id > after).slice(0, 2))
    vi.mocked(postAppReseal).mockImplementation(async (_w, _k, { records }) => {
      rows = rows.filter((r) => !records.some((x) => x.id === r.id))
      return { done: records.length, clear: rows.length, stale: 0 }
    })
    expect(await resealAll(REF, open)).toBe(2)
    expect(rows.map((r) => r.id)).toEqual([1, 2])
  })
})
