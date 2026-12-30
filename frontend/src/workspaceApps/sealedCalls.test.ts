// An encrypted collection's calls, with the real crypto and a stand-in for canopy-web that keeps what it is sent.
import { describe, expect, it } from 'vitest'
import { asRows, quietRows, type AppOp, type Rows } from '@/dynamicViews/protocol'
import { randomBytes } from '@/vault/zk'
import { LOCKED, MAX_ROWS, applyInput, openRecord, sealRecord, sealedCalls, type AppKey, type SealedRecord } from './sealedCalls'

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
    if (op.op === 'create_many') {
      const made = op.inputs.map((data, i) => ({ id: rows.length + i + 1, created_at: 't', updated_at: 't', ...data }))
      rows.push(...made)
      return made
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
    expect([...await call({ op: 'query', collection: 'entry' }) as Rows]).toEqual([expect.objectContaining({ id: 1, title: 'Rent', amount: 12 })])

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
    expect(await titles({ where: { kind: [] } })).toBe('')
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
    expect([...await call({ op: 'query', collection: 'entry' }) as Rows]).toMatchObject([{ title: 'old' }])
    await call({ op: 'act', action: 'edit', record: 1, input: { amount: 1 } })
    expect(await openRecord(k, 'entry', s.rows[0] as unknown as SealedRecord)).toEqual({ title: 'old', amount: 1 })
  })

  it('creates many in one call, each sealed on its own, and sends nothing when a row is wrong', async () => {
    const s = server()
    const k = key()
    const call = sealedCalls(s.raw, MODEL, () => k)
    const saved = await call({ op: 'create_many', action: 'add', inputs: [{ title: 'MARK', amount: 1 }, { title: 'two' }] }) as Row[]
    expect(saved).toMatchObject([{ id: 1, title: 'MARK', amount: 1 }, { id: 2, title: 'two', kind: 'a' }])
    expect(s.sent).toHaveLength(1)
    expect(JSON.stringify([s.sent, s.rows])).not.toMatch(/MARK|title/)
    await expect(call({ op: 'create_many', action: 'add', inputs: [{ title: 'x' }, { nope: 1 }] })).rejects.toThrow(/^row 2: .*Nothing was saved$/)
    expect(s.sent).toHaveLength(1)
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

/** A stand-in that pages as canopy-web does: by its own time, `limit` at a time, saying where it stopped. */
function pagedServer(k: AppKey) {
  const rows: Row[] = []
  const sent: Extract<AppOp, { op: 'query' }>[] = []
  const add = async (n: number, data: (i: number) => Row) => {
    for (let i = 0; i < n; i++) {
      const at = new Date(Date.UTC(2026, 0, 1) + rows.length * 1000).toISOString()
      rows.push({ id: rows.length + 1, created_at: at, updated_at: at, ...await sealRecord(k, 'entry', data(i)) })
    }
  }
  const raw = async (op: AppOp): Promise<unknown> => {
    if (op.op !== 'query') throw new Error('reads only')
    sent.push(op)
    const sorted = op.order === 'created_at' ? rows : [...rows].reverse()
    const from = op.after ? sorted.findIndex((r) => String(r.id) === op.after) + 1 : 0
    const out = sorted.slice(from, from + op.limit!)
    const more = from + op.limit! < sorted.length
    return asRows(out, { more, next: more ? String(out[out.length - 1].id) : null, count: op.count ? rows.length : undefined })
  }
  return { rows, sent, add, raw }
}

describe('reading more than one page of an encrypted collection', () => {
  const walk = async (call: (op: AppOp) => Promise<unknown>, op: Partial<AppOp>) => {
    const seen: unknown[] = []
    let after: string | undefined
    do {
      const rows = await call({ op: 'query', collection: 'entry', ...op, ...(after ? { after } : {}) } as AppOp) as Rows
      seen.push(...rows.map((r) => r.title))
      after = rows.next ?? undefined
      expect(rows.more).toBe(!!after)
    } while (after)
    return seen
  }

  it('by its own times, page by page from the server', async () => {
    const k = key()
    const s = pagedServer(k)
    await s.add(5, (i) => ({ title: `t${i}` }))
    const call = sealedCalls(s.raw, MODEL, () => k)
    expect(await walk(call, { limit: 2 })).toEqual(['t4', 't3', 't2', 't1', 't0'])
    expect(s.sent.map((o) => o.limit)).toEqual([2, 2, 2])
    expect((await call({ op: 'query', collection: 'entry', limit: 1, count: true }) as Rows).count).toBe(5)
  })

  it('by a field, here, sending the server neither the field nor the place', async () => {
    const k = key()
    const s = pagedServer(k)
    await s.add(6, (i) => ({ title: `t${i}`, ...(i < 5 ? { amount: i % 2, on: `2026-01-0${i + 1}` } : {}) }))
    const call = sealedCalls(s.raw, MODEL, () => k)
    expect(await walk(call, { order: 'amount', limit: 2 })).toEqual(['t4', 't2', 't0', 't3', 't1', 't5'])
    expect(await walk(call, { order: '-amount', limit: 4 })).toEqual(['t5', 't3', 't1', 't4', 't2', 't0'])
    expect(await walk(call, { where: { on: { gte: '2026-01-02', lt: '2026-01-04' } }, limit: 1 })).toEqual(['t2', 't1'])
    expect((await call({ op: 'query', collection: 'entry', where: { amount: 0 }, limit: 1, count: true }) as Rows).count).toBe(3)
    expect(JSON.stringify(s.sent)).not.toMatch(/amount|2026-01-0|title/)
  })

  it('looks through every page for a match, and refuses what it would have to cut', async () => {
    const k = key()
    const s = pagedServer(k)
    await s.add(1, () => ({ title: 'needle' }))
    await s.add(MAX_ROWS + 5, () => ({ title: 'hay' }))
    const call = sealedCalls(s.raw, MODEL, () => k)
    expect(await walk(call, { where: { title: 'needle' } })).toEqual(['needle'])
    expect(s.sent).toHaveLength(2)
    await expect(walk(call, { where: { title: Array(201).fill('x') } })).rejects.toThrow('at most 200')
    await expect(walk(call, { where: { title: { gt: 'a' } } })).rejects.toThrow('range')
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

it('a read’s rows reach the page saying whether there are more, and list nothing but rows', () => {
  const got = quietRows(structuredClone(asRows([{ id: 1 }], { more: true, next: 'x', count: 3 })))
  expect([got.more, got.next, got.count, Object.keys(got), got.length]).toEqual([true, 'x', 3, ['0'], 1])
})
