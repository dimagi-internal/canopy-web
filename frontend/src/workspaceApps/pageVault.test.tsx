// @vitest-environment jsdom
// A test copy's locking, end to end: the real screens, flows and crypto over `pageVault`, and nothing asked of the
// server, no real key opened and nobody trusted in this browser.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { InstalledApp } from '@/api/workspaceApps'

vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => ({ user: { user_id: 1 } }) }))
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: async () => { throw new Error('asked for a real passkey') }, element: null }) }))

import type { Rows } from '@/dynamicViews/protocol'
import { openAppVault } from '@/vault/appVault'
import { makePageVault, type PageVault, type Scenario } from './pageVault'
import { sealedCalls, type AppKey } from './sealedCalls'
import { useAppEncryption } from './useAppEncryption'

const MODEL = {
  // As the app page gets it: a collection does not say who reads it (the API's `_schema`).
  entry: { encrypted: true, fields: { title: { type: 'text', required: true }, amount: { type: 'number' } } },
  note: { fields: { body: { type: 'text' } } },
  _actions: {
    add: { op: 'create', collection: 'entry', role: 'keeper', input: ['title', 'amount'] },
    edit: { op: 'update', collection: 'entry', role: 'keeper', input: ['title', 'amount'] },
    drop: { op: 'delete', collection: 'entry', role: 'boss', input: [], bulk: true },
  },
}
const RECORDS = { entry: [{ title: 'Made up', amount: 5 }] }
const make = (scenario?: Scenario, roles = ['member', 'keeper', 'boss'], records: typeof RECORDS | object = RECORDS) => makePageVault({ records: { ...records }, dataModel: MODEL, roles, version: 7 }, scenario)
const calls = (v: PageVault, key: AppKey | null) => sealedCalls((op) => v.run(op), MODEL, () => key)
const app = { key: 'k', name: 'Ledger', live_version: 7 } as unknown as InstalledApp

function Host({ vault }: { vault: PageVault }) {
  const { appKey, gate, bar } = useAppEncryption('w', app, true, () => undefined, vault)
  return <MemoryRouter>{gate}{bar}<p data-testid="held">{appKey ? 'open' : 'locked'}</p>
    <button onClick={() => { void calls(vault, appKey)({ op: 'query', collection: 'entry' }).then((r) => { read = [...r as Rows] }, (e: Error) => { read = [e.message] }) }}>read</button></MemoryRouter>
}
let read: unknown[] = []
const show = async (scenario: Scenario) => { const v = await make(scenario); render(<Host vault={v} />); return v }
const click = async (id: string) => fireEvent.click(await screen.findByTestId(id))
const opened = async () => {
  await waitFor(() => expect(screen.getByTestId('held').textContent).toBe('open'))
  fireEvent.click(screen.getByText('read'))
  await waitFor(() => expect(read).toMatchObject([{ title: 'Made up', amount: 5 }]))
}
const net = vi.fn(async () => { throw new Error('a test copy asked the network') })

beforeEach(() => { read = []; net.mockClear(); vi.stubGlobal('fetch', net); localStorage.clear() })
afterEach(() => { cleanup(); expect(net).not.toHaveBeenCalled(); expect(localStorage.length).toBe(0) })

it('keeps, changes and drops sealed records only, by the roles the app names', async () => {
  const v = await make()
  const key = await openAppVault(await v.load(), v.me)
  const [stored] = await v.run({ op: 'query', collection: 'entry' }) as Record<string, unknown>[]
  expect(Object.keys(stored).sort()).toEqual(['_dk', '_sealed', '_uid', 'created_at', 'id', 'updated_at'])
  const call = calls(v, key)
  const made = await call({ op: 'act', action: 'add', input: { title: 'Mine', amount: 2 } }) as { id: number }
  await call({ op: 'act', action: 'edit', record: made.id, input: { amount: 3 } })
  expect([...await call({ op: 'query', collection: 'entry', order: '-amount' }) as Rows]).toMatchObject([{ title: 'Made up' }, { title: 'Mine', amount: 3 }])
  expect(await v.run({ op: 'history', record: made.id })).toMatchObject([{ action: 'edit' }, { action: 'add' }])
  await expect(v.run({ op: 'act', action: 'add', input: { title: 'in the clear' } })).rejects.toThrow('only a record sealed')
  await expect(v.run({ op: 'act', action: 'edit', record: made.id, input: { _sealed: 'x', _dk: 1, _updated_at: 'earlier' } })).rejects.toThrow('someone else changed')
  expect(await call({ op: 'bulk', action: 'drop', records: [made.id, 4] })).toMatchObject({ done: [made.id], failed: [{ id: 4 }] })

  const pair = await call({ op: 'act', action: 'add', input: { title: 'one' } }) as { id: number }
  await expect(v.run({ op: 'create_many', action: 'add', inputs: [{ title: 'in the clear' }] })).rejects.toThrow('only a record sealed')
  const many = await call({ op: 'create_many', action: 'add', inputs: [{ title: 'two' }, { title: 'three' }] })
  expect(many).toMatchObject([{ title: 'two' }, { title: 'three' }])
  expect(await call({ op: 'bulk', action: 'drop', records: [pair.id] })).toMatchObject({ failed: [] })
  expect(v.takes({ op: 'create_many', action: 'add', inputs: [] })).toBe(true)

  const reader = await make('open', ['member', 'keeper'])
  await expect(reader.run({ op: 'act', action: 'drop', record: 1 })).rejects.toThrow("needs the 'boss' role")
  await expect((await make('open', ['member'], {})).run({ op: 'query', collection: 'entry' })).rejects.toThrow('your roles do not read')
  expect([v.takes({ op: 'query', collection: 'note' }), v.takes({ op: 'history', record: 12 }), v.takes({ op: 'query', collection: 'entry' })]).toEqual([false, false, true])
})

it('answers a read a page at a time, by id and by its own times, as the server does', async () => {
  const v = await make()
  const call = calls(v, await openAppVault(await v.load(), v.me))
  for (const title of ['b', 'c', 'd']) await call({ op: 'act', action: 'add', input: { title } })
  const all = await call({ op: 'query', collection: 'entry', order: 'created_at' }) as Rows
  expect([all.map((r) => r.title), all.more]).toEqual([['Made up', 'b', 'c', 'd'], false])
  const one = await call({ op: 'query', collection: 'entry', order: 'created_at', limit: 3, count: true }) as Rows
  expect([one.length, one.more, one.count]).toEqual([3, true, 4])
  const two = await call({ op: 'query', collection: 'entry', order: 'created_at', limit: 3, after: one.next! }) as Rows
  expect([two.map((r) => r.title), two.more, two.next]).toEqual([['d'], false, null])
  const titles = async (where: Record<string, unknown>) =>
    (await call({ op: 'query', collection: 'entry', order: 'created_at', where }) as Rows).map((r) => r.title)
  expect(await titles({ id: [all[0].id, all[2].id] })).toEqual(['Made up', 'c'])
  for (const none of ['id', 'title']) expect(await titles({ [none]: [] })).toEqual([])
  expect(await titles({ created_at: { gt: all[0].created_at, lt: all[3].created_at } })).toEqual(['b', 'c'])
})

it('opens by itself, locks, and unlocks', async () => {
  await show('open')
  await opened()
  await click('app-key-lock')
  expect(screen.getByTestId('held').textContent).toBe('locked')
  await click('app-key-unlock')
  await opened()
})

it('is set up for the first time, and seals the records that were there', async () => {
  const v = await show('setup')
  await click('app-key-setup')
  await opened()
  await waitFor(async () => expect(await v.load()).toMatchObject({ clear: 0, stale: 0, data_key: 1 }))
})

it('asks before a new version opens the data', async () => {
  await show('update')
  await click('app-key-unlock')
  await click('app-key-approve')
  await opened()
})

it('lets the made-up colleague in once their fingerprint is confirmed', async () => {
  const v = await show('admit')
  await click('app-key-unlock')
  fireEvent.click((await screen.findByText('Let them in')))
  await click('person-trust-ok')
  await waitFor(async () => expect((await v.load()).zk.wraps).toHaveLength(2))
  expect((await v.load()).zk.pending).toEqual([])
})

it('changes the key after someone lost access, so theirs opens nothing', async () => {
  const v = await show('left')
  await click('app-key-unlock')
  await screen.findByTestId('app-key-rotate')
  await click('app-key-change')
  await waitFor(async () => expect(await v.load()).toMatchObject({ data_key: 2, stale: 0, zk: { kv: 2, rotation_recommended: false } }))
  expect((await v.load()).zk.wraps).toHaveLength(1)
  await opened()
})

it('waits to be let in, then opens', async () => {
  await show('waiting')
  await click('app-key-recheck')
  await click('app-key-unlock')
  await opened()
})
