// An encrypted collection's calls, with the real crypto and a stand-in for canopy-web that keeps what it is sent.
import { describe, expect, it } from 'vitest'
import type { AppOp } from '@/dynamicViews/protocol'
import { randomBytes } from '@/vault/zk'
import { LOCKED, applyInput, openRecord, sealRecord, sealedCalls, type AppKey, type SealedRecord } from './sealedCalls'

const MODEL = {
  entry: { encrypted: true, fields: {
    title: { type: 'text', label: 'Title', required: true, max: 20 }, amount: { type: 'number' },
    kind: { type: 'enum', options: ['a', 'b'], default: 'a' }, on: { type: 'date' }, rows: { type: 'json', max_kb: 1 },
  } },
  note: { fields: { body: { type: 'text' } } },
  _actions: {
    add: { op: 'create', collection: 'entry', input: ['title', 'amount', 'kind', 'on', 'rows'] },
    edit: { op: 'update', collection: 'entry', input: ['title', 'amount'] },
    drop: { op: 'delete', collection: 'entry', input: [] },
    jot: { op: 'create', collection: 'note', input: ['body'] },
  },
} as Record<string, unknown>

const key = (): AppKey => ({ bindingId: 'vault:1', current: 2, dataKeys: new Map([[1, randomBytes(32)], [2, randomBytes(32)]]) })
type Row = Record<string, unknown>

function server() {
  const rows: Row[] = []
  const sent: AppOp[] = []
  const raw = async (op: AppOp): Promise<unknown> => {
    sent.push(op)
    if (op.op === 'query') {
      const id = op.where?.id
      const found = rows.filter((r) => id === undefined || r.id === id)
      return (op.order === 'created_at' ? found : [...found].reverse()).slice(0, op.limit)
    }
    if (op.op === 'act') {
      const { _updated_at, ...data } = op.input ?? {}
      const old = rows.find((r) => r.id === op.record)
      if (old) {
        if (_updated_at !== old.updated_at) throw new Error('someone changed this record')
        return Object.assign(old, data, { updated_at: `t${sent.length}` })
      }
      const row = { id: rows.length + 1, created_at: `t${sent.length}`, updated_at: `t${sent.length}`, ...data }
      rows.push(row)
      return row
    }
    return { done: [], failed: [] }
  }
  return { rows, sent, raw }
}

describe('an app’s calls on an encrypted collection', () => {
  it('sends and stores no field, and reads back what was written', async () => {
    const s = server()
    const k = key()
    const call = sealedCalls(s.raw, MODEL, () => k)
    const saved = await call({ op: 'act', action: 'add', input: { title: ' Rent ', amount: '12', rows: [{ secret: 'MARK' }] } }) as Row
    expect(saved).toMatchObject({ id: 1, title: 'Rent', amount: 12, kind: 'a', rows: [{ secret: 'MARK' }] })
    expect(JSON.stringify([s.sent, s.rows])).not.toMatch(/Rent|MARK|title/)
    expect(await call({ op: 'query', collection: 'entry' })).toEqual([expect.objectContaining({ id: 1, title: 'Rent', amount: 12 })])

    const edited = await call({ op: 'act', action: 'edit', record: 1, input: { amount: 13 } }) as Row
    expect(edited).toMatchObject({ title: 'Rent', amount: 13 })
    expect(s.rows).toHaveLength(1)
    expect(JSON.stringify(s.sent)).not.toMatch(/Rent|MARK/)
  })

  it('matches, orders and limits on fields here, asking the server only for the rows', async () => {
    const s = server()
    const k = key()
    const call = sealedCalls(s.raw, MODEL, () => k)
    for (const [title, amount, kind] of [['x', 3, 'a'], ['y', 1, 'b'], ['z', 2, 'a'], ['w', undefined, 'a']]) {
      await call({ op: 'act', action: 'add', input: { title, amount, kind } })
    }
    const titles = async (op: Partial<AppOp>) =>
      (await call({ op: 'query', collection: 'entry', ...op } as AppOp) as Row[]).map((r) => r.title).join('')
    expect(await titles({ order: 'amount' })).toBe('yzxw')
    expect(await titles({ where: { kind: 'a' }, order: 'created_at' })).toBe('xzw')
    expect(await titles({ where: { kind: ['b', 'c'] } })).toBe('y')
    expect(await titles({ where: { kind: 'a' }, order: '-title', limit: 1 })).toBe('z')
    expect(JSON.stringify(s.sent.filter((o) => o.op === 'query'))).not.toMatch(/kind|amount|title/)
    await expect(titles({ where: { nope: 1 } })).rejects.toThrow('not a field')
  })

  it('refuses without a key, and leaves every other call alone', async () => {
    const s = server()
    const call = sealedCalls(s.raw, MODEL, () => null)
    await expect(call({ op: 'query', collection: 'entry' })).rejects.toThrow(LOCKED)
    await expect(call({ op: 'act', action: 'add', input: { title: 'x' } })).rejects.toThrow(LOCKED)
    expect(s.sent).toEqual([])
    await call({ op: 'act', action: 'jot', input: { body: 'clear' } })
    expect(s.rows[0].body).toBe('clear')
    const plain = { note: MODEL.note }
    expect(sealedCalls(s.raw, plain, () => null)).toBe(s.raw)
  })

  it('opens a record only as itself: not moved, not under another collection, not altered', async () => {
    const k = key()
    const a = await sealRecord(k, 'entry', { title: 'a' })
    const b = await sealRecord(k, 'entry', { title: 'b' })
    expect(await openRecord(k, 'entry', a)).toEqual({ title: 'a' })
    await expect(openRecord(k, 'entry', { ...a, _uid: b._uid })).rejects.toThrow()
    await expect(openRecord(k, 'other', a)).rejects.toThrow()
    await expect(openRecord(k, 'entry', { ...a, _dk: 1 })).rejects.toThrow()
    await expect(openRecord(k, 'entry', { ...a, _dk: 9 } as SealedRecord)).rejects.toThrow('Reload')
    expect(a._dk).toBe(2)
  })

  it('still reads a record saved before the collection was encrypted, and seals it when it is changed', async () => {
    const s = server()
    s.rows.push({ id: 1, created_at: 't0', updated_at: 't0', title: 'old' })
    const k = key()
    const call = sealedCalls(s.raw, MODEL, () => k)
    expect(await call({ op: 'query', collection: 'entry' })).toMatchObject([{ title: 'old' }])
    await call({ op: 'act', action: 'edit', record: 1, input: { amount: 1 } })
    expect(await openRecord(k, 'entry', s.rows[0] as unknown as SealedRecord)).toEqual({ title: 'old', amount: 1 })
  })

  it('runs a bulk edit one record at a time and says which failed', async () => {
    const s = server()
    const k = key()
    const call = sealedCalls(s.raw, MODEL, () => k)
    await call({ op: 'act', action: 'add', input: { title: 'x' } })
    expect(await call({ op: 'bulk', action: 'edit', records: [1, 9], input: { amount: 5 } }))
      .toEqual({ done: [1], failed: [{ id: 9, error: 'no entry 9' }] })
  })
})

describe('what the server would have checked', () => {
  const coll = MODEL.entry as Parameters<typeof applyInput>[0]
  const add = (MODEL._actions as Record<string, Parameters<typeof applyInput>[2]>).add
  const create = (input: Row) => applyInput(coll, 'add', add, input, null)
  it.each([
    [{}, 'required: Title'], [{ title: 'x', nope: 1 }, 'does not take: nope'], [{ title: 'x'.repeat(21) }, 'longer than 20'],
    [{ title: 'x', amount: 'abc' }, 'must be a number'], [{ title: 'x', kind: 'z' }, 'must be one of: a, b'],
    [{ title: 'x', on: '2026-02-30' }, 'real date'], [{ title: 'x', rows: 'y'.repeat(2000) }, 'larger than 1 KB'],
  ])('refuses %j', (input, why) => expect(() => create(input as Row)).toThrow(why))
  it('drops an emptied field on an update, and keeps the rest', () => {
    const edit = { op: 'update' as const, collection: 'entry', input: ['title', 'amount'] }
    expect(applyInput(coll, 'edit', edit, { amount: null }, { title: 'x', amount: 1, on: '2026-01-01' })).toEqual({ title: 'x', on: '2026-01-01' })
  })
})
